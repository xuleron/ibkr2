"""ibkr2 启动入口 — 趋势追踪 + 事件驱动交易系统.

初始化所有组件后，交由 TradingPipeline 驱动时序循环。

Usage:
    python src/main.py
"""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import sys
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# .env 必须在项目模块导入前加载
load_dotenv(ROOT / ".env", override=True)
load_dotenv(override=True)

from ib_async import IB

from src.common.logger import setup_logging
from src.config.loader import _load_yaml, load_settings
from src.data.cache import DailyBarCache
from src.data.ibkr_data import IBKRConnectionManager
from src.llm.client import LLMClient
from src.notify import Notifier
from src.notify.commands import CommandListener
from src.order.executor import OrderExecutor
from src.risk.manager import RiskManager
from src.runtime.pipeline import TradingPipeline
from src.runtime.state import RuntimeState
from src.strategy.event_driven import (
    EarningsStatsTracker,
    EventDrivenParams,
    EventDrivenStrategy,
)
from src.strategy.trend_follow import TrendFollowParams, TrendFollowStrategy

LOG = logging.getLogger(__name__)


async def _run() -> None:
    """主异步入口."""

    # ── 1. 配置 + 日志 ──────────────────────────────────────────────
    settings = load_settings()
    setup_logging(settings.logs)
    LOG.info("=" * 60)
    LOG.info("ibkr2 趋势追踪 + 事件驱动交易系统启动")
    LOG.info("模式: %s | 地址: %s:%s", settings.connection.mode, settings.connection.host, settings.connection.port)
    LOG.info("=" * 60)

    strategies_config = _load_yaml("strategies.yaml")
    screener_config = _load_yaml("screener.yaml")

    # ── 2. 核心组件 ─────────────────────────────────────────────────
    ib = IB()
    conn_mgr = IBKRConnectionManager(ib, settings.connection)
    cache = DailyBarCache(ROOT / "data" / "market_data.sqlite")
    await cache.init()

    state = RuntimeState(ib=ib)
    state.settings = settings
    state.strategies_config = strategies_config

    # 交易排除名单（定投 ETF 等，不参与任何交易）——从 screener.yaml 加载
    from src.screener.filters import ScreenerParams

    state.excluded_symbols = ScreenerParams.from_yaml(screener_config).excluded_symbols
    if state.excluded_symbols:
        LOG.info("交易排除名单: %s", ", ".join(sorted(state.excluded_symbols)))

    # ── 3. 策略 / 风控 / 执行 / LLM ─────────────────────────────────
    tf_params = TrendFollowParams.from_yaml(strategies_config)
    ed_params = EventDrivenParams.from_yaml(strategies_config)

    llm = LLMClient(settings.llm)
    stats = EarningsStatsTracker(ROOT / "data" / "earnings_stats.json")
    notifier = Notifier(settings.notify)

    tf_strategy = TrendFollowStrategy(tf_params, cache)
    ed_strategy = EventDrivenStrategy(ed_params, cache, llm, stats)
    risk = RiskManager(
        settings.risk, settings.account, settings.connection.account,
        strategy_budgets={"TF": tf_params.position_pct, "ED": ed_params.position_pct},
    )
    executor = OrderExecutor(settings.risk, settings.connection.account)

    LOG.info("LLM 可用: %s (provider=%s fallback=%s)", llm.available, settings.llm.provider, settings.llm.fallback_provider)
    LOG.info("Telegram 通知: %s", notifier.enabled)

    # ── 4. 管线 ─────────────────────────────────────────────────────
    pipeline = TradingPipeline(
        ib=ib,
        conn_mgr=conn_mgr,
        cache=cache,
        state=state,
        settings=settings,
        screener_config=screener_config,
        tf_strategy=tf_strategy,
        ed_strategy=ed_strategy,
        risk=risk,
        executor=executor,
        root=ROOT,
        notifier=notifier,
    )

    # ── 5. 命令监听器（Telegram）─────────────────────────────────────
    listener = CommandListener(
        state, risk, executor, settings.notify, cache=cache,
        settle_cb=pipeline._settle_closed,
        persist_cb=lambda: state.save_positions(ROOT / "data" / "positions.json"),
    )
    listener_stop = asyncio.Event()

    # ── 6. 信号处理 ─────────────────────────────────────────────────
    def _sig_handler(*_: object) -> None:
        LOG.info("收到退出信号...")
        pipeline.request_stop()
        listener_stop.set()

    loop = asyncio.get_running_loop()
    try:
        loop.add_signal_handler(signal.SIGINT, _sig_handler)
        loop.add_signal_handler(signal.SIGTERM, _sig_handler)
    except NotImplementedError:
        pass

    # ── 7. 清理敏感凭据（P1-4）─────────────────────────────────────────
    for _key in ("IBKR_PASS", "TWS_TOTP_SECRET", "OPENAI_API_KEY"):
        os.environ.pop(_key, None)

    # ── 8. 运行（管线 + 命令监听器并发）──────────────────────────────
    try:
        await asyncio.gather(
            pipeline.run_forever(),
            listener.run(listener_stop),
        )
    finally:
        listener_stop.set()
        LOG.info("正在退出，持久化状态...")
        state.save_positions(ROOT / "data" / "positions.json")
        await cache.close()  # P1-1: WAL checkpoint + 关闭连接
        await notifier.close()  # P2-3: 关闭通知器连接池
        if conn_mgr.is_connected:
            conn_mgr.disconnect()
        LOG.info("ibkr2 已退出")


def main() -> None:
    """入口函数."""
    try:
        asyncio.run(_run())
    except KeyboardInterrupt:
        LOG.info("用户中断")


if __name__ == "__main__":
    main()

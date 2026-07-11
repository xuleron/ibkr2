"""ibkr2 启动入口 — Phase 1: 项目骨架 + IBKR 连接 + 数据拉取 + 日线缓存.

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

from ib_async import IB, util

from src.common.logger import setup_logging
from src.config.loader import load_settings
from src.data.cache import DailyBarCache
from src.data.ibkr_data import (
    IBKRConnectionManager,
    fetch_daily_bars_batch,
    fetch_spy_daily_bars,
)
from src.data.yfinance_fallback import fetch_daily_bars_batch as yf_fetch_batch
from src.runtime.state import RuntimeState
from src.screener.universe import fetch_sp500_symbols

LOG = logging.getLogger(__name__)


async def _run() -> None:
    """主异步入口."""

    # ── 1. 加载配置 ──────────────────────────────────────────────────
    settings = load_settings()

    # ── 2. 初始化日志 ────────────────────────────────────────────────
    setup_logging(settings.logs)
    LOG.info("=" * 60)
    LOG.info("ibkr2 Phase 1 启动")
    LOG.info("模式: %s | 地址: %s:%s", settings.connection.mode, settings.connection.host, settings.connection.port)
    LOG.info("=" * 60)

    # ── 3. 初始化组件 ────────────────────────────────────────────────
    ib = IB()
    conn_mgr = IBKRConnectionManager(ib, settings.connection)
    cache = DailyBarCache(ROOT / "data" / "market_data.sqlite")
    await cache.init()
    state = RuntimeState(ib=ib)
    state.settings = settings  # type: ignore[attr-defined]

    # ── 4. 连接 IBKR ─────────────────────────────────────────────────
    try:
        await conn_mgr.connect_with_retry()
        state.connected = True
        LOG.info("✓ IBKR 连接成功")
    except Exception as e:
        LOG.error("✗ IBKR 连接失败: %s", str(e))
        LOG.warning("将继续使用 yfinance 兜底数据源")
        state.connected = False

    # ── 5. 获取 S&P 500 成分股 ───────────────────────────────────────
    LOG.info("正在获取 S&P 500 成分股...")
    try:
        symbols = await fetch_sp500_symbols()
        state.universe = symbols
        LOG.info("✓ S&P 500 成分股: %d 只", len(symbols))
    except Exception as e:
        LOG.error("✗ S&P 500 成分股获取失败: %s", str(e))
        return

    # ── 6. 拉取 SPY 基准数据 ─────────────────────────────────────────
    LOG.info("正在拉取 SPY 基准日线...")
    spy_bars = None
    if state.connected:
        spy_bars = await fetch_spy_daily_bars(ib, settings.data.daily_bars_lookback_days)
        if spy_bars:
            await cache.store_bars("SPY", spy_bars, "ibkr")
            LOG.info("✓ SPY 日线: %d 条 (IBKR)", len(spy_bars))

    if not spy_bars:
        yf_results = await yf_fetch_batch(["SPY"], settings.data.daily_bars_lookback_days)
        if "SPY" in yf_results:
            await cache.store_bars("SPY", yf_results["SPY"], "yfinance")
            spy_bars = yf_results["SPY"]
            LOG.info("✓ SPY 日线: %d 条 (yfinance)", len(spy_bars))
        else:
            LOG.warning("✗ SPY 日线获取失败")

    # ── 7. 批量拉取全市场日线 ────────────────────────────────────────
    LOG.info("正在拉取全市场日线 (%d 只)...", len(symbols))

    # 检查哪些股票已有当日缓存
    from src.data.calendar import now_et

    today_str = now_et().strftime("%Y-%m-%d")
    missing_symbols: list[str] = []

    if settings.data.cache_enabled:
        for sym in symbols:
            fresh = await cache.is_fresh(sym, today_str)
            if not fresh:
                missing_symbols.append(sym)
        LOG.info("缓存命中: %d 只, 需拉取: %d 只", len(symbols) - len(missing_symbols), len(missing_symbols))
    else:
        missing_symbols = list(symbols)

    if missing_symbols:
        # 主数据源: IBKR
        ibkr_results: dict[str, list[dict]] = {}
        if state.connected:
            ibkr_results = await fetch_daily_bars_batch(ib, missing_symbols, settings.data)
            if ibkr_results:
                count = await cache.store_bars_batch(ibkr_results, "ibkr")
                LOG.info("✓ IBKR 日线缓存: %d 行 (来自 %d 只股票)", count, len(ibkr_results))

        # 兜底数据源: yfinance
        ibkr_got = set(ibkr_results.keys())
        yf_needed = [s for s in missing_symbols if s not in ibkr_got]
        if yf_needed:
            LOG.info("使用 yfinance 兜底拉取: %d 只...", len(yf_needed))
            yf_results = await yf_fetch_batch(yf_needed, settings.data.daily_bars_lookback_days)
            if yf_results:
                count = await cache.store_bars_batch(yf_results, "yfinance")
                LOG.info("✓ yfinance 日线缓存: %d 行 (来自 %d 只股票)", count, len(yf_results))

    # ── 8. 输出缓存统计 ──────────────────────────────────────────────
    stats = await cache.get_cache_stats()
    LOG.info("=" * 60)
    LOG.info("缓存统计:")
    LOG.info("  标的数: %s", stats["total_symbols"])
    LOG.info("  K线总数: %s", stats["total_bars"])
    LOG.info("  日期范围: %s ~ %s", stats["date_min"], stats["date_max"])
    LOG.info("  数据源: %s", stats["sources"])
    LOG.info("=" * 60)

    # ── 9. Phase 2: 趋势追踪全市场扫描 ───────────────────────────────
    LOG.info("正在执行趋势追踪全市场扫描...")
    try:
        from src.config.loader import _load_yaml
        from src.screener.filters import scan_universe
        from src.screener.candidate_pool import CandidatePool

        screener_config = _load_yaml("screener.yaml")
        candidates, spy_df = await scan_universe(symbols, cache, screener_config)

        pool = CandidatePool()
        pool.update(candidates)
        state.candidate_pool = pool
        state.spy_df = spy_df

        pool_stats = pool.stats()
        LOG.info("=" * 60)
        LOG.info("候选池统计:")
        LOG.info("  通过筛选: %d 只", pool_stats["total"])
        LOG.info("  最高分: %.1f", pool_stats.get("score_max", 0))
        LOG.info("  平均分: %.1f", pool_stats.get("score_avg", 0))
        LOG.info("  条件分布: %s", pool_stats.get("by_condition", {}))
        LOG.info("  Top 10:")
        for i, c in enumerate(pool.top(10)):
            LOG.info("    %d. %s | composite=%.1f | %s | RS=%.0f | RVOL=%.1f",
                     i + 1, c.symbol, c.composite_score, c.condition, c.rs_score, c.rvol)
        LOG.info("=" * 60)

        # 保存候选池快照
        pool_path = ROOT / "data" / "candidate_pool_snapshot.json"
        pool.save(pool_path)
    except Exception as e:
        LOG.warning("趋势追踪扫描失败: %s (将在管线中重试)", str(e))

    # ── 10. 持久化状态 ────────────────────────────────────────────────
    await cache.set_metadata("last_universe_date", today_str)
    await cache.set_metadata("last_universe_count", str(len(symbols)))

    # ── 11. 等待退出信号 ─────────────────────────────────────────────
    stop = asyncio.Event()

    def _sig_handler(*_: object) -> None:
        LOG.info("收到退出信号...")
        stop.set()

    loop = asyncio.get_running_loop()
    try:
        loop.add_signal_handler(signal.SIGINT, _sig_handler)
        loop.add_signal_handler(signal.SIGTERM, _sig_handler)
    except NotImplementedError:
        pass

    LOG.info("Phase 1 完成，等待退出信号 (Ctrl+C)...")
    await stop.wait()

    # ── 12. 优雅退出 ─────────────────────────────────────────────────
    LOG.info("正在退出...")
    if state.connected:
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

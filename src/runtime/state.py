"""运行时状态容器."""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import TYPE_CHECKING

import pandas as pd

if TYPE_CHECKING:
    from ib_async import IB

    from src.strategy.base import EntrySignal, Position

LOG = logging.getLogger(__name__)


@dataclass
class RuntimeState:
    """进程级运行状态，在各模块间共享.

    设计原则：
    - 简单 dataclass，不使用异步锁（单事件循环无竞争）
    - 持仓 / 熔断状态可持久化，支持崩溃恢复
    """

    ib: "IB | None" = None
    connected: bool = False
    market_phase: str = "CLOSED"
    account_id: str = ""  # 当前生效的 IBKR 账户（隔离 paper/live 持仓与下单）

    # 股票宇宙
    universe: list[str] = field(default_factory=list)
    universe_date: str = ""  # YYYYMMDD，宇宙刷新日期
    sector_map: dict[str, str] = field(default_factory=dict)  # symbol → GICS Sector
    excluded_symbols: frozenset[str] = frozenset()  # 交易排除名单（定投 ETF 等，不参与任何交易）

    # 日线数据缓存 (symbol → DataFrame)
    daily_bars_cache: dict[str, pd.DataFrame] = field(default_factory=dict)

    # SPY 基准
    spy_bars: pd.DataFrame | None = None

    # Phase 2: 候选池
    candidate_pool: object | None = None  # CandidatePool
    spy_df: pd.DataFrame | None = None

    # Phase 3+: 持仓与风控
    positions: dict[str, "Position"] = field(default_factory=dict)  # symbol → Position
    pending_queue: list["EntrySignal"] = field(default_factory=list)  # R3 排队信号
    day_start_equity: float = 0.0  # 当日起始净值，R2 计算亏损
    current_equity: float = 0.0  # 最新净值
    day_realized_pnl: float = 0.0  # 当日已实现盈亏（平仓累计），R2 熔断基于此（paper 也有效）
    streak: int = 0  # >0 连胜笔数，<0 连亏笔数（R7）
    r7_size_mult: float = 1.0  # R7 当前生效的降仓乘数（连胜2笔才恢复到1.0）
    vix: float = 0.0  # 最新 VIX
    vix_halved: bool = False  # R4 是否已因高 VIX 执行过减半（滞后恢复用）
    risk_halted: bool = False  # R2 熔断标记
    paused: bool = False  # 手动暂停开新仓（/pause 命令；退出与风控照常）
    no_retry_today: set[str] = field(default_factory=set)  # 当日下单失败不再重试的标的
    trading_day: str = ""  # 当前交易日 YYYY-MM-DD，跨日重置

    # Phase 5: 事件驱动
    earnings_calendar: dict[str, date] = field(default_factory=dict)  # symbol → 财报日
    earnings_today: list[str] = field(default_factory=list)  # 今日/昨日发财报的候选

    # 配置引用
    settings: object | None = None
    strategies_config: dict = field(default_factory=dict)

    # 循环时序标记
    last_rescan_at: float = 0.0  # 上次全市场重扫的时间戳 (monotonic)
    pre_market_done_date: str = ""  # 已跑完 PRE_MARKET 的日期
    post_market_done_date: str = ""  # 已跑完 POST_MARKET 的日期

    # ── 持仓持久化（崩溃恢复）──────────────────────────────────────

    def save_positions(self, path: Path) -> None:
        """保存持仓与风控状态到 JSON."""
        path.parent.mkdir(parents=True, exist_ok=True)
        data = {
            "trading_day": self.trading_day,
            "day_start_equity": self.day_start_equity,
            "day_realized_pnl": self.day_realized_pnl,
            "streak": self.streak,
            "r7_size_mult": self.r7_size_mult,
            "risk_halted": self.risk_halted,
            "vix_halved": self.vix_halved,
            "paused": self.paused,
            "no_retry_today": sorted(self.no_retry_today),
            "positions": {sym: p.to_dict() for sym, p in self.positions.items()},
            # 排队信号也持久化，崩溃恢复后不丢
            "pending_queue": [s.to_dict() for s in self.pending_queue],
            # 盘中状态持久化（R2-P1-10）：崩溃后 ED 窗口/宇宙不丢，无需等盘前重跑
            "universe": self.universe,
            "earnings_today": self.earnings_today,
            "pre_market_done_date": self.pre_market_done_date,
            "earnings_calendar": {k: v.isoformat() for k, v in self.earnings_calendar.items()},
        }
        path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
        LOG.info("持仓状态已保存: %s (%d positions)", path, len(self.positions))

    def load_positions(self, path: Path) -> None:
        """从 JSON 恢复持仓与风控状态."""
        if not path.is_file():
            return
        try:
            from src.strategy.base import EntrySignal, Position

            data = json.loads(path.read_text(encoding="utf-8"))
            self.trading_day = data.get("trading_day", "")
            self.day_start_equity = float(data.get("day_start_equity", 0.0))
            self.day_realized_pnl = float(data.get("day_realized_pnl", 0.0))
            self.streak = int(data.get("streak", 0))
            self.r7_size_mult = float(data.get("r7_size_mult", 1.0))
            self.risk_halted = bool(data.get("risk_halted", False))
            self.paused = bool(data.get("paused", False))
            self.vix_halved = bool(data.get("vix_halved", False))
            self.no_retry_today = set(data.get("no_retry_today", []))
            self.positions = {
                sym: Position.from_dict(pd_)
                for sym, pd_ in data.get("positions", {}).items()
            }
            self.pending_queue = [
                EntrySignal.from_dict(sd) for sd in data.get("pending_queue", [])
            ]
            # 盘中状态恢复（R2-P1-10）
            self.universe = data.get("universe", []) or self.universe
            self.earnings_today = data.get("earnings_today", [])
            self.pre_market_done_date = data.get("pre_market_done_date", "")
            from datetime import date as _date
            ec = {}
            for k, v in (data.get("earnings_calendar") or {}).items():
                try:
                    ec[k] = _date.fromisoformat(v)
                except Exception:
                    pass
            self.earnings_calendar = ec
            LOG.info("持仓状态已恢复: %s (%d positions, %d 排队)", path, len(self.positions), len(self.pending_queue))
        except Exception as e:
            LOG.warning("持仓状态恢复失败: %s: %s", path, e)

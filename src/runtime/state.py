"""运行时状态容器."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

import pandas as pd

if TYPE_CHECKING:
    from ib_async import IB


@dataclass
class RuntimeState:
    """进程级运行状态，在各模块间共享.

    设计原则：
    - 简单 dataclass，不使用异步锁（Phase 1 单线程无竞争）
    - 后续 Phase 按需扩展字段
    """

    ib: "IB | None" = None
    connected: bool = False
    market_phase: str = "CLOSED"

    # 股票宇宙
    universe: list[str] = field(default_factory=list)
    universe_date: str = ""  # YYYYMMDD，宇宙刷新日期

    # 日线数据缓存 (symbol → DataFrame)
    daily_bars_cache: dict[str, pd.DataFrame] = field(default_factory=dict)

    # SPY 基准
    spy_bars: pd.DataFrame | None = None

    # Phase 2: 候选池
    candidate_pool: object | None = None  # CandidatePool
    spy_df: pd.DataFrame | None = None

    # Phase 3+ 扩展占位
    # positions: dict = field(default_factory=dict)
    # risk_metrics: dict = field(default_factory=dict)

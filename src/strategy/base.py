"""策略抽象基类 + 入场信号 / 持仓数据模型."""

from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime, timezone

LOG = logging.getLogger(__name__)


# ── 数据模型 ──────────────────────────────────────────────────────────


@dataclass
class EntrySignal:
    """策略产生的入场信号（尚未定仓、尚未过风控）.

    风控 R1 用 entry_price 与 stop_price 计算仓位。
    """

    symbol: str
    strategy: str  # "TF" (趋势追踪) | "ED" (事件驱动)
    entry_price: float  # 参考入场价（最新价）
    stop_price: float  # 初始止损价
    direction: str = "LONG"  # 当前只做多
    reason: str = ""  # 触发原因（日志/审计）
    score: float = 0.0  # 信号质量分（TF 用 composite）
    meta: dict = field(default_factory=dict)  # 策略私有元数据（如跳空幅度、LLM 判断）
    created_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

    @property
    def risk_per_share(self) -> float:
        """每股风险 = |入场价 - 止损价|."""
        return abs(self.entry_price - self.stop_price)

    def to_dict(self) -> dict:
        return {
            "symbol": self.symbol,
            "strategy": self.strategy,
            "entry_price": self.entry_price,
            "stop_price": self.stop_price,
            "direction": self.direction,
            "reason": self.reason,
            "score": self.score,
            "meta": self.meta,
            "created_at": self.created_at,
        }

    @classmethod
    def from_dict(cls, d: dict) -> "EntrySignal":
        return cls(
            symbol=d["symbol"],
            strategy=d["strategy"],
            entry_price=float(d["entry_price"]),
            stop_price=float(d["stop_price"]),
            direction=d.get("direction", "LONG"),
            reason=d.get("reason", ""),
            score=float(d.get("score", 0.0)),
            meta=d.get("meta", {}),
            created_at=d.get("created_at", ""),
        )


@dataclass
class Position:
    """已建仓的持仓，跨轮次持久化以便崩溃恢复."""

    symbol: str
    strategy: str  # "TF" | "ED" | "ADOPTED"
    shares: float  # 股数（IBKR 支持碎股，可能非整数）
    entry_price: float
    stop_price: float
    entry_date: str  # YYYY-MM-DD (ET)
    direction: str = "LONG"
    high_water_mark: float = 0.0  # 建仓后最高价，用于移动止损
    r_unit: float = 0.0  # 每股初始风险，用于 R 倍数止盈
    scaled_out: bool = False  # 是否已 3R 减仓 50%
    exit_reason: str = ""
    account: str = ""  # 所属 IBKR 账户（隔离 paper/live，防跨账户误平仓）
    settled: bool = False  # 是否已结算（防手动平仓+崩溃后 sync 双结算 streak）
    meta: dict = field(default_factory=dict)
    opened_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

    def to_dict(self) -> dict:
        return {
            "symbol": self.symbol,
            "strategy": self.strategy,
            "shares": self.shares,
            "entry_price": self.entry_price,
            "stop_price": self.stop_price,
            "entry_date": self.entry_date,
            "direction": self.direction,
            "high_water_mark": self.high_water_mark,
            "r_unit": self.r_unit,
            "scaled_out": self.scaled_out,
            "exit_reason": self.exit_reason,
            "account": self.account,
            "settled": self.settled,
            "meta": self.meta,
            "opened_at": self.opened_at,
        }

    @classmethod
    def from_dict(cls, d: dict) -> "Position":
        return cls(
            symbol=d["symbol"],
            strategy=d["strategy"],
            shares=float(d["shares"]),
            entry_price=float(d["entry_price"]),
            stop_price=float(d["stop_price"]),
            entry_date=d["entry_date"],
            direction=d.get("direction", "LONG"),
            high_water_mark=float(d.get("high_water_mark", 0.0)),
            r_unit=float(d.get("r_unit", 0.0)),
            scaled_out=bool(d.get("scaled_out", False)),
            exit_reason=d.get("exit_reason", ""),
            account=d.get("account", ""),
            settled=bool(d.get("settled", False)),
            meta=d.get("meta", {}),
            opened_at=d.get("opened_at", ""),
        )


@dataclass
class ExitDecision:
    """退出决策."""

    position: Position
    reason: str  # 退出原因
    exit_shares: int  # 平仓股数（可能是部分减仓）
    kind: str = "FULL"  # "FULL" 全平 | "PARTIAL" 部分减仓 | "TRAIL" 移动止损上移(不平仓)
    new_stop: float | None = None  # kind=="TRAIL" 时的新止损价


# ── 策略抽象基类 ──────────────────────────────────────────────────────


class Strategy(ABC):
    """策略抽象基类.

    职责边界：
    - 只产生 EntrySignal / ExitDecision，不下单、不定仓
    - 定仓由 RiskManager（R1）负责，执行由 OrderExecutor 负责
    """

    name: str = "base"

    @abstractmethod
    async def evaluate(self, *args, **kwargs) -> list[EntrySignal]:
        """评估当前市场，产生入场信号列表."""
        raise NotImplementedError

    @abstractmethod
    async def check_exits(self, *args, **kwargs) -> list[ExitDecision]:
        """检查现有持仓的退出条件."""
        raise NotImplementedError

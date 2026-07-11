"""Pydantic 配置模型 — ibkr2 精简版."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, model_validator


class ConnectionConfig(BaseModel):
    """IBKR 连接配置."""

    host: str = "127.0.0.1"
    port: int = Field(ge=1, le=65535, default=4002)
    client_id: int = Field(ge=1, le=32, default=10)
    account: str = ""
    mode: Literal["paper", "live"] = "paper"
    connect_timeout: int = Field(ge=5, le=120, default=30)
    reconnect_delays: list[int] = Field(default=[5, 15, 30, 60, 120])


class DataConfig(BaseModel):
    """数据配置."""

    daily_bars_lookback_days: int = Field(ge=60, le=730, default=365)
    cache_enabled: bool = True
    batch_concurrency: int = Field(ge=1, le=50, default=10)
    request_retries: int = Field(ge=1, le=10, default=3)
    request_retry_delay_sec: float = Field(ge=0.5, le=30, default=5.0)


class UniverseConfig(BaseModel):
    """股票宇宙配置."""

    provider: Literal["wikipedia"] = "wikipedia"
    # 注：宇宙缓存按日期在 universe.py 内部管理，无需额外开关


class LogsConfig(BaseModel):
    """日志配置."""

    level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    format: Literal["text", "json"] = "text"
    dir: str = "logs"


class AccountConfig(BaseModel):
    """账户资金配置."""

    # 是否从 IBKR 实时净值取总资金；否则用 fallback_equity
    use_ibkr_equity: bool = True
    # 无法连 IBKR 时的兜底总资金（美元）
    fallback_equity: float = Field(gt=0, default=5000.0)


class RiskConfig(BaseModel):
    """R1-R8 风控配置."""

    # R1: 单笔风险占总资金比例
    per_trade_pct: float = Field(gt=0, le=0.1, default=0.02)
    # R1: 单笔最大占用资金上限（paper 防 $1M 乱开仓）
    max_position_capital: float = Field(gt=0, default=5000.0)
    # R2: 当日最大亏损比例，超过则熔断
    max_daily_loss_pct: float = Field(gt=0, le=0.5, default=0.04)
    # 当日入场仓平仓所需最小亏损比例（防日内频繁交易）
    same_day_exit_loss_pct: float = Field(gt=0, le=0.5, default=0.04)
    # R3: 最大同时持仓数
    max_positions: int = Field(ge=1, le=50, default=5)
    # R4: VIX 拒绝/减半阈值
    vix_reject: float = Field(gt=0, default=30.0)
    vix_halve: float = Field(gt=0, default=40.0)
    # R4: VIX 减半后的恢复系数——VIX 回落到 vix_halve×此系数 之下才解除减半状态
    # (滞后区间防止在阈值附近反复减半)
    vix_recovery_factor: float = Field(gt=0, le=1, default=0.9)
    # R6: 同行业最大持仓数
    max_per_sector: int = Field(ge=1, le=20, default=2)
    # 单只股票占用资金不超过总资金比例（防高波股 TSLA 等吃掉过多资金）
    max_single_position_pct: float = Field(gt=0, le=1, default=0.10)
    # R7: 连亏降仓乘数
    losing_streak_3_mult: float = Field(gt=0, le=1, default=0.75)
    losing_streak_5_mult: float = Field(gt=0, le=1, default=0.5)
    # R8: 周五禁开新仓的时间 (ET, HH:MM)
    friday_cutoff: str = "14:00"
    # 全局: 收盘前禁开新仓时间 (ET, HH:MM)
    market_close_cutoff: str = "15:30"
    # 成交滑点模拟 (paper)
    slippage_pct: float = Field(ge=0, le=0.05, default=0.002)

    # PDT (Pattern Day Trader) 限制开关.
    # 法规上 PDT 限制已取消，IBKR 升级中很快也会取消。
    # 届时将此项设为 false 即可完全跳过 PDT 检查（唯一开关）。
    pdt_enabled: bool = True
    # PDT 仅对净值低于此额度的账户生效 (美元)
    pdt_min_equity: float = Field(gt=0, default=25000.0)

    # 持仓接管：启动/盘前把账户里系统未管理的常规持仓（非排除名单）
    # 纳入系统管理（按当前价 -7% 止损），ETF 等排除名单标的不接管。
    adopt_untracked_positions: bool = True
    # 接管止损比例（当前价 × (1 - 此值)）
    adopt_stop_loss_pct: float = Field(gt=0, le=0.5, default=0.07)

    @model_validator(mode="after")
    def _validate_semantics(self) -> "RiskConfig":
        """语义校验（P2-3）."""
        if self.vix_reject > self.vix_halve:
            raise ValueError(f"vix_reject ({self.vix_reject}) 应 ≤ vix_halve ({self.vix_halve})")
        if self.same_day_exit_loss_pct > self.max_daily_loss_pct:
            raise ValueError(
                f"same_day_exit_loss_pct ({self.same_day_exit_loss_pct}) 应 ≤ "
                f"max_daily_loss_pct ({self.max_daily_loss_pct})"
            )
        return self


class LLMConfig(BaseModel):
    """LLM 财报判断配置 (api_key 走环境变量)."""

    enabled: bool = True
    provider: Literal["openai", "claude", "gemini", "deepseek"] = "openai"
    model: str = "gpt-4o-mini"
    fallback_provider: Literal["openai", "claude", "gemini", "deepseek", ""] = "claude"
    timeout_sec: float = Field(gt=0, le=60, default=5.0)


class LoopConfig(BaseModel):
    """时序管线循环间隔 (秒)."""

    active_interval_sec: int = Field(ge=10, le=3600, default=120)
    base_window_interval_sec: int = Field(ge=10, le=3600, default=300)
    rescan_interval_sec: int = Field(ge=60, le=14400, default=1800)
    # 断连重试间隔
    reconnect_interval_sec: int = Field(ge=10, le=600, default=120)


class NotifyConfig(BaseModel):
    """通知配置 (Telegram；token/chat_id 走环境变量)."""

    enabled: bool = True
    prefix: str = "ibkr2"  # 消息前缀，便于多实例区分
    timeout_sec: float = Field(gt=0, le=60, default=10.0)
    # 事件级开关
    notify_trades: bool = True     # 建仓/平仓
    notify_risk: bool = True       # 熔断/减半/拒单
    notify_system: bool = True     # 启动/断连/退出
    # Telegram 命令交互（token/chat_id 走环境变量）
    commands_enabled: bool = True


class Settings(BaseModel):
    """顶层配置模型."""

    connection: ConnectionConfig = Field(default_factory=ConnectionConfig)
    data: DataConfig = Field(default_factory=DataConfig)
    universe: UniverseConfig = Field(default_factory=UniverseConfig)
    logs: LogsConfig = Field(default_factory=LogsConfig)
    account: AccountConfig = Field(default_factory=AccountConfig)
    risk: RiskConfig = Field(default_factory=RiskConfig)
    llm: LLMConfig = Field(default_factory=LLMConfig)
    loop: LoopConfig = Field(default_factory=LoopConfig)
    notify: NotifyConfig = Field(default_factory=NotifyConfig)

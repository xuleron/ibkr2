"""Pydantic 配置模型 — ibkr2 精简版."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field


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
    cache_daily: bool = True


class LogsConfig(BaseModel):
    """日志配置."""

    level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    format: Literal["text", "json"] = "text"
    dir: str = "logs"


class Settings(BaseModel):
    """顶层配置模型."""

    connection: ConnectionConfig = Field(default_factory=ConnectionConfig)
    data: DataConfig = Field(default_factory=DataConfig)
    universe: UniverseConfig = Field(default_factory=UniverseConfig)
    logs: LogsConfig = Field(default_factory=LogsConfig)

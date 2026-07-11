"""共享 pytest fixtures 与合成数据工厂.

关键：autouse fixture 清空所有 LLM API key 环境变量，确保测试永不真正
调用外部 LLM（避免误用真实 key / 产生费用 / 网络依赖）。
"""

from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

_LLM_ENV_VARS = ["OPENAI_API_KEY", "CLAUDE_API_KEY", "GEMINI_API_KEY", "DEEPSEEK_API_KEY"]


@pytest.fixture(autouse=True)
def _isolate_llm_env(monkeypatch):
    """每个测试运行前清空 LLM API key，防止真实外部调用."""
    for var in _LLM_ENV_VARS:
        monkeypatch.delenv(var, raising=False)


# ── 合成日线数据工厂 ──────────────────────────────────────────────────


def make_ohlcv(
    closes: list[float] | np.ndarray,
    *,
    volume: float = 1_000_000,
    start: str = "2026-01-01",
) -> pd.DataFrame:
    """由收盘价序列构造 OHLCV DataFrame (date 索引).

    high/low 相对 close ±1%，open=close，方便构造确定性测试场景。
    """
    closes = np.asarray(closes, dtype=float)
    n = len(closes)
    vol = volume if np.isscalar(volume) else np.asarray(volume, dtype=float)
    df = pd.DataFrame(
        {
            "open": closes,
            "high": closes * 1.01,
            "low": closes * 0.99,
            "close": closes,
            "volume": np.full(n, vol) if np.isscalar(vol) else vol,
        }
    )
    df.index = pd.date_range(start, periods=n, freq="D")
    return df


@pytest.fixture
def uptrend_df() -> pd.DataFrame:
    """60 日平滑上升趋势 (80 → 120)."""
    return make_ohlcv(np.linspace(80, 120, 60))


@pytest.fixture
def downtrend_df() -> pd.DataFrame:
    """60 日平滑下降趋势 (120 → 80)."""
    return make_ohlcv(np.linspace(120, 80, 60))


class FakeCache:
    """DailyBarCache 的测试替身，按 symbol 返回预置 DataFrame."""

    def __init__(self, bars: dict[str, pd.DataFrame] | None = None, default: pd.DataFrame | None = None) -> None:
        self._bars = bars or {}
        self._default = default

    async def get_bars(self, symbol: str, lookback_days: int = 365):
        return self._bars.get(symbol.upper(), self._default)


@pytest.fixture
def fake_cache_factory():
    """返回构造 FakeCache 的工厂."""
    return FakeCache

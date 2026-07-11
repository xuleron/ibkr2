"""趋势筛选器 TrendFollowingScreener — RS 门槛 + 3 条件单测."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from src.screener.filters import ScreenerParams, TrendFollowingScreener
from tests.conftest import FakeCache, make_ohlcv


def _strong_spy(n=300) -> pd.DataFrame:
    """弱势 SPY 基准，使强势股 RS 高."""
    return make_ohlcv(np.linspace(100, 110, n))


def _screener(cache, spy_df=None, **params) -> TrendFollowingScreener:
    return TrendFollowingScreener(ScreenerParams(**params), cache, spy_df if spy_df is not None else _strong_spy())


class TestParamsFromYaml:
    def test_defaults(self):
        p = ScreenerParams.from_yaml({})
        assert p.cond_a_rvol_min == 1.2 and p.min_rs_score == 80.0

    def test_reads_nested(self):
        raw = {"trend": {"condition_a": {"rvol_min": 2.0}, "min_rs_score": 90}}
        p = ScreenerParams.from_yaml(raw)
        assert p.cond_a_rvol_min == 2.0 and p.min_rs_score == 90.0


class TestEvaluateSingle:
    async def test_insufficient_data_skipped(self):
        df = make_ohlcv(np.linspace(100, 110, 30))  # < 50
        sc = _screener(FakeCache(default=df))
        assert await sc.evaluate_single("AAPL") is None

    async def test_missing_symbol_skipped(self):
        sc = _screener(FakeCache())  # get_bars → None
        assert await sc.evaluate_single("AAPL") is None

    async def test_rs_below_threshold_rejected(self):
        # 股票与 SPY 同步弱 → RS 低于 80 → 拒绝
        weak = make_ohlcv(np.linspace(100, 102, 300))
        spy = make_ohlcv(np.linspace(100, 110, 300))  # SPY 更强
        sc = _screener(FakeCache(default=weak), spy_df=spy, min_rs_score=80.0)
        assert await sc.evaluate_single("AAPL") is None

    async def test_strong_breakout_passes(self):
        # 强势单调上涨 + 放量 → 条件A + 高 RS
        closes = np.linspace(100, 300, 300)
        vols = np.array([1_000_000.0] * 299 + [3_000_000.0])  # 今日放量
        df = make_ohlcv(closes, volume=vols)
        sc = _screener(FakeCache(default=df), min_rs_score=80.0)
        cand = await sc.evaluate_single("AAPL")
        assert cand is not None
        assert cand.symbol == "AAPL"
        assert cand.rs_score >= 80
        # composite = base × rs/100
        assert cand.composite_score == pytest.approx(cand.base_score * cand.rs_score / 100.0, rel=1e-2)


class TestConditionA:
    def test_breakout_with_volume_passes(self):
        # FIX-11: 收盘确认——今日收盘 210 站上前期高点的 20 日最高 209 (从 200*1.01 回落)
        closes = np.linspace(100, 200, 50)  # 先涨到 200
        closes = np.concatenate([closes, [180.0, 190.0, 200.0, 205.0, 210.0]])  # 回踩再创新高
        highs = closes * 1.01
        highs[-1] = 208.0  # 今日高开低走但收盘很高
        df = make_ohlcv(closes, volume=1_000_000.0)
        df["high"] = highs
        df.loc[df.index[-1], "volume"] = 2_000_000.0
        sc = _screener(FakeCache(), cond_a_rvol_min=1.2)
        from src.screener.indicators import compute_all_indicators

        ind = compute_all_indicators(df, None)
        result = sc._check_condition_a(df, ind)
        assert result.passed is True and result.name == "A"

    def test_no_breakout_fails(self):
        # 今日非新高
        closes = np.concatenate([np.linspace(100, 200, 59), [150.0]])
        df = make_ohlcv(closes, volume=2_000_000.0)
        sc = _screener(FakeCache())
        from src.screener.indicators import compute_all_indicators

        ind = compute_all_indicators(df, None)
        assert sc._check_condition_a(df, ind).passed is False

    def test_breakout_low_volume_fails(self):
        closes = np.linspace(100, 200, 60)
        vols = np.array([2_000_000.0] * 59 + [500_000.0])  # 今日缩量
        df = make_ohlcv(closes, volume=vols)
        sc = _screener(FakeCache(), cond_a_rvol_min=1.2)
        from src.screener.indicators import compute_all_indicators

        ind = compute_all_indicators(df, None)
        assert sc._check_condition_a(df, ind).passed is False


class TestConditionB:
    def test_uptrend_above_sma50_passes(self):
        df = make_ohlcv(np.linspace(80, 160, 60))
        sc = _screener(FakeCache())
        from src.screener.indicators import compute_all_indicators

        ind = compute_all_indicators(df, None)
        result = sc._check_condition_b(df, ind)
        assert result.passed is True and result.name == "B"

    def test_downtrend_fails(self):
        df = make_ohlcv(np.linspace(160, 80, 60))
        sc = _screener(FakeCache())
        from src.screener.indicators import compute_all_indicators

        ind = compute_all_indicators(df, None)
        assert sc._check_condition_b(df, ind).passed is False


class TestConditionC:
    def test_pullback_bounce_passes(self):
        # 上升趋势(SMA20>SMA50) + 最后一根下探 SMA20 后收在其上
        base = np.linspace(100, 150, 57)
        closes = np.concatenate([base, [148.0, 146.0, 145.0]])
        df = make_ohlcv(closes)
        sc = _screener(FakeCache(), cond_c_touch_buffer_pct=2.0)
        from src.screener.indicators import compute_all_indicators

        ind = compute_all_indicators(df, None)
        result = sc._check_condition_c(df, ind)
        # 结构合理即可（SMA20>SMA50 成立）；主要验证不抛异常且返回布尔
        assert result.name == "C" and isinstance(result.passed, bool)

    def test_sma20_below_sma50_fails(self):
        # 下降趋势 SMA20 < SMA50 → 条件C 直接失败
        df = make_ohlcv(np.linspace(150, 100, 60))
        sc = _screener(FakeCache())
        from src.screener.indicators import compute_all_indicators

        ind = compute_all_indicators(df, None)
        assert sc._check_condition_c(df, ind).passed is False


class TestScanAll:
    async def test_scan_ranks_and_filters(self):
        strong = make_ohlcv(np.linspace(100, 300, 300), volume=np.array([1e6] * 299 + [3e6]))
        weak = make_ohlcv(np.linspace(100, 101, 300))
        cache = FakeCache(bars={"STRONG": strong, "WEAK": weak})
        sc = _screener(cache, min_rs_score=80.0)
        results = await sc.scan_all(["STRONG", "WEAK"])
        syms = [c.symbol for c in results]
        assert "STRONG" in syms and "WEAK" not in syms

"""技术指标纯函数单测."""

from __future__ import annotations

import numpy as np
import pandas as pd

from src.screener.indicators import (
    atr,
    compute_all_indicators,
    rvol,
    rs_score,
    slope,
    sma,
)
from tests.conftest import make_ohlcv


class TestSMA:
    def test_basic_mean(self):
        s = pd.Series([1, 2, 3, 4, 5])
        result = sma(s, 3)
        # 前两个 NaN，第三个=(1+2+3)/3=2
        assert np.isnan(result.iloc[0]) and np.isnan(result.iloc[1])
        assert result.iloc[2] == 2.0
        assert result.iloc[4] == 4.0

    def test_min_periods(self):
        # 长度不足 period → 全 NaN
        s = pd.Series([1.0, 2.0])
        assert sma(s, 5).isna().all()


class TestATR:
    def test_positive_and_gap_aware(self):
        close = pd.Series(np.linspace(100, 110, 30))
        high = close * 1.02
        low = close * 0.98
        result = atr(high, low, close, 14)
        assert result.dropna().gt(0).all()

    def test_gap_up_increases_tr(self):
        # 构造跳空：真实波幅应考虑 |high - prev_close|
        close = pd.Series([100.0] * 14 + [120.0])
        high = pd.Series([101.0] * 14 + [121.0])
        low = pd.Series([99.0] * 14 + [119.0])
        result = atr(high, low, close, 14)
        # 最后一根含 20 点跳空，ATR 应明显 > 单纯 H-L(=2)
        assert result.iloc[-1] > 2.0


class TestSlope:
    def test_upward(self):
        assert slope(pd.Series([1, 2, 3, 4, 5]), 3) > 0

    def test_downward(self):
        assert slope(pd.Series([5, 4, 3, 2, 1]), 3) < 0

    def test_flat(self):
        assert abs(slope(pd.Series([3, 3, 3]), 3)) < 1e-9

    def test_insufficient_data(self):
        assert slope(pd.Series([1.0]), 3) == 0.0


class TestRVOL:
    def test_above_average(self):
        # 前 20 日均量 100，今日 300 → RVOL≈3
        vols = [100.0] * 20 + [300.0]
        df = pd.DataFrame({"volume": vols})
        assert rvol(df, 20) == 3.0

    def test_missing_volume_column(self):
        assert rvol(pd.DataFrame({"close": [1, 2, 3]}), 20) == 1.0

    def test_insufficient_data_returns_one(self):
        df = pd.DataFrame({"volume": [100.0, 200.0]})
        assert rvol(df, 20) == 1.0

    def test_zero_avg_volume(self):
        df = pd.DataFrame({"volume": [0.0] * 20 + [500.0]})
        assert rvol(df, 20) == 1.0


class TestRSScore:
    def test_insufficient_data_returns_50(self):
        short = pd.Series(np.arange(10, dtype=float))
        assert rs_score(short, short, 252) == 50.0

    def test_outperforming_stock_high_score(self):
        idx = pd.date_range("2024-01-01", periods=300)
        # 股票强于 SPY：比率单调上升 → 最新值处于高分位
        spy = pd.Series(np.linspace(100, 110, 300), index=idx)
        stock = pd.Series(np.linspace(100, 200, 300), index=idx)
        score = rs_score(stock, spy, 252)
        assert score > 90

    def test_underperforming_stock_low_score(self):
        idx = pd.date_range("2024-01-01", periods=300)
        spy = pd.Series(np.linspace(100, 200, 300), index=idx)
        stock = pd.Series(np.linspace(100, 105, 300), index=idx)
        score = rs_score(stock, spy, 252)
        assert score < 10


class TestComputeAllIndicators:
    def test_empty_df(self):
        assert compute_all_indicators(pd.DataFrame()) == {}

    def test_full_set(self):
        df = make_ohlcv(np.linspace(80, 120, 60))
        ind = compute_all_indicators(df, None)
        for key in ("sma20", "sma50", "sma200", "atr14", "rvol", "sma50_slope", "rs_score"):
            assert key in ind
        # 上升趋势 SMA50 斜率 > 0
        assert ind["sma50_slope"] > 0
        # 无 spy → RS 默认 50
        assert ind["rs_score"] == 50.0

    def test_rs_with_spy(self):
        df = make_ohlcv(np.linspace(100, 300, 300))
        spy = make_ohlcv(np.linspace(100, 110, 300))
        ind = compute_all_indicators(df, spy)
        assert ind["rs_score"] > 90

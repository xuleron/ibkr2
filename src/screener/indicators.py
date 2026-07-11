"""技术指标计算 — 纯函数，接收 pd.Series/DataFrame，返回计算结果."""

from __future__ import annotations

import numpy as np
import pandas as pd


def sma(close: pd.Series, period: int) -> pd.Series:
    """简单移动平均线."""
    return close.rolling(window=period, min_periods=period).mean()


def atr(
    high: pd.Series, low: pd.Series, close: pd.Series, period: int = 14
) -> pd.Series:
    """平均真实波幅 (Average True Range).

    包含跳空调整: true_range = max(H-L, |H-C_prev|, |L-C_prev|)
    """
    prev_close = close.shift(1)
    tr1 = high - low
    tr2 = (high - prev_close).abs()
    tr3 = (low - prev_close).abs()
    true_range = pd.concat([tr1, tr2, tr3], axis=1).max(axis=1)
    return true_range.rolling(window=period, min_periods=period).mean()


def slope(series: pd.Series, lookback_days: int = 3) -> float:
    """线性回归斜率.

    对最近 N 个数据点做线性回归，返回斜率系数.
    正值 = 上升趋势，负值 = 下降趋势.

    Args:
        series: 价格序列 (如收盘价或均线)
        lookback_days: 回看天数

    Returns:
        斜率系数
    """
    if len(series) < lookback_days:
        return 0.0
    y = series.iloc[-lookback_days:].values
    x = np.arange(lookback_days)
    # 最小二乘拟合
    slope_val, _ = np.polyfit(x, y, 1)
    return float(slope_val)


def rvol(df: pd.DataFrame, period: int = 20) -> float:
    """相对成交量 (Relative Volume).

    RVOL = 今日成交量 / 过去 N 日均成交量.

    Args:
        df: DataFrame 含 'volume' 列
        period: 均量回看周期

    Returns:
        RVOL 值，数据不足时返回 1.0
    """
    if df.empty or "volume" not in df.columns:
        return 1.0
    volume = df["volume"]
    if len(volume) < period + 1:
        return 1.0
    avg_volume = volume.iloc[-(period + 1) : -1].mean()
    if avg_volume <= 0:
        return 1.0
    return float(volume.iloc[-1] / avg_volume)


def _rs_single(symbol_close: pd.Series, spy_close: pd.Series, lookback_days: int) -> float:
    """单时间窗 RS 百分位评分."""
    if len(symbol_close) < lookback_days or len(spy_close) < lookback_days:
        return 50.0
    common_dates = symbol_close.index.intersection(spy_close.index)
    if len(common_dates) < lookback_days:
        return 50.0
    sym = symbol_close.loc[common_dates].iloc[-lookback_days:]
    spy = spy_close.loc[common_dates].iloc[-lookback_days:]
    rs_ratio = sym / spy
    latest_ratio = rs_ratio.iloc[-1]
    percentile = (rs_ratio < latest_ratio).sum() / len(rs_ratio) * 100
    return float(percentile)


def rs_score(
    symbol_close: pd.Series,
    spy_close: pd.Series,
    lookback_days: int = 252,
) -> float:
    """多时间框架加权相对强度评分 (FIX-12).

    三分窗：252d×0.2 + 126d×0.3 + 63d×0.5
    滚动窗口使板块轮动时 RS 在 2-6 周而不是 2-3 月内反映变化。

    Returns:
        RS 百分位评分 (0-100)，数据不足时返回 50.0
    """
    rs_long = _rs_single(symbol_close, spy_close, 252)
    rs_med = _rs_single(symbol_close, spy_close, 126)
    rs_short = _rs_single(symbol_close, spy_close, 63)
    return rs_long * 0.2 + rs_med * 0.3 + rs_short * 0.5


def compute_all_indicators(
    df: pd.DataFrame, spy_df: pd.DataFrame | None = None, sma50_slope_days: int = 3
) -> dict:
    """一次性计算所有指标.

    Args:
        df: 股票 OHLCV DataFrame (index=date)
        spy_df: SPY 基准 DataFrame，用于 RS 计算
        sma50_slope_days: SMA50 斜率的线性回归回看天数（来自 screener 配置）

    Returns:
        指标字典: {
            'sma20': Series, 'sma50': Series, 'sma200': Series,
            'atr14': Series, 'rvol': float, 'sma50_slope': float,
            'rs_score': float
        }
    """
    result: dict = {}

    if df.empty:
        return result

    close = df["close"]
    high = df["high"] if "high" in df.columns else close
    low = df["low"] if "low" in df.columns else close

    result["sma20"] = sma(close, 20)
    result["sma50"] = sma(close, 50)
    result["sma200"] = sma(close, 200)
    result["atr14"] = atr(high, low, close, 14)
    result["rvol"] = rvol(df, 20)

    # SMA50 斜率（回看天数来自配置，R2-P1-11）
    sma50_series = result["sma50"]
    days = max(2, int(sma50_slope_days))
    if len(sma50_series.dropna()) >= days:
        result["sma50_slope"] = slope(sma50_series.dropna(), days)
    else:
        result["sma50_slope"] = 0.0

    # RS 评分
    if spy_df is not None and not spy_df.empty and "close" in spy_df.columns:
        result["rs_score"] = rs_score(close, spy_df["close"], 252)
    else:
        result["rs_score"] = 50.0

    return result

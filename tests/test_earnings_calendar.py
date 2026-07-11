"""财报日历单测（round2 批2）：类型兼容 + T+0/T+1/T+2 窗口."""

from __future__ import annotations

from datetime import date, datetime
from unittest.mock import patch

import pandas as pd
import pytest

from src.data import calendar as cal


class TestToDate:
    def test_pandas_timestamp(self):
        assert cal._to_date(pd.Timestamp("2026-07-08 09:30")) == date(2026, 7, 8)

    def test_datetime(self):
        assert cal._to_date(datetime(2026, 7, 8, 16, 0)) == date(2026, 7, 8)

    def test_str(self):
        assert cal._to_date("2026-07-08") == date(2026, 7, 8)
        assert cal._to_date("2026-07-08T09:30:00") == date(2026, 7, 8)

    def test_date(self):
        assert cal._to_date(date(2026, 7, 8)) == date(2026, 7, 8)

    def test_none_and_garbage(self):
        assert cal._to_date(None) is None
        assert cal._to_date("") is None
        assert cal._to_date("garbage") is None


class TestGetEarningsCalendar:
    async def test_takes_most_recent_past(self):
        # get_earnings_dates 返回历史+未来，应取 ≤ ref 中最近的一个
        ref = date(2026, 7, 10)
        df = pd.DataFrame(
            index=pd.to_datetime(["2026-10-15", "2026-07-08", "2026-04-05", "2027-01-10"])
        )

        class _Ticker:
            def get_earnings_dates(self, limit=8):
                return df

        with patch("yfinance.Ticker", return_value=_Ticker()):
            out = await cal.get_earnings_calendar(["AAPL"], reference=ref)
        assert out["AAPL"] == date(2026, 7, 8)  # 最近已过

    async def test_no_past_date_skipped(self):
        ref = date(2026, 7, 10)
        df = pd.DataFrame(index=pd.to_datetime(["2026-10-15"]))  # 全在未来

        class _Ticker:
            def get_earnings_dates(self, limit=8):
                return df

        with patch("yfinance.Ticker", return_value=_Ticker()):
            out = await cal.get_earnings_calendar(["AAPL"], reference=ref)
        assert "AAPL" not in out


class TestGetTodaysEarnings:
    async def test_t0_t1_window_excludes_t2(self):
        # 对齐设计：只 T+0/T+1，排除 T+2（R3-P1-3）
        ref = date(2026, 7, 10)  # 周五
        cal_map = {
            "T0": date(2026, 7, 10),   # 当日
            "T1": date(2026, 7, 9),    # 前1交易日
            "T2": date(2026, 7, 8),    # 前2交易日 → 应排除
            "OLD": date(2026, 7, 1),   # 太早
        }
        with patch.object(cal, "get_earnings_calendar", return_value=cal_map), \
             patch.object(cal, "_prev_trading_days", return_value=[date(2026, 7, 9)]):
            hits, calendar = await cal.get_todays_earnings(list(cal_map), reference=ref)
        assert set(hits) == {"T0", "T1"}
        assert "T2" not in hits and "OLD" not in hits
        assert calendar == cal_map  # 返回真实财报日映射


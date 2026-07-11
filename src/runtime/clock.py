"""时间工具 — ET 时区、交易日判断、市场阶段."""

from __future__ import annotations

import logging
from datetime import date, datetime, time
from typing import Literal
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")

LOG = logging.getLogger(__name__)

# 市场阶段类型
MarketPhase = Literal["PRE_MARKET", "ACTIVE", "BASE_WINDOW", "POST_MARKET", "CLOSED"]

# 交易时段边界 (ET)
PRE_MARKET_START = time(8, 0)
REGULAR_OPEN = time(9, 30)
BASE_WINDOW_START = time(14, 0)
BASE_WINDOW_END = time(15, 45)
REGULAR_CLOSE = time(16, 0)


def now_et() -> datetime:
    """返回当前 ET 时间."""
    return datetime.now(ET)


def _is_nyse_holiday(d: date) -> bool:
    """检查是否为 NYSE 假日."""
    try:
        import pandas as pd
        import pandas_market_calendars as mcal

        cal = mcal.get_calendar("XNYS")
        ts = pd.Timestamp(d)
        sched = cal.schedule(start_date=ts, end_date=ts)
        return sched.empty
    except Exception:
        LOG.warning("NYSE 假日检查失败，假定为交易日: %s", d)
        return False


def is_nyse_trading_day(d: date | None = None) -> bool:
    """检查是否为 NYSE 交易日（非周末、非假日）."""
    d = d or now_et().date()
    if d.weekday() >= 5:
        return False
    return not _is_nyse_holiday(d)


def market_close_time(d: date | None = None) -> time:
    """返回当日收盘时间。早收日返回 13:00，默认 16:00（P2-19）."""
    d = d or now_et().date()
    try:
        import pandas as pd
        import pandas_market_calendars as mcal

        cal = mcal.get_calendar("XNYS")
        ts = pd.Timestamp(d)
        sched = cal.schedule(start_date=ts, end_date=ts)
        if sched.empty:
            return REGULAR_CLOSE
        close_et = sched.iloc[0]["market_close"].to_pydatetime()
        return close_et.time()
    except Exception:
        pass  # 日历数据不可用（如未来日期），退 16:00
    return REGULAR_CLOSE


def is_regular_session_open_at(dt: datetime | None = None) -> bool:
    """判断是否在常规交易时段内."""
    dt = dt or now_et()
    if not is_nyse_trading_day(dt.date()):
        return False
    t = dt.timetz()
    close_time = market_close_time(dt.date())
    return REGULAR_OPEN <= t < close_time


def market_phase(dt: datetime | None = None) -> MarketPhase:
    """返回当前市场阶段.

    | 阶段 | 时间(ET) | 说明 |
    |------|---------|------|
    | PRE_MARKET | 08:00–09:30 | 盘前准备 |
    | ACTIVE | 09:30–14:00 | 活跃交易 |
    | BASE_WINDOW | 14:00–15:45 | 午后建仓窗口 |
    | POST_MARKET | 收盘后 | 盘后 |
    | CLOSED | 其他时间/非交易日 | 休市 |
    """
    dt = dt or now_et()
    if not is_nyse_trading_day(dt.date()):
        return "CLOSED"
    t = dt.timetz()
    if t < PRE_MARKET_START:
        return "CLOSED"
    if t < REGULAR_OPEN:
        return "PRE_MARKET"
    # FIX-01: 先查收盘时间，早收日提前返回 POST_MARKET
    close_time = market_close_time(dt.date())
    if t >= close_time:
        return "POST_MARKET"
    if t < BASE_WINDOW_START:
        return "ACTIVE"
    if t < BASE_WINDOW_END:
        return "BASE_WINDOW"
    return "ACTIVE"


def get_last_n_trading_days(n: int) -> list[date]:
    """返回最近 n 个交易日（不含当日）."""
    import pandas as pd
    import pandas_market_calendars as mcal

    cal = mcal.get_calendar("XNYS")
    today = pd.Timestamp.now(tz=ET).normalize()
    # 回溯足够的日历天数以确保覆盖 n 个交易日
    lookback = today - pd.Timedelta(days=n * 2 + 10)
    sched = cal.schedule(start_date=lookback, end_date=today)
    trading_days = sched.index.tolist()
    # 排除当日，取最近 n 个
    trading_days = [d.date() for d in trading_days if d < today]
    return trading_days[-n:]

"""交易日历 + 财报日历工具."""

from __future__ import annotations

import logging
from datetime import date, datetime, time
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")

LOG = logging.getLogger(__name__)

# 交易时段 (ET)
REGULAR_OPEN = time(9, 30)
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


def is_regular_session_open_at(dt: datetime | None = None) -> bool:
    """判断是否在常规交易时段内 (09:30–16:00 ET)."""
    dt = dt or now_et()
    if not is_nyse_trading_day(dt.date()):
        return False
    t = dt.timetz()
    return REGULAR_OPEN <= t < REGULAR_CLOSE


def get_last_n_trading_days(n: int) -> list[date]:
    """返回最近 n 个交易日（不含当日）."""
    import pandas as pd
    import pandas_market_calendars as mcal

    cal = mcal.get_calendar("XNYS")
    today = pd.Timestamp.now(tz=ET).normalize()
    lookback = today - pd.Timedelta(days=n * 2 + 10)
    sched = cal.schedule(start_date=lookback, end_date=today)
    trading_days = [d.date() for d in sched.index if d < today]
    return trading_days[-n:]


# ── 财报日历 (Phase 5 完善) ──────────────────────────────────────────────


async def get_next_earnings_dates(symbols: list[str]) -> dict[str, date]:
    """获取股票的下一财报日期.

    使用 yfinance 批量拉取，Phase 5 会增强此功能.
    """
    import asyncio

    result: dict[str, date] = {}

    async def _fetch_one(sym: str) -> None:
        try:
            import yfinance as yf
            ticker = yf.Ticker(sym)
            # yfinance 的 calendar 返回 dict，可能包含 'Earnings Date'
            loop = asyncio.get_running_loop()
            info = await loop.run_in_executor(None, lambda: ticker.calendar)
            if info is not None and "Earnings Date" in info:
                earnings_dates = info["Earnings Date"]
                if isinstance(earnings_dates, list) and len(earnings_dates) > 0:
                    ed = earnings_dates[0]
                    if isinstance(ed, str):
                        from datetime import datetime as dt
                        ed = dt.strptime(ed[:10], "%Y-%m-%d").date()
                    result[sym] = ed
        except Exception:
            pass

    # 限制并发
    sem = asyncio.Semaphore(20)

    async def _bounded(sym: str) -> None:
        async with sem:
            await _fetch_one(sym)

    await asyncio.gather(*[_bounded(s) for s in symbols])
    return result


async def get_todays_earnings(
    symbols: list[str], reference: date | None = None
) -> list[str]:
    """返回今日或昨日发财报的标的（供事件驱动 T+1/T+2 窗口用）.

    事件驱动窗口覆盖财报后第 1、2 个交易日，因此把财报日 == 今日
    或 == 上一交易日的标的都纳入。

    Args:
        symbols: 待检查的标的（通常是候选池 + 已持仓）
        reference: 参考日期，默认今日 (ET)

    Returns:
        命中财报窗口的标的列表
    """
    ref = reference or now_et().date()
    try:
        prev_days = get_last_n_trading_days(1)
        prev_day = prev_days[-1] if prev_days else None
    except Exception:
        prev_day = None

    earnings_dates = await get_next_earnings_dates(symbols)
    hits: list[str] = []
    for sym, ed in earnings_dates.items():
        if ed == ref or (prev_day is not None and ed == prev_day):
            hits.append(sym)

    LOG.info("今日财报窗口命中: %d 只 (参考日 %s)", len(hits), ref)
    return hits

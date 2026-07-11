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


# ── 财报日历 ──────────────────────────────────────────────────────────


def _to_date(val) -> date | None:
    """把 yfinance 返回的各种日期类型统一转为 date（兼容 Timestamp/datetime/str）."""
    if val is None:
        return None
    # pandas.Timestamp / datetime 都有 .date()
    if hasattr(val, "date") and not isinstance(val, str):
        try:
            return val.date()
        except Exception:
            pass
    if isinstance(val, date) and not hasattr(val, "hour"):
        return val
    s = str(val).strip()
    if not s:
        return None
    try:
        from datetime import datetime as _dt
        return _dt.strptime(s[:10], "%Y-%m-%d").date()
    except Exception:
        return None


async def get_earnings_calendar(
    symbols: list[str], reference: date | None = None
) -> dict[str, date]:
    """获取各标的**最近一次已过（≤参考日）的财报日**.

    用 yfinance get_earnings_dates() 拉历史+未来财报日，取 ≤ 参考日中最接近的一个。
    这样才能在财报后 T+0/T+1/T+2 窗口命中（旧实现只取"下一财报日"，财报后立即
    翻到下一季度，导致 ED 几乎不触发）。失败/无数据的标的跳过。
    """
    import asyncio

    ref = reference or now_et().date()
    result: dict[str, date] = {}
    fail_count = [0]

    async def _fetch_one(sym: str) -> None:
        try:
            import yfinance as yf

            loop = asyncio.get_running_loop()
            ticker = yf.Ticker(sym)
            df = await loop.run_in_executor(None, lambda: ticker.get_earnings_dates(limit=8))
            if df is None or len(df) == 0:
                return
            past: list[date] = []
            for idx in df.index:
                d = _to_date(idx)
                if d is not None and d <= ref:
                    past.append(d)
            if past:
                result[sym] = max(past)  # 最近一次已过财报日
        except Exception as e:
            fail_count[0] += 1
            LOG.debug("财报日拉取失败 %s: %s", sym, e)

    sem = asyncio.Semaphore(20)

    async def _bounded(sym: str) -> None:
        async with sem:
            await _fetch_one(sym)

    await asyncio.gather(*[_bounded(s) for s in symbols])
    # 汇总日志：ED 长期零触发时可据此归因（R3-P1-8）
    if symbols:
        LOG.info("财报日历: 查询 %d 只，命中 %d，失败 %d", len(symbols), len(result), fail_count[0])
    return result


async def get_next_earnings_dates(symbols: list[str]) -> dict[str, date]:
    """获取股票的下一财报日期（保留，供其他用途）.

    使用 yfinance calendar 拉取。
    """
    import asyncio

    result: dict[str, date] = {}

    async def _fetch_one(sym: str) -> None:
        try:
            import yfinance as yf
            ticker = yf.Ticker(sym)
            loop = asyncio.get_running_loop()
            info = await loop.run_in_executor(None, lambda: ticker.calendar)
            if info is not None and "Earnings Date" in info:
                earnings_dates = info["Earnings Date"]
                if isinstance(earnings_dates, list) and len(earnings_dates) > 0:
                    d = _to_date(earnings_dates[0])
                    if d is not None:
                        result[sym] = d
        except Exception:
            pass

    sem = asyncio.Semaphore(20)

    async def _bounded(sym: str) -> None:
        async with sem:
            await _fetch_one(sym)

    await asyncio.gather(*[_bounded(s) for s in symbols])
    return result


async def get_todays_earnings(
    symbols: list[str], reference: date | None = None
) -> tuple[list[str], dict[str, date]]:
    """返回财报窗口内（T+0/T+1，第 1、2 个交易日）的标的 + 各标的真实财报日.

    对齐设计 §4.3「财报后第 1、第 2 个交易日」：窗口 = {今日 T+0, 前 1 个交易日 T+1}。
    （R3-P1-3：去掉多出的 T+2；R3-P1-4：交易日相对 reference 而非固定"现在"）

    Returns:
        (命中标的列表, {symbol: 真实财报日})
    """
    ref = reference or now_et().date()
    recent = set(_prev_trading_days(ref, 1))  # 前 1 个交易日（相对 reference）
    recent.add(ref)  # T+0

    calendar = await get_earnings_calendar(symbols, reference=ref)
    hits: list[str] = []
    for sym, ed in calendar.items():
        if ed in recent:
            hits.append(sym)

    LOG.info("财报窗口(T+0/T+1)命中: %d 只 (参考日 %s)", len(hits), ref)
    return hits, calendar


def _prev_trading_days(ref: date, n: int) -> list[date]:
    """返回 ref 之前的 n 个交易日（相对 ref，非相对当前）."""
    try:
        import pandas as pd
        import pandas_market_calendars as mcal

        cal = mcal.get_calendar("XNYS")
        start = pd.Timestamp(ref) - pd.Timedelta(days=n * 2 + 10)
        sched = cal.schedule(start_date=start, end_date=pd.Timestamp(ref))
        days = [d.date() for d in sched.index if d.date() < ref]
        return days[-n:]
    except Exception as e:
        LOG.debug("_prev_trading_days 失败: %s", e)
        return []

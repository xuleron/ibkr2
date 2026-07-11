"""yfinance 兜底数据源 — 当 IBKR 不可用时的备选方案."""

from __future__ import annotations

import asyncio
import logging

import pandas as pd

from src.common.errors import DataFetchError

LOG = logging.getLogger(__name__)


def _df_to_bar_dicts(df: pd.DataFrame) -> list[dict]:
    """将 yfinance DataFrame 转为标准 OHLCV 字典列表."""
    records = []
    for idx, row in df.iterrows():
        date_str = str(idx.date()) if hasattr(idx, "date") else str(idx)[:10]
        records.append({
            "date": date_str,
            "open": float(row["Open"]),
            "high": float(row["High"]),
            "low": float(row["Low"]),
            "close": float(row["Close"]),
            "volume": int(row["Volume"]),
        })
    return records


async def fetch_daily_bars_single(
    symbol: str, lookback_days: int = 365
) -> pd.DataFrame | None:
    """使用 yfinance 拉取单只股票日线.

    在 asyncio.to_thread 中执行以避免阻塞事件循环.
    """
    import yfinance as yf

    period = f"{lookback_days}d"

    try:
        loop = asyncio.get_running_loop()
        data = await loop.run_in_executor(
            None,
            lambda: yf.download(
                symbol,
                period=period,
                interval="1d",
                progress=False,
                auto_adjust=True,  # 与 IBKR 复权对齐（P2-18），防拆股后数据源切换价格跳变
            ),
        )
        if data is None or data.empty:
            LOG.debug("yfinance: %s 无数据返回", symbol)
            return None
        return data
    except Exception as e:
        LOG.debug("yfinance: %s 拉取失败: %s", symbol, e)
        return None


async def fetch_daily_bars_batch(
    symbols: list[str], lookback_days: int = 365
) -> dict[str, list[dict]]:
    """使用 yfinance 批量拉取日线数据.

    yfinance 支持多标的单次请求，效率远高于逐只拉取.
    按 100 只一批分组，避免单次请求过于庞大.
    """
    import yfinance as yf

    results: dict[str, list[dict]] = {}
    batch_size = 100

    for i in range(0, len(symbols), batch_size):
        batch = symbols[i : i + batch_size]
        period = f"{lookback_days}d"
        LOG.info(
            "yfinance 批量拉取: %d/%d (%d 只)",
            min(i + batch_size, len(symbols)),
            len(symbols),
            len(batch),
        )

        try:
            loop = asyncio.get_running_loop()
            data: pd.DataFrame = await loop.run_in_executor(
                None,
                lambda: yf.download(
                    " ".join(batch),
                    period=period,
                    interval="1d",
                    progress=False,
                    auto_adjust=True,  # 与 IBKR 复权对齐（P2-18），防拆股后数据源切换价格跳变
                ),
            )

            if data is None or data.empty:
                LOG.warning("yfinance: 批量拉取返回空数据 batch=%d", i)
                continue

            # 处理多层列索引和单列索引的情况
            for symbol in batch:
                try:
                    if "Close" in data.columns:
                        # 单个标的时没有多层索引
                        sym_data = data
                    elif symbol in data["Close"].columns:
                        sym_data = data.xs(symbol, axis=1, level=1)
                    else:
                        continue

                    if not sym_data.empty:
                        bars = _df_to_bar_dicts(sym_data)
                        results[symbol] = bars
                except Exception:
                    continue

        except Exception as e:
            LOG.warning("yfinance 批量拉取失败 batch=%d: %s", i, e)
            # 对失败的 batch 逐只重试
            for symbol in batch:
                df = await fetch_daily_bars_single(symbol, lookback_days)
                if df is not None and not df.empty:
                    results[symbol] = _df_to_bar_dicts(df)

    LOG.info("yfinance 拉取完成: %d 只股票", len(results))
    return results

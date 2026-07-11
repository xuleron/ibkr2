"""SQLite 日线缓存层 — 基于 asyncio.to_thread 的异步封装."""

from __future__ import annotations

import asyncio
import logging
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd

from src.common.errors import CacheError
from src.config.settings import DataConfig

LOG = logging.getLogger(__name__)

# 建表 SQL
CREATE_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS daily_bars (
    symbol TEXT NOT NULL,
    date TEXT NOT NULL,
    open REAL NOT NULL,
    high REAL NOT NULL,
    low REAL NOT NULL,
    close REAL NOT NULL,
    volume REAL NOT NULL,
    source TEXT NOT NULL DEFAULT 'ibkr',
    cached_at TEXT NOT NULL,
    PRIMARY KEY (symbol, date)
);
"""

CREATE_INDEX_SQL = """
CREATE INDEX IF NOT EXISTS idx_daily_bars_symbol ON daily_bars(symbol);
CREATE INDEX IF NOT EXISTS idx_daily_bars_date ON daily_bars(date);
"""

CREATE_META_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS cache_metadata (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


class DailyBarCache:
    """日线数据缓存，基于 SQLite.

    所有数据库操作通过 asyncio.to_thread 执行，不阻塞事件循环.
    """

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)

    # ── 内部同步方法 (在 to_thread 中执行) ──────────────────────────────

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path))
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        return conn

    def _init_schema(self) -> None:
        conn = self._connect()
        try:
            conn.execute(CREATE_TABLE_SQL)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_daily_bars_symbol ON daily_bars(symbol)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_daily_bars_date ON daily_bars(date)")
            conn.execute(CREATE_META_TABLE_SQL)
            conn.commit()
        finally:
            conn.close()

    def _store_bars(self, symbol: str, records: list[dict], source: str) -> int:
        """存储单只股票的日线数据，返回写入行数."""
        if not records:
            return 0
        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        conn = self._connect()
        try:
            count = 0
            for rec in records:
                try:
                    conn.execute(
                        "INSERT OR REPLACE INTO daily_bars (symbol, date, open, high, low, close, volume, source, cached_at) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            symbol.upper(),
                            rec["date"],
                            float(rec["open"]),
                            float(rec["high"]),
                            float(rec["low"]),
                            float(rec["close"]),
                            int(rec["volume"]),
                            source,
                            now_iso,
                        ),
                    )
                    count += 1
                except Exception:
                    LOG.warning("缓存写入失败: symbol=%s row=%s", symbol, rec.get("date", "?"))
            conn.commit()
            return count
        finally:
            conn.close()

    def _store_bars_batch(self, bars_map: dict[str, list[dict]], source: str) -> int:
        """批量存储，返回总写入行数."""
        total = 0
        for symbol, bars in bars_map.items():
            total += self._store_bars(symbol, bars, source)
        return total

    def _get_bars(self, symbol: str, lookback_days: int = 365) -> pd.DataFrame | None:
        """从缓存读取日线数据."""
        conn = self._connect()
        try:
            df = pd.read_sql_query(
                "SELECT date, open, high, low, close, volume, source "
                "FROM daily_bars WHERE symbol = ? "
                "ORDER BY date DESC LIMIT ?",
                conn,
                params=(symbol.upper(), lookback_days),
            )
            if df.empty:
                return None
            df["date"] = pd.to_datetime(df["date"])
            df = df.set_index("date").sort_index()
            return df
        finally:
            conn.close()

    def _get_latest_date(self, symbol: str) -> str | None:
        """获取某股票最新缓存日期."""
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT MAX(date) FROM daily_bars WHERE symbol = ?",
                (symbol.upper(),),
            ).fetchone()
            return row[0] if row and row[0] else None
        finally:
            conn.close()

    def _is_fresh(self, symbol: str, target_date: str) -> bool:
        """检查某股票在指定日期是否有缓存."""
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT 1 FROM daily_bars WHERE symbol = ? AND date = ?",
                (symbol.upper(), target_date),
            ).fetchone()
            return row is not None
        finally:
            conn.close()

    def _get_all_symbols(self) -> list[str]:
        """获取缓存中所有股票代码."""
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT DISTINCT symbol FROM daily_bars ORDER BY symbol"
            ).fetchall()
            return [r[0] for r in rows]
        finally:
            conn.close()

    def _get_cache_stats(self) -> dict:
        """获取缓存统计信息."""
        conn = self._connect()
        try:
            total_symbols = conn.execute(
                "SELECT COUNT(DISTINCT symbol) FROM daily_bars"
            ).fetchone()[0]
            total_bars = conn.execute(
                "SELECT COUNT(*) FROM daily_bars"
            ).fetchone()[0]
            date_range = conn.execute(
                "SELECT MIN(date), MAX(date) FROM daily_bars"
            ).fetchone()
            sources = conn.execute(
                "SELECT source, COUNT(*) FROM daily_bars GROUP BY source"
            ).fetchall()
            return {
                "total_symbols": total_symbols,
                "total_bars": total_bars,
                "date_min": date_range[0] if date_range else None,
                "date_max": date_range[1] if date_range else None,
                "sources": {r[0]: r[1] for r in sources},
            }
        finally:
            conn.close()

    def _set_metadata(self, key: str, value: str) -> None:
        conn = self._connect()
        try:
            conn.execute(
                "INSERT OR REPLACE INTO cache_metadata (key, value) VALUES (?, ?)",
                (key, value),
            )
            conn.commit()
        finally:
            conn.close()

    def _get_metadata(self, key: str) -> str | None:
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT value FROM cache_metadata WHERE key = ?", (key,)
            ).fetchone()
            return row[0] if row else None
        finally:
            conn.close()

    # ── 异步接口 ──────────────────────────────────────────────────────

    async def init(self) -> None:
        """初始化数据库表和索引."""
        await asyncio.to_thread(self._init_schema)
        LOG.info("缓存数据库初始化完成: %s", self.db_path)

    async def store_bars(self, symbol: str, records: list[dict], source: str = "ibkr") -> int:
        """存储单只股票的日线数据."""
        return await asyncio.to_thread(self._store_bars, symbol, records, source)

    async def store_bars_batch(self, bars_map: dict[str, list[dict]], source: str = "ibkr") -> int:
        """批量存储日线数据."""
        return await asyncio.to_thread(self._store_bars_batch, bars_map, source)

    async def get_bars(self, symbol: str, lookback_days: int = 365) -> pd.DataFrame | None:
        """读取缓存的日线数据."""
        return await asyncio.to_thread(self._get_bars, symbol, lookback_days)

    async def get_latest_date(self, symbol: str) -> str | None:
        """获取最新缓存日期."""
        return await asyncio.to_thread(self._get_latest_date, symbol)

    async def is_fresh(self, symbol: str, target_date: str) -> bool:
        """检查指定日期是否有缓存."""
        return await asyncio.to_thread(self._is_fresh, symbol, target_date)

    async def get_all_symbols(self) -> list[str]:
        """获取所有已缓存的股票代码."""
        return await asyncio.to_thread(self._get_all_symbols)

    async def get_cache_stats(self) -> dict:
        """获取缓存统计."""
        return await asyncio.to_thread(self._get_cache_stats)

    async def set_metadata(self, key: str, value: str) -> None:
        """写入元数据."""
        await asyncio.to_thread(self._set_metadata, key, value)

    async def get_metadata(self, key: str) -> str | None:
        """读取元数据."""
        return await asyncio.to_thread(self._get_metadata, key)

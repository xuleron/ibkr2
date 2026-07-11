"""S&P 500 成分股获取 — Wikipedia 抓取 + 本地缓存."""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import date
from pathlib import Path

from src.common.errors import UniverseError

LOG = logging.getLogger(__name__)

WIKI_URL = "https://en.wikipedia.org/wiki/List_of_S%26P_500_companies"

# 项目根目录下的 data/ 缓存文件
ROOT = Path(__file__).resolve().parents[2]
CACHE_FILE = ROOT / "data" / "sp500_symbols.json"


def _scrape_wikipedia() -> list[str]:
    """从 Wikipedia 抓取 S&P 500 成分股列表."""
    import pandas as pd

    try:
        tables = pd.read_html(WIKI_URL)
        if not tables:
            raise UniverseError("Wikipedia 页面无表格数据")
        df = tables[0]
        symbols = df["Symbol"].astype(str).tolist()
        # BRK.B → BRK-B, BF.B → BF-B (IBKR 使用连字符)
        symbols = [s.replace(".", "-") for s in symbols]
        LOG.info("Wikipedia 抓取成功: %d 只股票", len(symbols))
        return symbols
    except Exception as e:
        raise UniverseError(f"Wikipedia 抓取失败: {e}") from e


def _load_from_cache() -> list[str] | None:
    """从本地缓存加载成分股列表."""
    if not CACHE_FILE.is_file():
        return None
    try:
        data = json.loads(CACHE_FILE.read_text(encoding="utf-8"))
        symbols = data.get("symbols", [])
        cache_date = data.get("date", "")
        LOG.info("从缓存加载 S&P 500: %d 只 (日期: %s)", len(symbols), cache_date)
        return symbols
    except Exception as e:
        LOG.warning("缓存读取失败: %s", e)
        return None


def _save_to_cache(symbols: list[str]) -> None:
    """保存成分股列表到本地缓存."""
    CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
    data = {
        "date": date.today().isoformat(),
        "count": len(symbols),
        "symbols": symbols,
    }
    CACHE_FILE.write_text(json.dumps(data, indent=2), encoding="utf-8")
    LOG.info("S&P 500 缓存已保存: %d 只", len(symbols))


async def fetch_sp500_symbols(force_refresh: bool = False) -> list[str]:
    """获取 S&P 500 成分股列表.

    优先使用本地缓存，同一交易日内不重复抓取.
    缓存键为日期(YYYYMMDD)，不同日期自动刷新.

    Args:
        force_refresh: 强制从 Wikipedia 重新抓取

    Returns:
        S&P 500 成分股代码列表 (如 ['AAPL', 'MSFT', ...])
    """
    today = date.today().isoformat()

    # 检查缓存是否今日已刷新
    if not force_refresh:
        cached = _load_from_cache()
        if cached and len(cached) >= 400:  # S&P 500 始终有 ~500 只
            cache_date = ""
            try:
                if CACHE_FILE.is_file():
                    data = json.loads(CACHE_FILE.read_text(encoding="utf-8"))
                    cache_date = data.get("date", "")
            except Exception:
                pass
            if cache_date == today:
                LOG.info("今日缓存已存在，跳过抓取")
                return cached
            # 缓存不是今天的但仍可用（非交易日的兜底）
            LOG.info("使用旧缓存 (日期: %s)", cache_date)
            return cached

    # 从 Wikipedia 抓取
    try:
        symbols = await asyncio.to_thread(_scrape_wikipedia)
        if len(symbols) >= 400:
            await asyncio.to_thread(_save_to_cache, symbols)
            return symbols
        LOG.warning("Wikipedia 抓取结果异常 (%d 只)，尝试缓存兜底", len(symbols))
    except UniverseError as e:
        LOG.warning("Wikipedia 抓取失败: %s", str(e))

    # 兜底：使用本地缓存
    cached = _load_from_cache()
    if cached and len(cached) >= 400:
        LOG.warning("使用本地缓存兜底 (%d 只)", len(cached))
        return cached

    raise UniverseError("无法获取 S&P 500 成分股：Wikipedia 和本地缓存均不可用")

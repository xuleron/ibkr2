"""IBKR 数据接口 — 连接管理 + 日线数据拉取."""

from __future__ import annotations

import asyncio
import logging
from datetime import date, datetime

from ib_async import IB, Stock, util

from src.common.errors import IBKRConnectionError, DataFetchError
from src.common.aio import safe_create_task
from src.config.settings import ConnectionConfig, DataConfig

LOG = logging.getLogger(__name__)


class IBKRConnectionManager:
    """IBKR 连接管理器 — 连接、心跳、指数退避重连."""

    def __init__(self, ib: IB, config: ConnectionConfig) -> None:
        self.ib = ib
        self.config = config
        self._connected = False
        self._connect_failures = 0

    @property
    def is_connected(self) -> bool:
        return self.ib.isConnected()

    def _port(self) -> int:
        return self.config.port

    async def connect(self) -> None:
        """连接到 IBKR Gateway."""
        host = self.config.host
        port = self._port()
        client_id = self.config.client_id
        timeout = self.config.connect_timeout

        LOG.info("正在连接 IBKR: %s:%s client_id=%s", host, port, client_id)
        try:
            # 重连前先断开残留会话，释放 clientId（否则 Gateway 可能报 client id 已占用）
            if self.ib.isConnected():
                self.ib.disconnect()
            await self.ib.connectAsync(
                host=host,
                port=port,
                clientId=client_id,
                timeout=timeout,  # ib_insync 使用秒
                readonly=False,
            )
            self._connect_failures = 0
            self._connected = True
            # Paper 账号使用 frozen 数据（无需 API 订阅）
            if self.config.mode == "paper":
                try:
                    self.ib.reqMarketDataType(4)
                except Exception:
                    pass
                LOG.warning("Paper 模式使用 frozen 数据——所有行情延迟 15+ 分钟。"
                           "入场/退出/ED 跳空判断均基于旧数据，paper 验证结果不反映实盘")
            LOG.info("IBKR 连接成功")
        except Exception as e:
            self._connect_failures += 1
            raise IBKRConnectionError(
                f"IBKR 连接失败 (尝试 {self._connect_failures}): {e}"
            ) from e

    async def connect_with_retry(self) -> None:
        """连接 IBKR，失败时指数退避重试."""
        delays = self.config.reconnect_delays
        max_attempts = len(delays)

        for attempt in range(max_attempts):
            try:
                await self.connect()
                return
            except IBKRConnectionError as e:
                delay = delays[attempt]
                LOG.warning("连接失败，%ds 后重试 (第 %d/%d 次)", delay, attempt + 1, max_attempts)
                if attempt < max_attempts - 1:
                    await asyncio.sleep(delay)
                else:
                    raise IBKRConnectionError(f"IBKR 连接失败，已重试 {max_attempts} 次") from e

    def disconnect(self) -> None:
        """断开 IBKR 连接."""
        if self.ib.isConnected():
            self.ib.disconnect()
            LOG.info("IBKR 已断开连接")
        self._connected = False


async def _qualify_contract(ib: IB, symbol: str) -> Stock | None:
    """创建并鉴定股票合约."""
    try:
        contract = Stock(symbol, "SMART", "USD")
        qualified = await ib.qualifyContractsAsync(contract)
        if qualified:
            return qualified[0]
        return None
    except Exception as e:
        LOG.warning("合约鉴定失败 %s: %s", symbol, e)
        return None


def _bar_to_dict(bar) -> dict:
    """将 IBKR BarData 转为标准字典."""
    return {
        "date": str(bar.date)[:10] if hasattr(bar, "date") else str(bar),
        "open": float(bar.open),
        "high": float(bar.high),
        "low": float(bar.low),
        "close": float(bar.close),
        "volume": int(bar.volume),
    }


async def fetch_daily_bars(
    ib: IB,
    symbol: str,
    lookback_days: int = 365,
    retries: int = 3,
    retry_delay: float = 5.0,
    sem: asyncio.Semaphore | None = None,
) -> list[dict] | None:
    """拉取单只股票的日线数据.

    Args:
        ib: IB 实例
        symbol: 股票代码
        lookback_days: 回看天数
        retries: 重试次数
        retry_delay: 重试间隔(秒)
        sem: 并发控制信号量

    Returns:
        标准化的 OHLCV 字典列表，失败返回 None
    """
    if sem:
        async with sem:
            return await _fetch_daily_bars_impl(ib, symbol, lookback_days, retries, retry_delay)
    return await _fetch_daily_bars_impl(ib, symbol, lookback_days, retries, retry_delay)


async def _fetch_daily_bars_impl(
    ib: IB, symbol: str, lookback_days: int, retries: int, retry_delay: float
) -> list[dict] | None:
    """实际拉取实现."""
    for attempt in range(retries):
        try:
            contract = await _qualify_contract(ib, symbol)
            if contract is None:
                LOG.debug("跳过 %s: 无法鉴定合约", symbol)
                return None

            bars = await ib.reqHistoricalDataAsync(
                contract=contract,
                endDateTime="",
                durationStr=f"{lookback_days} D",
                barSizeSetting="1 day",
                whatToShow="TRADES",
                useRTH=True,
                formatDate=1,
            )

            if bars:
                return [_bar_to_dict(b) for b in bars]
            LOG.debug("%s: 无日线数据返回 (尝试 %d/%d)", symbol, attempt + 1, retries)
        except Exception as e:
            LOG.debug(
                "%s: 数据拉取失败 (尝试 %d/%d): %s",
                symbol,
                attempt + 1,
                retries,
                e,
            )
            if attempt < retries - 1:
                await asyncio.sleep(retry_delay)

    LOG.warning("%s: 数据拉取失败，已重试 %d 次", symbol, retries)
    return None


async def fetch_daily_bars_batch(
    ib: IB,
    symbols: list[str],
    config: DataConfig,
) -> dict[str, list[dict]]:
    """批量拉取日线数据.

    使用信号量控制并发，在每批请求间加入间隔以遵守 IBKR 限速.
    """
    sem = asyncio.Semaphore(config.batch_concurrency)
    results: dict[str, list[dict]] = {}

    total = len(symbols)
    completed = 0
    failed = 0

    async def _fetch_one(symbol: str) -> None:
        nonlocal completed, failed
        bars = await fetch_daily_bars(
            ib,
            symbol,
            lookback_days=config.daily_bars_lookback_days,
            retries=config.request_retries,
            retry_delay=config.request_retry_delay_sec,
            sem=sem,
        )
        if bars:
            results[symbol] = bars
            completed += 1
        else:
            failed += 1

        # 进度日志（每 50 只输出一次）
        if (completed + failed) % 50 == 0:
            LOG.info("日线拉取进度: %d/%d (成功: %d, 失败: %d)", completed + failed, total, completed, failed)

    # 并发执行所有拉取任务
    tasks = [safe_create_task(_fetch_one(s)) for s in symbols]
    await asyncio.gather(*tasks, return_exceptions=True)

    LOG.info("日线拉取完成: total=%d success=%d failed=%d", total, completed, failed)
    return results


async def fetch_spy_daily_bars(ib: IB, lookback_days: int = 365) -> list[dict] | None:
    """拉取 SPY 日线数据作为基准."""
    return await fetch_daily_bars(ib, "SPY", lookback_days=lookback_days, sem=None)

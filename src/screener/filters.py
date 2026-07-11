"""趋势追踪筛选器 — 3 条件评估 + RS 加权评分."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone

import pandas as pd

from src.data.cache import DailyBarCache
from src.screener.indicators import compute_all_indicators

LOG = logging.getLogger(__name__)


# ── 数据模型 ──────────────────────────────────────────────────────────


@dataclass
class ConditionResult:
    """单条件评估结果."""

    name: str  # "A" | "B" | "C"
    score: float  # 60 | 40 | 50
    passed: bool


@dataclass
class ScoredCandidate:
    """通过筛选的候选标的."""

    symbol: str
    composite_score: float  # max(条件分) × (RS/100)
    condition: str  # 触发的条件 "A" | "B" | "C"
    base_score: float  # 60 | 40 | 50
    rs_score: float  # 0-100
    sma50_slope: float
    rvol: float
    last_price: float
    triggered_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

    def to_dict(self) -> dict:
        return {
            "symbol": self.symbol,
            "composite_score": self.composite_score,
            "condition": self.condition,
            "base_score": self.base_score,
            "rs_score": self.rs_score,
            "sma50_slope": self.sma50_slope,
            "rvol": self.rvol,
            "last_price": self.last_price,
            "triggered_at": self.triggered_at,
        }

    @classmethod
    def from_dict(cls, d: dict) -> "ScoredCandidate":
        return cls(
            symbol=d["symbol"],
            composite_score=d["composite_score"],
            condition=d["condition"],
            base_score=d["base_score"],
            rs_score=d["rs_score"],
            sma50_slope=d["sma50_slope"],
            rvol=d["rvol"],
            last_price=d["last_price"],
            triggered_at=d["triggered_at"],
        )


# ── 筛选器配置 ────────────────────────────────────────────────────────


@dataclass
class ScreenerParams:
    """从 config/screener.yaml 加载的筛选参数."""

    # 条件 A
    cond_a_rvol_min: float = 1.2
    cond_a_lookback_days: int = 20
    cond_a_score: float = 60.0

    # 条件 B
    cond_b_slope_days: int = 3
    cond_b_score: float = 40.0

    # 条件 C
    cond_c_touch_buffer_pct: float = 0.5
    cond_c_score: float = 50.0

    # 通用
    min_rs_score: float = 80.0

    # 交易排除名单（大写 symbol 集合）——不参与任何交易
    excluded_symbols: frozenset[str] = frozenset()

    @classmethod
    def from_yaml(cls, raw: dict) -> "ScreenerParams":
        trend = raw.get("trend", {})
        ca = trend.get("condition_a", {})
        cb = trend.get("condition_b", {})
        cc = trend.get("condition_c", {})

        excluded = frozenset(
            str(s).strip().upper() for s in (raw.get("excluded_symbols") or []) if str(s).strip()
        )

        return cls(
            cond_a_rvol_min=float(ca.get("rvol_min", 1.2)),
            cond_a_lookback_days=int(ca.get("lookback_days", 20)),
            cond_a_score=float(ca.get("min_score", 60)),
            cond_b_slope_days=int(cb.get("sma50_slope_days", 3)),
            cond_b_score=float(cb.get("min_score", 40)),
            cond_c_touch_buffer_pct=float(cc.get("sma20_touch_buffer_pct", 0.5)),
            cond_c_score=float(cc.get("min_score", 50)),
            min_rs_score=float(trend.get("min_rs_score", 80)),
            excluded_symbols=excluded,
        )


# ── 筛选器 ────────────────────────────────────────────────────────────


class TrendFollowingScreener:
    """趋势追踪全市场扫描器.

    对 S&P 500 成分股逐只评估 3 个入场条件：
    - 条件 A: 突破 20 日高点 + 量能确认 (60 分)
    - 条件 B: SMA50 趋势向上 + 价格在 SMA50 之上 (40 分)
    - 条件 C: 回测 SMA20 支撑反弹 (50 分)

    硬门槛: RS ≥ min_rs_score (默认 80)
    composite = max(通过条件分) × (RS/100)
    """

    def __init__(
        self,
        params: ScreenerParams,
        cache: DailyBarCache,
        spy_df: pd.DataFrame,
    ) -> None:
        self.params = params
        self.cache = cache
        self.spy_df = spy_df

    # ── 公开接口 ────────────────────────────────────────────────────

    async def evaluate_single(self, symbol: str) -> ScoredCandidate | None:
        """评估单只股票.

        Returns:
            ScoredCandidate 如果通过筛选，否则 None
        """
        # 交易排除名单：定投 ETF 等不参与选股
        if symbol.upper() in self.params.excluded_symbols:
            return None

        # 从缓存读取日线
        df = await self.cache.get_bars(symbol, lookback_days=365)
        if df is None or df.empty or len(df) < 50:
            LOG.debug("%s: 数据不足，跳过", symbol)
            return None

        # 计算指标
        indicators = compute_all_indicators(df, self.spy_df, self.params.cond_b_slope_days)
        if not indicators or indicators.get("rs_score", 0) == 0:
            return None

        rs = indicators.get("rs_score", 50.0)

        # RS 硬门槛
        if rs < self.params.min_rs_score:
            return None

        # 逐条件检查
        conditions = [
            self._check_condition_a(df, indicators),
            self._check_condition_b(df, indicators),
            self._check_condition_c(df, indicators),
        ]

        passed = [c for c in conditions if c.passed]
        if not passed:
            return None

        # 取最高分
        best = max(passed, key=lambda c: c.score)
        composite = round(best.score * (rs / 100.0), 2)

        last_price = float(df["close"].iloc[-1])

        return ScoredCandidate(
            symbol=symbol,
            composite_score=composite,
            condition=best.name,
            base_score=best.score,
            rs_score=round(rs, 1),
            sma50_slope=round(indicators.get("sma50_slope", 0.0), 4),
            rvol=round(indicators.get("rvol", 1.0), 2),
            last_price=round(last_price, 2),
        )

    async def scan_all(self, symbols: list[str]) -> list[ScoredCandidate]:
        """扫描全部标的，返回按 composite 降序排列的候选列表.

        Args:
            symbols: 股票代码列表

        Returns:
            排序后的 ScoredCandidate 列表
        """
        import asyncio

        from src.common.aio import safe_create_task

        results: list[ScoredCandidate] = []
        total = len(symbols)
        passed_count = 0
        skipped_count = 0

        # 限制并发避免内存压力
        sem = asyncio.Semaphore(20)

        async def _eval_one(sym: str) -> None:
            nonlocal passed_count, skipped_count
            async with sem:
                try:
                    candidate = await self.evaluate_single(sym)
                    if candidate:
                        results.append(candidate)
                        passed_count += 1
                    else:
                        skipped_count += 1
                except Exception:
                    skipped_count += 1
                    LOG.debug("%s: 评估异常", sym, exc_info=True)

            current = passed_count + skipped_count
            if current % 100 == 0:
                LOG.info(
                    "扫描进度: %d/%d (通过: %d)",
                    current, total, passed_count,
                )

        tasks = [safe_create_task(_eval_one(s)) for s in symbols]
        await asyncio.gather(*tasks, return_exceptions=True)

        # 按 composite 降序排列
        results.sort(key=lambda c: c.composite_score, reverse=True)

        LOG.info(
            "扫描完成: total=%d passed=%d skipped=%d top_score=%.1f top_symbol=%s",
            total,
            passed_count,
            skipped_count,
            results[0].composite_score if results else 0,
            results[0].symbol if results else "N/A",
        )

        return results

    # ── 条件判断 ────────────────────────────────────────────────────

    def _check_condition_a(
        self, df: pd.DataFrame, indicators: dict
    ) -> ConditionResult:
        """条件 A: 突破 20 日高点 + 收盘确认 + 量能确认.

        - 收盘价站上 20 日最高（防盘中假突破，FIX-11）
        - RVOL ≥ 1.2
        - 优先门槛: 60 分
        - 低波动震荡市（SPY 在 SMA50/SMA200 间且 ATR<1.5%）分数减半
        """
        params = self.params
        lookback = params.cond_a_lookback_days

        if len(df) < lookback:
            return ConditionResult(name="A", score=params.cond_a_score, passed=False)

        highs = df["high"].iloc[-lookback:]
        max_20d_high = highs.max()
        today_close = df["close"].iloc[-1]

        rvol_val = indicators.get("rvol", 0)

        passed = (
            today_close >= max_20d_high * 0.999  # 收盘站上 20 日高点（容差）
            and rvol_val >= params.cond_a_rvol_min
        )

        # 震荡市检测（分析 1-1）：SPY 在 SMA50/SMA200 间且波动低 → 假突破高发
        score = params.cond_a_score
        if passed and self.spy_df is not None and len(self.spy_df) > 20:
            try:
                spy_close = self.spy_df["close"]
                spy_sma50 = spy_close.rolling(50).mean().dropna()
                spy_sma200 = spy_close.rolling(200).mean().dropna()
                spy_atr = (spy_close.rolling(20).max() - spy_close.rolling(20).min()).dropna()
                spy_latest = spy_close.iloc[-1]
                spy_atr_val = spy_atr.iloc[-1] / spy_latest if not spy_atr.empty else 0
                spy_sma50_val = spy_sma50.iloc[-1] if not spy_sma50.empty else 0
                spy_sma200_val = spy_sma200.iloc[-1] if not spy_sma200.empty else 0
                if spy_sma200_val < spy_latest < spy_sma50_val and spy_atr_val < 0.015:
                    score = int(score * 0.5)
                    LOG.debug("条件A: 震荡市分数减半 %d→%d", params.cond_a_score, score)
            except Exception:
                pass

        return ConditionResult(name="A", score=score, passed=bool(passed))

    def _check_condition_b(
        self, df: pd.DataFrame, indicators: dict
    ) -> ConditionResult:
        """条件 B: SMA50 趋势向上 + 价格在 SMA50/SMA20 之上.

        - SMA50 3 日线性回归斜率 > 0
        - Close > SMA50
        - Close > SMA20（新增 FIX-13，确保短期趋势也向上）
        - 优先门槛: 40 分
        """
        if len(df) < 55:
            return ConditionResult(name="B", score=self.params.cond_b_score, passed=False)

        sma50_series = indicators.get("sma50")
        if sma50_series is None or sma50_series.dropna().empty:
            return ConditionResult(name="B", score=self.params.cond_b_score, passed=False)

        close = df["close"]
        sma50_latest = sma50_series.dropna().iloc[-1]
        close_latest = close.iloc[-1]
        slope_val = indicators.get("sma50_slope", 0.0)

        # FIX-13: Close > SMA20 确保短期趋势向上
        sma20_series = indicators.get("sma20")
        sma20_check = True
        if sma20_series is not None and not sma20_series.dropna().empty:
            sma20_latest = sma20_series.dropna().iloc[-1]
            sma20_check = close_latest > sma20_latest

        passed = slope_val > 0 and close_latest > sma50_latest and sma20_check

        return ConditionResult(name="B", score=self.params.cond_b_score, passed=bool(passed))

    def _check_condition_c(
        self, df: pd.DataFrame, indicators: dict
    ) -> ConditionResult:
        """条件 C: 回测 SMA20 支撑反弹.

        - SMA20 > SMA50（短期均线在长期上方 = 趋势完好）
        - 最低价曾下触 SMA20（Low[-1] ≤ SMA20 × 1.005）
        - 收盘价 > SMA20（确认支撑有效）
        - 优先门槛: 50 分
        """
        buf = self.params.cond_c_touch_buffer_pct / 100.0  # 0.5% → 0.005

        if len(df) < 55:
            return ConditionResult(name="C", score=self.params.cond_c_score, passed=False)

        sma20_series = indicators.get("sma20")
        sma50_series = indicators.get("sma50")

        if (
            sma20_series is None or sma20_series.dropna().empty
            or sma50_series is None or sma50_series.dropna().empty
        ):
            return ConditionResult(name="C", score=self.params.cond_c_score, passed=False)

        sma20_latest = sma20_series.dropna().iloc[-1]
        sma50_latest = sma50_series.dropna().iloc[-1]

        # SMA20 > SMA50
        if sma20_latest <= sma50_latest:
            return ConditionResult(name="C", score=self.params.cond_c_score, passed=False)

        close_latest = df["close"].iloc[-1]
        low_prev = df["low"].iloc[-1] if "low" in df.columns else close_latest

        # Low 触及 SMA20（容差范围内）
        touched_sma20 = low_prev <= sma20_latest * (1.0 + buf)
        # Close 回到 SMA20 上方
        close_above_sma20 = close_latest > sma20_latest

        passed = touched_sma20 and close_above_sma20

        return ConditionResult(name="C", score=self.params.cond_c_score, passed=bool(passed))


# ── 便捷扫描函数 ──────────────────────────────────────────────────────


async def scan_universe(
    symbols: list[str],
    cache: DailyBarCache,
    screener_config: dict,
) -> tuple[list[ScoredCandidate], pd.DataFrame | None]:
    """扫描全部标的，返回排序候选列表 + SPY DataFrame.

    供 main.py / pipeline 调用.

    Args:
        symbols: S&P 500 成分股列表
        cache: 日线缓存
        screener_config: screener.yaml 的原始字典

    Returns:
        (candidates, spy_df)
    """
    params = ScreenerParams.from_yaml(screener_config)

    # 从缓存读取 SPY
    spy_df = await cache.get_bars("SPY", lookback_days=365)
    if spy_df is None or spy_df.empty:
        LOG.warning("SPY 基准数据不可用，RS 评分将为默认值 50")
        spy_df = pd.DataFrame()

    screener = TrendFollowingScreener(params, cache, spy_df)
    candidates = await screener.scan_all(symbols)

    return candidates, spy_df

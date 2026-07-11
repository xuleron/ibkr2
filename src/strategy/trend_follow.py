"""趋势追踪策略 (TF) — 入场信号生成 + 退出管理.

入场：候选池已在筛选阶段满足 3 条件之一（filters.py），此处将其转为
EntrySignal 并计算固定止损。
退出（设计文档 §4.2）：
- 固定止损：入场价 -7%
- 移动止损：创新高后止损上移到 SMA20
- 死叉退出：SMA50 下穿 SMA200
- 连续 3 日跌破 SMA50
- 跌破 SMA20 且 RVOL < 0.8（量价背离）
- 止盈：达到 3R 减仓 50%，剩余用 SMA20 尾随
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

import pandas as pd

from src.data.cache import DailyBarCache
from src.screener.candidate_pool import CandidatePool
from src.screener.indicators import compute_all_indicators
from src.strategy.base import EntrySignal, ExitDecision, Position, Strategy

LOG = logging.getLogger(__name__)


@dataclass
class TrendFollowParams:
    """从 config/strategies.yaml 的 trend_follow 段加载."""

    position_pct: float = 0.8
    stop_loss_pct: float = 0.07
    take_profit_r: float = 3.0
    sma50_death_cross_exit: bool = True
    sma50_3day_below_exit: bool = True
    rvol_divergence_threshold: float = 0.8

    @classmethod
    def from_yaml(cls, raw: dict) -> "TrendFollowParams":
        tf = raw.get("trend_follow", {})
        return cls(
            position_pct=float(tf.get("position_pct", 0.8)),
            stop_loss_pct=float(tf.get("stop_loss_pct", 0.07)),
            take_profit_r=float(tf.get("take_profit_r", 3.0)),
            sma50_death_cross_exit=bool(tf.get("sma50_death_cross_exit", True)),
            sma50_3day_below_exit=bool(tf.get("sma50_3day_below_exit", True)),
            rvol_divergence_threshold=float(tf.get("rvol_divergence_threshold", 0.8)),
        )


class TrendFollowStrategy(Strategy):
    """趋势追踪波段策略."""

    name = "TF"

    def __init__(self, params: TrendFollowParams, cache: DailyBarCache) -> None:
        self.params = params
        self.cache = cache

    # ── 入场 ───────────────────────────────────────────────────────

    async def evaluate(
        self,
        candidate_pool: CandidatePool,
        held_symbols: set[str],
        limit: int | None = None,
        live_prices: dict[str, float] | None = None,
    ) -> list[EntrySignal]:
        """从候选池生成入场信号.

        候选已在筛选阶段满足入场条件，这里只做：
        - 排除已持仓标的
        - 用实时价（有则用，否则回退候选 last_price）计算入场价/止损
        - 转为 EntrySignal（按 composite 降序）

        Args:
            candidate_pool: 活跃候选池
            held_symbols: 已持仓 / 已排队的标的，避免重复建仓
            limit: 最多返回的信号数
            live_prices: {symbol: 实时价}，用于盘中定仓/止损（R2-P1-7）
        """
        live_prices = live_prices or {}
        signals: list[EntrySignal] = []
        for cand in candidate_pool.ranked(limit=limit):
            sym = cand.symbol.upper()
            if sym in held_symbols:
                continue
            # 优先用实时价（盘中），否则回退扫描时的候选价
            lp = live_prices.get(sym)
            entry = lp if (lp and lp > 0) else cand.last_price
            if entry <= 0:
                continue
            # FIX-09: ATR 自适应止损 — max(固定%, 2×ATR/price)
            stop_loss_pct = self.params.stop_loss_pct
            try:
                df = await self.cache.get_bars(sym, lookback_days=90)
                if df is not None and len(df) > 20:
                    ind = compute_all_indicators(df, None)
                    atr14 = ind.get("atr14")
                    if atr14 is not None and not atr14.dropna().empty:
                        atr_val = float(atr14.dropna().iloc[-1])
                        stop_loss_pct = max(stop_loss_pct, atr_val / entry * 2.0)
            except Exception:
                pass  # 数据不足回退固定止损
            stop = round(entry * (1.0 - stop_loss_pct), 2)
            signals.append(
                EntrySignal(
                    symbol=sym,
                    strategy=self.name,
                    entry_price=entry,
                    stop_price=stop,
                    reason=f"趋势条件{cand.condition} RS={cand.rs_score:.0f} composite={cand.composite_score:.1f}",
                    score=cand.composite_score,
                    meta={
                        "condition": cand.condition,
                        "rs_score": cand.rs_score,
                        "rvol": cand.rvol,
                    },
                )
            )
        LOG.info("TF.evaluate: 候选=%d 已持仓排除后信号=%d", len(candidate_pool.candidates), len(signals))
        return signals

    # ── 退出 ───────────────────────────────────────────────────────

    async def check_exits(
        self,
        positions: dict[str, Position],
        live_prices: dict[str, float] | None = None,
    ) -> list[ExitDecision]:
        """检查所有 TF 持仓的退出条件.

        Args:
            positions: 全部持仓（处理 strategy == "TF" 及接管仓 "ADOPTED"）
            live_prices: {symbol: 最新价}，无则用缓存最后收盘价
        """
        decisions: list[ExitDecision] = []
        live_prices = live_prices or {}

        for sym, pos in list(positions.items()):
            # 接管仓（ADOPTED）也用 TF 的技术退出规则管理（止损/死叉/移动止损）
            if pos.strategy not in (self.name, "ADOPTED"):
                continue
            try:
                decision = await self._check_one(pos, live_prices.get(sym))
                if decision:
                    decisions.append(decision)
            except Exception:
                LOG.warning("TF 退出检查异常: %s", sym, exc_info=True)

        return decisions

    async def _check_one(
        self, pos: Position, live_price: float | None
    ) -> ExitDecision | None:
        """单个持仓退出判断，返回 None 表示继续持有."""
        df = await self.cache.get_bars(pos.symbol, lookback_days=365)
        if df is None or df.empty or len(df) < 55:
            # 数据不足仍检查固定止损（R2-P2-19），避免裸奔
            if df is not None and not df.empty:
                close = float(df["close"].iloc[-1])
                price = live_price if (live_price and live_price > 0) else close
                if price <= pos.stop_price:
                    return ExitDecision(position=pos, reason=f"止损触发(数据不足) price={price:.2f} <= stop={pos.stop_price:.2f}",
                                        exit_shares=pos.shares, kind="FULL")
            elif live_price and live_price > 0 and live_price <= pos.stop_price:
                return ExitDecision(position=pos, reason=f"止损触发(无日线) price={live_price:.2f} <= stop={pos.stop_price:.2f}",
                                    exit_shares=pos.shares, kind="FULL")
            return None

        indicators = compute_all_indicators(df, None)
        close = float(df["close"].iloc[-1])
        price = live_price if (live_price and live_price > 0) else close

        sma20_series = indicators.get("sma20")
        sma50_series = indicators.get("sma50")
        sma200_series = indicators.get("sma200")

        sma20 = self._last_valid(sma20_series)
        sma50 = self._last_valid(sma50_series)
        sma200 = self._last_valid(sma200_series)

        # 更新最高价水位（先判断本次是否创新高，供移动止损用）
        made_new_high = price > pos.high_water_mark
        if made_new_high:
            pos.high_water_mark = price

        # 1. 固定止损（含移动止损上移后的 stop_price）
        if price <= pos.stop_price:
            return ExitDecision(position=pos, reason=f"止损触发 price={price:.2f} <= stop={pos.stop_price:.2f}",
                                exit_shares=pos.shares, kind="FULL")

        # 2. 死叉退出：SMA50 下穿 SMA200（用下穿事件而非状态，R2-P2-13）
        if self.params.sma50_death_cross_exit and self._death_cross(sma50_series, sma200_series):
            return ExitDecision(position=pos, reason=f"死叉退出 SMA50 下穿 SMA200",
                                exit_shares=pos.shares, kind="FULL")

        # 3. 连续 3 日跌破 SMA50
        if self.params.sma50_3day_below_exit and sma50_series is not None:
            if self._n_days_below(df["close"], sma50_series, 3):
                return ExitDecision(position=pos, reason="连续3日跌破SMA50",
                                    exit_shares=pos.shares, kind="FULL")

        # 4. 跌破 SMA20 且 RVOL < 0.8（量价背离）
        rvol_val = indicators.get("rvol", 1.0)
        if sma20 and price < sma20 and rvol_val < self.params.rvol_divergence_threshold:
            return ExitDecision(position=pos, reason=f"跌破SMA20且量价背离 RVOL={rvol_val:.2f}",
                                exit_shares=pos.shares, kind="FULL")

        # 5. 3R 止盈减仓 50%
        if not pos.scaled_out and pos.r_unit > 0:
            gain_per_share = price - pos.entry_price
            if gain_per_share >= self.params.take_profit_r * pos.r_unit:
                half = pos.shares // 2
                if half >= 1:
                    return ExitDecision(position=pos,
                                        reason=f"达到{self.params.take_profit_r:.0f}R，减仓50%",
                                        exit_shares=half, kind="PARTIAL")

        # 6. 移动止损：创新高后，止损上移到 SMA20（只上移不下移）
        if made_new_high and sma20 and sma20 > pos.stop_price and price > pos.entry_price:
            new_stop = round(sma20, 2)
            return ExitDecision(position=pos, reason=f"移动止损上移到SMA20={new_stop:.2f}",
                                exit_shares=0, kind="TRAIL", new_stop=new_stop)

        return None

    # ── 辅助 ───────────────────────────────────────────────────────

    @staticmethod
    def _last_valid(series: pd.Series | None) -> float | None:
        if series is None:
            return None
        s = series.dropna()
        if s.empty:
            return None
        return float(s.iloc[-1])

    @staticmethod
    def _n_days_below(close: pd.Series, sma: pd.Series, n: int) -> bool:
        """最近 n 日收盘价是否全部低于 SMA，且累计偏离 ≥1%（FIX-14）."""
        aligned = pd.concat([close, sma], axis=1).dropna()
        if len(aligned) < n:
            return False
        tail = aligned.iloc[-n:]
        below = (tail.iloc[:, 0] < tail.iloc[:, 1]).all()
        if not below:
            return False
        deviation_sum = ((tail.iloc[:, 1] - tail.iloc[:, 0]) / tail.iloc[:, 1]).sum()
        return deviation_sum >= 0.01

    @staticmethod
    def _death_cross(sma50_series, sma200_series) -> bool:
        """死叉下穿事件：前一日 SMA50 ≥ SMA200 且今日 SMA50 < SMA200（R2-P2-13）.

        用穿越事件而非"当前 SMA50 < SMA200"状态，避免持有期间只要处于死叉
        状态就反复触发（本应只在刚下穿那一刻退出）。
        """
        if sma50_series is None or sma200_series is None:
            return False
        aligned = pd.concat([sma50_series, sma200_series], axis=1).dropna()
        if len(aligned) < 2:
            return False
        prev50, prev200 = aligned.iloc[-2, 0], aligned.iloc[-2, 1]
        cur50, cur200 = aligned.iloc[-1, 0], aligned.iloc[-1, 1]
        return bool(prev50 >= prev200 and cur50 < cur200)

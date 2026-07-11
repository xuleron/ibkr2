"""事件驱动策略 (ED) — 财报脉冲.

设计文档 §4.3-4.4：
入场（全部通过）：
  1. 发财报且在当日财报窗口
  2. 开盘跳空方向明确：|open - prev_close| / prev_close > 1%
  3. 从开盘起 30 分钟没有回补跳空缺口
  4. LLM 判断结果与跳空方向一致
  5. 趋势方向与跳空方向一致 → 强确认；相反 → 仓位减半、止损收紧至 4%
退出：
  - 固定 T+3（持有 3 个交易日）
  - 期间触发 -5% 止损提前退出

统计追踪：记录每笔 LLM 判断与实际结果，累积准确率。
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import time
from pathlib import Path

from src.data.cache import DailyBarCache
from src.llm.client import LLMClient
from src.runtime.clock import now_et
from src.screener.indicators import compute_all_indicators
from src.strategy.base import EntrySignal, ExitDecision, Position, Strategy

LOG = logging.getLogger(__name__)


def _parse_hhmm(s: str) -> time:
    parts = str(s).split(":")
    return time(int(parts[0]), int(parts[1]) if len(parts) > 1 else 0)


@dataclass
class EventDrivenParams:
    """从 config/strategies.yaml 的 event_driven 段加载."""

    position_pct: float = 0.2
    stop_loss_pct: float = 0.05
    min_gap_pct: float = 0.01
    holding_days: int = 3
    entry_window_start: str = "10:00"
    entry_window_end: str = "11:00"
    trend_opposite_size_mult: float = 0.5
    trend_opposite_stop_pct: float = 0.04  # 趋势反向时收紧止损

    @classmethod
    def from_yaml(cls, raw: dict) -> "EventDrivenParams":
        ed = raw.get("event_driven", {})
        return cls(
            position_pct=float(ed.get("position_pct", 0.2)),
            stop_loss_pct=float(ed.get("stop_loss_pct", 0.05)),
            min_gap_pct=float(ed.get("min_gap_pct", 0.01)),
            holding_days=int(ed.get("holding_days", 3)),
            entry_window_start=str(ed.get("entry_window_start", "10:00")),
            entry_window_end=str(ed.get("entry_window_end", "11:00")),
            trend_opposite_size_mult=float(ed.get("trend_opposite_size_mult", 0.5)),
            trend_opposite_stop_pct=float(ed.get("trend_opposite_stop_pct", 0.04)),
        )


@dataclass
class MarketSnapshot:
    """事件驱动评估所需的盘中快照（由管线从 IBKR 提供）."""

    symbol: str
    prev_close: float  # 昨日收盘
    today_open: float  # 今日开盘
    current_price: float  # 当前价（用于检查跳空是否回补）
    headline: str = ""  # 财报标题（可空）
    summary: str = ""  # 财报摘要（可空）
    earnings_date: str = ""  # 财报日 YYYY-MM-DD（用于统计配对，跨日持仓不错位）


class EarningsStatsTracker:
    """事件驱动 LLM 判断统计追踪（设计文档 §4.4）."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.records: list[dict] = []
        self._load()

    def _load(self) -> None:
        if self.path.is_file():
            try:
                self.records = json.loads(self.path.read_text(encoding="utf-8"))
            except Exception as e:
                LOG.warning("财报统计加载失败: %s", e)
                self.records = []

    def record_entry(
        self, symbol: str, earnings_date: str, llm_judgment: str,
        llm_provider: str, price_day1: float,
    ) -> None:
        """建仓时记录一条待跟踪的判断."""
        self.records.append({
            "symbol": symbol,
            "earnings_date": earnings_date,
            "llm_judgment": llm_judgment,
            "llm_provider": llm_provider,
            "price_day1": price_day1,
            "price_day3": None,
            "profitable": None,
        })
        self._save()

    def record_exit(self, symbol: str, earnings_date: str, price_day3: float) -> None:
        """退出时补全实际结果."""
        for rec in reversed(self.records):
            if rec["symbol"] == symbol and rec["earnings_date"] == earnings_date and rec["price_day3"] is None:
                rec["price_day3"] = price_day3
                rec["profitable"] = price_day3 > rec["price_day1"]
                break
        self._save()

    def accuracy(self, provider: str | None = None) -> float:
        """LLM 判断准确率（POSITIVE→涨 或 NEGATIVE→跌 视为正确）.

        只统计有方向判断（POSITIVE/NEGATIVE）的样本；NEUTRAL 是"放行纯价格信号"
        不代表 LLM 方向判断，计入分母会拉低准确率、误伤 provider（R3-P1-9）。
        """
        done = [
            r for r in self.records
            if r.get("profitable") is not None and r.get("llm_judgment") in ("POSITIVE", "NEGATIVE")
        ]
        if provider:
            done = [r for r in done if r.get("llm_provider") == provider]
        if not done:
            return 0.0
        correct = 0
        for r in done:
            j = r["llm_judgment"]
            prof = r["profitable"]
            if (j == "POSITIVE" and prof) or (j == "NEGATIVE" and not prof):
                correct += 1
        return correct / len(done)

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(self.records, indent=2, ensure_ascii=False), encoding="utf-8")


class EventDrivenStrategy(Strategy):
    """财报脉冲事件驱动策略."""

    name = "ED"

    def __init__(
        self,
        params: EventDrivenParams,
        cache: DailyBarCache,
        llm: LLMClient,
        stats: EarningsStatsTracker,
    ) -> None:
        self.params = params
        self.cache = cache
        self.llm = llm
        self.stats = stats

    # ── 入场 ───────────────────────────────────────────────────────

    async def evaluate(
        self,
        snapshots: dict[str, MarketSnapshot],
        held_symbols: set[str],
        earnings_today: list[str],
        now=None,
    ) -> list[EntrySignal]:
        """评估今日财报窗口内的标的.

        Args:
            snapshots: {symbol: MarketSnapshot} 盘中快照
            held_symbols: 已持仓/排队标的
            earnings_today: 命中财报窗口的标的
            now: 当前 ET 时间（默认 now_et()，便于测试）
        """
        # 入场时间窗门控（R2-P0-3）：仅在 entry_window_start~end 内评估，
        # 天然满足"开盘后 30 分钟验证跳空不回补"（窗口默认 10:00-11:00）
        cur = (now or now_et()).timetz().replace(tzinfo=None)
        win_start = _parse_hhmm(self.params.entry_window_start)
        win_end = _parse_hhmm(self.params.entry_window_end)
        if not (win_start <= cur <= win_end):
            LOG.debug("ED: 当前 %s 不在入场窗 %s~%s，跳过", cur, win_start, win_end)
            return []

        signals: list[EntrySignal] = []
        for sym in earnings_today:
            sym = sym.upper()
            if sym in held_symbols:
                continue
            snap = snapshots.get(sym)
            if snap is None:
                continue
            try:
                sig = await self._evaluate_one(snap)
                if sig:
                    signals.append(sig)
            except Exception:
                LOG.warning("ED 评估异常: %s", sym, exc_info=True)

        LOG.info("ED.evaluate: 财报窗口=%d 信号=%d", len(earnings_today), len(signals))
        return signals

    async def _evaluate_one(self, snap: MarketSnapshot) -> EntrySignal | None:
        if snap.prev_close <= 0 or snap.today_open <= 0:
            return None

        # 条件 2: 跳空方向明确
        gap_pct = (snap.today_open - snap.prev_close) / snap.prev_close
        if abs(gap_pct) < self.params.min_gap_pct:
            return None
        gap_dir = "UP" if gap_pct > 0 else "DOWN"

        # 只做多：向下跳空不建多仓
        if gap_dir == "DOWN":
            LOG.debug("%s 向下跳空，跳过（只做多）", snap.symbol)
            return None

        # 条件 3: 30 分钟不回补缺口 —— 用 current_price 相对开盘判断
        # 向上跳空后价格若回落到昨收之下即视为回补
        if snap.current_price <= snap.prev_close:
            LOG.debug("%s 跳空已回补 current=%.2f prev_close=%.2f", snap.symbol, snap.current_price, snap.prev_close)
            return None

        # 条件 5 前置: 计算趋势方向
        trend_up = await self._trend_up(snap.symbol)

        # 条件 3(LLM): 判断方向与跳空一致（记录实际使用的 provider，R2-P2-7）
        judgment, used_provider = await self.llm.judge_earnings_impact_ex(
            symbol=snap.symbol,
            headline=snap.headline or f"{snap.symbol} 财报",
            summary=snap.summary or "",
            price_direction=gap_dir,
        )
        # LLM 准确率闭环（R2-P2-10）：某 provider 样本足够且准确率<50% → 判断降级为 NEUTRAL
        # （回退纯价格信号），避免被不可靠的 provider 误导
        if used_provider and judgment != "NEUTRAL":
            done = [r for r in self.stats.records
                    if r.get("profitable") is not None
                    and r.get("llm_judgment") in ("POSITIVE", "NEGATIVE")
                    and r.get("llm_provider") == used_provider]
            if len(done) >= 10 and self.stats.accuracy(used_provider) < 0.5:
                LOG.info("%s: provider=%s 准确率<50%%(n=%d)，判断降级 NEUTRAL", snap.symbol, used_provider, len(done))
                judgment = "NEUTRAL"
        # 向上跳空需要 LLM 非 NEGATIVE（NEUTRAL 放行 = 回退纯价格信号）
        if judgment == "NEGATIVE":
            LOG.info("%s LLM 判断 NEGATIVE 与向上跳空冲突，跳过", snap.symbol)
            return None

        # 条件 5: 趋势方向与跳空一致性 → 决定仓位/止损
        entry = snap.current_price
        if trend_up:
            stop_pct = self.params.stop_loss_pct
            size_mult = 1.0
            confirm = "趋势同向"
        else:
            stop_pct = self.params.trend_opposite_stop_pct
            size_mult = self.params.trend_opposite_size_mult
            confirm = "趋势反向(减半+收紧止损)"

        stop = round(entry * (1.0 - stop_pct), 2)

        return EntrySignal(
            symbol=snap.symbol,
            strategy=self.name,
            entry_price=entry,
            stop_price=stop,
            reason=f"财报跳空+{gap_pct*100:.1f}% LLM={judgment} {confirm}",
            score=abs(gap_pct) * 100,
            meta={
                "gap_pct": round(gap_pct, 4),
                "gap_dir": gap_dir,
                "llm_judgment": judgment,
                "llm_provider": used_provider or self.llm.config.provider,
                "size_mult": size_mult,
                "trend_up": trend_up,
                "earnings_date": snap.earnings_date,
            },
        )

    async def _trend_up(self, symbol: str) -> bool:
        """判断标的趋势方向（SMA50 向上且价格在其上）."""
        df = await self.cache.get_bars(symbol, lookback_days=365)
        if df is None or df.empty or len(df) < 55:
            return False
        ind = compute_all_indicators(df, None)
        sma50_series = ind.get("sma50")
        if sma50_series is None or sma50_series.dropna().empty:
            return False
        sma50 = float(sma50_series.dropna().iloc[-1])
        close = float(df["close"].iloc[-1])
        slope = ind.get("sma50_slope", 0.0)
        return slope > 0 and close > sma50

    # ── 退出 ───────────────────────────────────────────────────────

    async def check_exits(
        self,
        positions: dict[str, Position],
        live_prices: dict[str, float] | None = None,
        trading_days_held: dict[str, int] | None = None,
    ) -> list[ExitDecision]:
        """检查 ED 持仓退出：固定 T+N 或 -5% 止损."""
        decisions: list[ExitDecision] = []
        live_prices = live_prices or {}
        trading_days_held = trading_days_held or {}

        for sym, pos in positions.items():
            if pos.strategy != self.name:
                continue
            # 无实时价时回退到缓存最后收盘价，确保止损始终被检查（对齐 TF）
            price = live_prices.get(sym)
            if not (price and price > 0):
                df = await self.cache.get_bars(sym, lookback_days=5)
                if df is not None and not df.empty:
                    price = float(df["close"].iloc[-1])
            if price and price > 0 and price <= pos.stop_price:
                decisions.append(ExitDecision(position=pos,
                                              reason=f"ED止损 price={price:.2f} <= stop={pos.stop_price:.2f}",
                                              exit_shares=pos.shares, kind="FULL"))
                continue
            held = trading_days_held.get(sym, 0)
            if held >= self.params.holding_days:
                decisions.append(ExitDecision(position=pos,
                                              reason=f"ED固定T+{self.params.holding_days}退出",
                                              exit_shares=pos.shares, kind="FULL"))

        return decisions

"""风控管理器 — R1-R8 门控 (设计文档 §5).

所有 EntrySignal 必经 gate()，策略无权绕过。
门控顺序：R1(定仓) → R2(当日亏损) → R3(持仓上限/排队) → R4(VIX)
        → R5(大盘) → R6(行业) → R7(连亏降仓) → R8(周五/收盘前)
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, time

from src.config.settings import AccountConfig, RiskConfig
from src.runtime.clock import now_et
from src.screener.indicators import sma, slope
from src.strategy.base import EntrySignal, Position

LOG = logging.getLogger(__name__)

# 无 PDT 限制的哨兵值（IBKR 返回 -1 时）
PDT_UNLIMITED = 999


def _parse_day_trades_remaining(value: object) -> int | None:
    """解析 IBKR DayTradesRemaining 字段.

    IBKR 可能返回：
    - 纯整数字符串 "3"
    - 元组字符串 "(3,3,3,3,3)"（未来 5 日各自剩余，取首项）
    - "-1" 表示未受 PDT 限制 → 返回 PDT_UNLIMITED
    无法解析返回 None。
    """
    if value is None:
        return None
    s = str(value).strip()
    if not s:
        return None
    if s.startswith("(") and s.endswith(")"):
        inner = s[1:-1].strip()
        if not inner:
            return None
        s = inner.split(",")[0].strip()
    try:
        n = int(float(s))
    except ValueError:
        return None
    return PDT_UNLIMITED if n < 0 else n


@dataclass
class SizedOrder:
    """通过风控、已定仓的订单."""

    signal: EntrySignal
    shares: int
    adjusted_stop: float
    notes: str = ""


class RiskManager:
    """R1-R8 风控门控."""

    def __init__(self, risk: RiskConfig, account: AccountConfig, account_id: str = "",
                 strategy_budgets: dict | None = None) -> None:
        self.risk = risk
        self.account = account
        # IBKR 账号（一个用户可管多账号；用于净值查询过滤）。
        # 为空时运行时从 state.account_id（managedAccounts 解析）取。
        self.account_id = account_id
        # 策略仓位预算占比（如 {"TF": 0.8, "ED": 0.2}），用于 R1 资金上限分配（R2-P2-4）
        self.strategy_budgets = strategy_budgets or {}

    def _acct(self, state) -> str:
        return self.account_id or getattr(state, "account_id", "") or ""

    # ── 主入口 ─────────────────────────────────────────────────────

    async def gate(
        self,
        signals: list[EntrySignal],
        state,  # RuntimeState
    ) -> list[SizedOrder]:
        """对入场信号列表逐条应用 R1-R8，返回可下单列表.

        排队 (R3) 的信号会推入 state.pending_queue。
        """
        if not signals:
            return []

        # R5-P1-1: R2 熔断粘滞到跨日（设计 §5.2）；跨日清零由 _roll_trading_day 负责
        if state.risk_halted:
            LOG.warning("R2 熔断仍有效（粘滞），拒绝所有新信号")
            return []

        equity = await self._get_equity(state)
        state.current_equity = equity
        if state.day_start_equity <= 0:
            state.day_start_equity = equity

        # R2: 当日亏损熔断（全局）
        if self._daily_loss_halt(state):
            state.risk_halted = True
            LOG.warning("R2 熔断: 当日亏损超 %.0f%%，拒绝所有新信号", self.risk.max_daily_loss_pct * 100)
            return []

        # R4: VIX 全局判断
        vix = state.vix
        if vix and vix > self.risk.vix_reject:
            LOG.warning("R4: VIX=%.1f > %.0f，拒绝所有新信号", vix, self.risk.vix_reject)
            return []

        # R5: 大盘方向（全局）
        if self._market_bearish(state):
            LOG.warning("R5: SPY 处于 200SMA 下方且 SMA50 向下，拒绝所有新信号")
            return []

        # R8: 周五 14:00 后 / 收盘前禁开新仓（全局）
        if self._time_cutoff():
            LOG.info("R8: 处于禁开新仓时间窗，拒绝所有新信号")
            return []

        # PDT: 日内交易次数不足时拒绝所有新信号（唯一入口；传入信号数用于本地预扣）
        if not await self.pdt_allows_entry(state, signals_count=len(signals)):
            LOG.warning("PDT: 剩余日内交易次数不足，拒绝所有新信号")
            return []

        # R7: 连亏降仓乘数
        streak_mult = self._streak_multiplier(state)

        # 逐信号定仓 + 逐票门控
        orders: list[SizedOrder] = []
        # 当前占用与行业统计（含本轮已批准的）
        sector_counts = self._sector_counts(state)
        open_count = len(state.positions)

        for sig in sorted(signals, key=lambda s: s.score, reverse=True):
            sym = sig.symbol.upper()

            # 交易排除名单：定投 ETF 等，直接拒绝（不建仓）
            if sym in getattr(state, "excluded_symbols", frozenset()):
                LOG.info("排除名单: 拒绝 %s 入场", sym)
                continue

            # 已持仓/已排队/当日不重试
            if sym in state.positions or sym in state.no_retry_today:
                continue

            # R3: 持仓上限 → 排队（不拒绝）。按 symbol 去重，避免同标的重复入队
            # （EntrySignal 含 created_at，`sig not in queue` 的对象相等判断不可靠，R2-P2-16）
            if open_count + len(orders) >= self.risk.max_positions:
                if sym not in {s.symbol for s in state.pending_queue}:
                    state.pending_queue.append(sig)
                LOG.info("R3: 持仓已满 (%d)，%s 进入排队", self.risk.max_positions, sym)
                continue

            # R6: 同行业上限
            sector = state.sector_map.get(sym)
            if sector:
                if sector_counts.get(sector, 0) >= self.risk.max_per_sector:
                    LOG.info("R6: 行业 %s 已达上限 %d，拒绝 %s", sector, self.risk.max_per_sector, sym)
                    continue

            # ED 趋势反向减半（信号 meta 里的 size_mult）
            size_mult = float(sig.meta.get("size_mult", 1.0)) * streak_mult

            # R1: 定仓
            shares = self._r1_shares(sig, equity, size_mult)
            if shares < 1:
                LOG.info("R1: %s 计算股数 < 1，跳过 (entry=%.2f risk/share=%.2f)",
                         sym, sig.entry_price, sig.risk_per_share)
                continue

            orders.append(SizedOrder(signal=sig, shares=shares, adjusted_stop=sig.stop_price,
                                     notes=f"size_mult={size_mult:.2f}"))
            if sector:
                sector_counts[sector] = sector_counts.get(sector, 0) + 1

        LOG.info("风控门控: 输入=%d 通过=%d 排队=%d equity=%.0f streak_mult=%.2f",
                 len(signals), len(orders), len(state.pending_queue), equity, streak_mult)
        return orders

    # ── R1 定仓 ────────────────────────────────────────────────────

    def _r1_shares(self, sig: EntrySignal, equity: float, size_mult: float) -> int:
        """R1: shares = min(risk预算/每股风险, 资金上限/价格)."""
        risk_per_share = sig.risk_per_share
        if risk_per_share <= 0 or sig.entry_price <= 0:
            return 0

        # 风险预算 = 总资金 × 单笔风险% × 降仓乘数
        risk_budget = equity * self.risk.per_trade_pct * size_mult
        shares_by_risk = risk_budget / risk_per_share

        # 资金占用上限：按策略预算占比分配（TF 80% / ED 20%，R2-P2-4）
        budget_pct = self.strategy_budgets.get(sig.strategy, 1.0)
        cap = min(self.risk.max_position_capital, equity * budget_pct) * size_mult
        shares_by_capital = cap / sig.entry_price

        return int(min(shares_by_risk, shares_by_capital))

    # ── R2 当日亏损 ────────────────────────────────────────────────

    def _daily_loss_halt(self, state) -> bool:
        """R2 当日亏损熔断.

        基于**当日已实现盈亏**相对风控净值基数，paper 模式（净值恒为
        fallback_equity）下同样有效（R3-P0-1）：
          亏损比 = -day_realized_pnl / 风控净值 ≥ max_daily_loss_pct → 熔断
        """
        base = state.day_start_equity
        if base <= 0:
            return False
        realized = getattr(state, "day_realized_pnl", 0.0)
        if realized >= 0:
            return False
        loss_pct = (-realized) / base
        return loss_pct >= self.risk.max_daily_loss_pct

    # ── R4 VIX 减半（对现有持仓）─────────────────────────────────────

    def should_halve_positions(self, state) -> bool:
        """R4: VIX 首次突破 vix_halve 时触发一次减半.

        用 state.vix_halved 标记防止每轮重复减半：
        - VIX > vix_halve 且尚未减半 → 触发（返回 True）；vix_halved 由 pipeline
          在至少一笔减半成交后置位（R2-P1-4，避免全失败时误标记）
        - VIX 回落到 vix_halve × vix_recovery_factor 之下 → 解除标记（滞后恢复）
        - 中间区间 → 维持现状，不重复减半
        """
        vix = state.vix
        if not vix:
            return False

        recovery_level = self.risk.vix_halve * self.risk.vix_recovery_factor
        if state.vix_halved:
            # 已减半：仅在明显回落后解除标记
            if vix < recovery_level:
                state.vix_halved = False
                LOG.info("R4: VIX 回落至 %.1f (< %.1f)，解除减半状态", vix, recovery_level)
            return False

        # 未减半：突破阈值则触发（置位交给 pipeline._halve_positions 成交后处理）
        return vix > self.risk.vix_halve

    # ── R5 大盘方向 ────────────────────────────────────────────────

    def _market_bearish(self, state) -> bool:
        spy = state.spy_df
        if spy is None or spy.empty or "close" not in spy.columns or len(spy) < 200:
            return False  # 数据不足不拦截
        close = spy["close"]
        sma200 = sma(close, 200).dropna()
        sma50 = sma(close, 50).dropna()
        if sma200.empty or len(sma50) < 3:
            return False
        below_200 = close.iloc[-1] < sma200.iloc[-1]
        sma50_down = slope(sma50, 3) < 0
        return bool(below_200 and sma50_down)

    # ── R6 行业统计 ────────────────────────────────────────────────

    def _sector_counts(self, state) -> dict[str, int]:
        counts: dict[str, int] = {}
        for sym in state.positions:
            sec = state.sector_map.get(sym)
            if sec:
                counts[sec] = counts.get(sec, 0) + 1
        return counts

    # ── R7 连亏降仓 ────────────────────────────────────────────────

    def _streak_multiplier(self, state) -> float:
        """R7 降仓乘数（带迟滞恢复）.

        - 连亏 3 笔 → ×0.75；连亏 5 笔 → ×0.5
        - 恢复：需连续盈利 2 笔才解除降仓（设计要求），非一笔即恢复
        乘数存于 state.r7_size_mult，由 _update_streak_multiplier 在结算时更新。
        """
        return state.r7_size_mult

    def _update_streak_multiplier(self, state) -> None:
        """在每笔平仓结算后调用，按当前 streak 更新 R7 乘数（迟滞恢复）."""
        losing = -state.streak if state.streak < 0 else 0
        if losing >= 5:
            state.r7_size_mult = self.risk.losing_streak_5_mult
        elif losing >= 3:
            state.r7_size_mult = self.risk.losing_streak_3_mult
        elif state.streak >= 2:
            # 连胜 2 笔才解除降仓
            state.r7_size_mult = 1.0
        # 中间态（连胜 1 笔 / 连亏 1-2 笔）：维持上一乘数不变（迟滞）

    # ── R8 时间窗 ──────────────────────────────────────────────────

    def _time_cutoff(self) -> bool:
        now = now_et()
        # 收盘前禁开新仓
        close_cut = self._parse_time(self.risk.market_close_cutoff)
        if now.timetz().replace(tzinfo=None) >= close_cut:
            return True
        # 周五 14:00 后
        if now.weekday() == 4:  # 周五
            fri_cut = self._parse_time(self.risk.friday_cutoff)
            if now.timetz().replace(tzinfo=None) >= fri_cut:
                return True
        return False

    @staticmethod
    def _parse_time(hhmm: str) -> time:
        parts = hhmm.split(":")
        return time(int(parts[0]), int(parts[1]) if len(parts) > 1 else 0)

    # ── PDT (Pattern Day Trader) ───────────────────────────────────

    async def pdt_allows_entry(self, state, signals_count: int = 0) -> bool:
        """唯一的 PDT 检查入口 —— 所有 PDT 判断都走此方法.

        返回 True 表示 PDT 规则允许开新仓。

        背景：法规上 PDT 限制已取消，IBKR 升级中很快也会取消。
        届时把 config 的 risk.pdt_enabled 设为 false 即可整体跳过；
        若 IBKR 彻底取消，可直接让本方法恒定 return True。
        **不要在别处散落 PDT 逻辑**，只维护此方法。

        当前实现：
        - 开关关闭 → 直接放行
        - 账户净值 ≥ pdt_min_equity（默认 $25k）→ 不受 PDT 约束，放行
        - 否则读取 IBKR 的 DayTradesRemaining：
            用本地计数替代简单阈值。统计已有今日入场仓 + 本批最多可入的 N 笔，
            保障 projected + 1（保底）≤ remaining。
            IBKR 的 DTR 只在卖出后扣减，同次 gate() 内多笔信号全读同一值，
            不能靠静态阈值拦截同轮多开（X-P2，对照 ibkr-ai-quant 07-07）。
        - 无法获取（未连接/paper/异常）→ 放行（不因数据缺失误伤）
        """
        if not self.risk.pdt_enabled:
            return True

        # 高净值账户不受 PDT 限制
        equity = state.current_equity or await self._get_equity(state)
        if equity >= self.risk.pdt_min_equity:
            return True

        remaining = await self._day_trades_remaining(state)
        if remaining is None:
            # 拿不到官方数据时不拦截（避免误伤），仅告警
            LOG.debug("PDT: 无法获取 DayTradesRemaining，默认放行")
            return True

        # X-P2: 本地计数 — 统计已有今日入场仓 + 本批最多入几笔
        today = now_et().strftime("%Y-%m-%d")
        today_entries = sum(1 for p in state.positions.values() if getattr(p, "entry_date", "") == today)
        # 本批最多可入：信号数上限不能超过剩余仓位
        ceiling = min(signals_count, self.risk.max_positions - len(state.positions))
        ceiling = max(ceiling, 0)  # 满仓时 ceiling=0
        projected = today_entries + ceiling
        # 需至少预留 1 个 DTR 槽位作退出保底
        if remaining <= projected:
            LOG.warning("PDT: DTR=%d 不足以覆盖已有今日入场=%d + 本批最多=%d（需%d），拒绝新入场",
                        remaining, today_entries, ceiling, projected + 1)
            return False
        return True

    async def _day_trades_remaining(self, state) -> int | None:
        """从 IBKR accountSummary 读取剩余日内交易次数.

        处理要点（对齐 ibkr-ai-quant）：
        - 多账号：按 account_id 过滤，避免读到别的账号/汇总行
        - tuple 格式：IBKR 可能返回 "(a,b,c,...)"，取首项
        - -1：IBKR 表示"无 PDT 限制/未跟踪"，此处返回一个大值(999)代表不受限

        Returns:
            剩余次数（999=无限制）；无法获取时返回 None。
        """
        if state.ib is None or not state.connected:
            return None
        try:
            summary = await state.ib.accountSummaryAsync()
            _acct = self._acct(state)
            raw = None
            for row in summary:
                if row.tag != "DayTradesRemaining":
                    continue
                if _acct and getattr(row, "account", "") not in ("", _acct):
                    continue
                raw = row.value
                break
            parsed = _parse_day_trades_remaining(raw)
            LOG.debug("DayTradesRemaining raw=%r parsed=%s (account=%s)", raw, parsed, self.account_id or "*")
            return parsed
        except Exception as e:
            LOG.debug("获取 DayTradesRemaining 失败: %s", e)
        return None

    # ── 总资金 ─────────────────────────────────────────────────────

    async def _get_equity(self, state) -> float:
        """获取总资金：优先 IBKR NetLiquidation，失败用 fallback.

        一个用户可管理多个账号，因此用 account_id 过滤对应账号的净值；
        未配置 account_id 时取任一非零 NetLiquidation（单账号场景）。
        """
        if not self.account.use_ibkr_equity or state.ib is None or not state.connected:
            return self.account.fallback_equity
        try:
            ib = state.ib
            summary = await ib.accountSummaryAsync()
            _acct = self._acct(state)
            for row in summary:
                if row.tag != "NetLiquidation":
                    continue
                # 多账号时只认目标账号
                if _acct and getattr(row, "account", "") not in ("", _acct):
                    continue
                val = float(row.value)
                if val > 0:
                    return val
        except Exception as e:
            LOG.warning("获取 IBKR 净值失败，用兜底 %.0f: %s", self.account.fallback_equity, e)
        return self.account.fallback_equity

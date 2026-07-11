"""风控 RiskManager R1-R8 + PDT + VIX 单测.

多数门控在非交易时间会被 R8(收盘前/周五) 全局拒绝，因此用 patch 把
now_et 冻结到「周三 11:00 ET」这个安全窗口，隔离测试单条规则。
"""

from __future__ import annotations

from datetime import datetime
from unittest.mock import patch
from zoneinfo import ZoneInfo

import numpy as np
import pytest

from src.config.settings import AccountConfig, RiskConfig
from src.risk.manager import PDT_UNLIMITED, RiskManager, SizedOrder, _parse_day_trades_remaining
from src.runtime.state import RuntimeState
from src.strategy.base import EntrySignal, Position
from tests.conftest import make_ohlcv

ET = ZoneInfo("America/New_York")
# 周三 11:00 ET — 非周五、非收盘前，绕过 R8
SAFE_TIME = datetime(2026, 7, 8, 11, 0, tzinfo=ET)


def _rm(**risk_kw) -> RiskManager:
    return RiskManager(RiskConfig(**risk_kw), AccountConfig(use_ibkr_equity=False, fallback_equity=5000.0))


def _sig(symbol="AAPL", entry=100.0, stop=93.0, score=90.0, strategy="TF", meta=None) -> EntrySignal:
    return EntrySignal(symbol=symbol, strategy=strategy, entry_price=entry, stop_price=stop, score=score, meta=meta or {})


def _state(**kw) -> RuntimeState:
    st = RuntimeState(ib=None, connected=False)
    for k, v in kw.items():
        setattr(st, k, v)
    return st


async def _gate(rm, sigs, state):
    with patch("src.risk.manager.now_et", return_value=SAFE_TIME):
        return await rm.gate(sigs, state)


# ── R1 定仓 ────────────────────────────────────────────────────────────


class TestR1Sizing:
    async def test_risk_budget_shares(self):
        # equity 5000 × 2% = 100 风险预算；每股风险 7 → 14 股 (资金上限 5000/100=50 不约束)
        rm = _rm()
        orders = await _gate(rm, [_sig(entry=100, stop=93)], _state())
        assert len(orders) == 1 and orders[0].shares == 14

    async def test_capital_cap_binds(self):
        # 极小止损距离时，资金占用上限成为约束
        # entry=100, stop=99.9 → 每股风险 0.1 → risk预算 100/0.1=1000 股
        # 但 max_position_capital=5000 → 5000/100=50 股，取 min=50
        rm = _rm(max_position_capital=5000.0)
        orders = await _gate(rm, [_sig(entry=100, stop=99.9)], _state())
        assert orders[0].shares == 50

    async def test_zero_risk_per_share_skipped(self):
        rm = _rm()
        orders = await _gate(rm, [_sig(entry=100, stop=100)], _state())
        assert orders == []

    def test_size_mult_applied(self):
        rm = _rm()
        sig = _sig(entry=100, stop=93)
        # 半仓：100×2%×0.5=50 预算 / 7 = 7 股
        assert rm._r1_shares(sig, 5000.0, 0.5) == 7


# ── R2 当日亏损熔断 ─────────────────────────────────────────────────────


class TestR2DailyLoss:
    async def test_halt_when_loss_exceeds(self):
        # R2 基于当日已实现亏损（R3-P0-1）：净值 5000，已亏 300 = 6% > 4% → 熔断
        rm = _rm(max_daily_loss_pct=0.04)
        st = _state(day_realized_pnl=-300.0)
        with patch.object(RiskManager, "_get_equity", return_value=5000.0):
            orders = await _gate(rm, [_sig()], st)
        assert orders == [] and st.risk_halted is True

    async def test_no_halt_within_limit(self):
        rm = _rm(max_daily_loss_pct=0.04)
        st = _state(day_realized_pnl=-100.0)  # 亏 2% < 4%
        with patch.object(RiskManager, "_get_equity", return_value=5000.0):
            orders = await _gate(rm, [_sig()], st)
        assert len(orders) == 1

    async def test_no_halt_when_profit(self):
        rm = _rm(max_daily_loss_pct=0.04)
        st = _state(day_realized_pnl=500.0)  # 盈利
        with patch.object(RiskManager, "_get_equity", return_value=5000.0):
            orders = await _gate(rm, [_sig()], st)
        assert len(orders) == 1

    async def test_paper_fallback_equity_halt_works(self):
        # paper 场景：净值恒为 fallback_equity，R2 仍能按已实现亏损触发（核心修复）
        from src.config.settings import AccountConfig
        rm = RiskManager(RiskConfig(max_daily_loss_pct=0.04),
                         AccountConfig(use_ibkr_equity=False, fallback_equity=5000.0))
        st = _state(day_realized_pnl=-250.0)  # 亏 5% > 4%
        orders = await _gate(rm, [_sig()], st)
        assert orders == [] and st.risk_halted is True

    # ── R5-P1-1: R2 熔断粘滞 ───
    async def test_halted_sticky_even_if_pnl_recovers(self):
        # risk_halted=True 后，即使 PnL 回升到阈值内，也拒绝入场（粘滞到跨日）
        rm = _rm(max_daily_loss_pct=0.04)
        st = _state(day_realized_pnl=-100.0, risk_halted=True)  # 亏 2% < 4%，但已熔断
        orders = await _gate(rm, [_sig()], st)
        assert orders == [] and st.risk_halted is True  # 仍熔断

    async def test_halted_sticky_when_profitable(self):
        # R5-P1-1: 熔断后已实现盈利也不解
        rm = _rm(max_daily_loss_pct=0.04)
        st = _state(day_realized_pnl=500.0, risk_halted=True)  # 盈利，但已熔断
        orders = await _gate(rm, [_sig()], st)
        assert orders == [] and st.risk_halted is True  # 仍熔断


# ── R3 持仓上限排队 ─────────────────────────────────────────────────────


class TestR3Queue:
    async def test_queue_when_full(self):
        rm = _rm(max_positions=2)
        st = _state(positions={
            "X": Position("X", "TF", 10, 100, 93, "2026-07-08"),
            "Y": Position("Y", "TF", 10, 100, 93, "2026-07-08"),
        })
        orders = await _gate(rm, [_sig(symbol="Z")], st)
        assert orders == [] and [s.symbol for s in st.pending_queue] == ["Z"]

    async def test_room_available(self):
        rm = _rm(max_positions=5)
        st = _state()
        orders = await _gate(rm, [_sig(symbol="Z")], st)
        assert len(orders) == 1 and st.pending_queue == []


# ── R5 大盘方向 ─────────────────────────────────────────────────────────


class TestR5Market:
    async def test_bearish_rejects_all(self):
        rm = _rm()
        # SPY 长期下跌：收盘在 200SMA 之下且 SMA50 向下
        spy = make_ohlcv(np.linspace(500, 300, 260))
        st = _state(spy_df=spy)
        orders = await _gate(rm, [_sig()], st)
        assert orders == []

    async def test_bullish_allows(self):
        rm = _rm()
        spy = make_ohlcv(np.linspace(300, 500, 260))
        st = _state(spy_df=spy)
        orders = await _gate(rm, [_sig()], st)
        assert len(orders) == 1

    async def test_insufficient_spy_data_not_blocking(self):
        rm = _rm()
        st = _state(spy_df=make_ohlcv(np.linspace(300, 400, 50)))  # < 200
        orders = await _gate(rm, [_sig()], st)
        assert len(orders) == 1


# ── R6 行业集中度 ───────────────────────────────────────────────────────


class TestR6Sector:
    async def test_rejects_third_in_sector(self):
        rm = _rm(max_per_sector=2)
        st = _state(sector_map={"A": "Tech", "B": "Tech", "C": "Tech"})
        sigs = [_sig(symbol=s, score=100 - i) for i, s in enumerate(["A", "B", "C"])]
        orders = await _gate(rm, sigs, st)
        assert [o.signal.symbol for o in orders] == ["A", "B"]

    async def test_counts_existing_positions(self):
        rm = _rm(max_per_sector=2)
        st = _state(
            sector_map={"A": "Tech", "B": "Tech", "C": "Tech"},
            positions={"A": Position("A", "TF", 10, 100, 93, "2026-07-08")},
        )
        # 已持 1 Tech，上限 2 → 只能再进 1
        sigs = [_sig(symbol="B", score=90), _sig(symbol="C", score=80)]
        orders = await _gate(rm, sigs, st)
        assert [o.signal.symbol for o in orders] == ["B"]

    async def test_missing_sector_not_blocked(self):
        rm = _rm(max_per_sector=2)
        st = _state(sector_map={})  # 无行业数据 → 降级放行
        sigs = [_sig(symbol=s, score=100 - i) for i, s in enumerate(["A", "B", "C"])]
        orders = await _gate(rm, sigs, st)
        assert len(orders) == 3


# ── R7 连亏降仓 ─────────────────────────────────────────────────────────


class TestR7Streak:
    def _mult_after(self, rm, streak):
        """设定 streak 后更新并返回生效乘数."""
        st = _state(streak=streak)
        rm._update_streak_multiplier(st)
        return st.r7_size_mult

    def test_no_reduction(self):
        assert self._mult_after(_rm(), 0) == 1.0
        assert self._mult_after(_rm(), 2) == 1.0  # 连胜不降

    def test_three_losses(self):
        assert self._mult_after(_rm(), -3) == 0.75

    def test_five_losses(self):
        assert self._mult_after(_rm(), -5) == 0.5

    def test_recovery_requires_two_wins(self):
        # 连亏 3 笔降到 0.75，随后连胜过程需 2 笔才恢复（迟滞）
        rm = _rm()
        st = _state(streak=-3)
        rm._update_streak_multiplier(st)
        assert st.r7_size_mult == 0.75
        # 第 1 笔盈利（streak=1）：仍不恢复
        st.streak = 1
        rm._update_streak_multiplier(st)
        assert st.r7_size_mult == 0.75
        # 第 2 笔盈利（streak=2）：恢复
        st.streak = 2
        rm._update_streak_multiplier(st)
        assert st.r7_size_mult == 1.0

    async def test_streak_reduces_shares(self):
        rm = _rm()
        st = _state(streak=-3, r7_size_mult=0.75)  # 已处于降仓态
        orders = await _gate(rm, [_sig(entry=100, stop=93)], st)
        # 100×2%×0.75=75 / 7 = 10 股
        assert orders[0].shares == 10


# ── R8 时间窗 ───────────────────────────────────────────────────────────


class TestR8TimeCutoff:
    def test_friday_after_cutoff(self):
        rm = _rm(friday_cutoff="14:00")
        fri = datetime(2026, 7, 10, 14, 30, tzinfo=ET)  # 周五 14:30
        with patch("src.risk.manager.now_et", return_value=fri):
            assert rm._time_cutoff() is True

    def test_friday_before_cutoff(self):
        rm = _rm(friday_cutoff="14:00")
        fri = datetime(2026, 7, 10, 11, 0, tzinfo=ET)
        with patch("src.risk.manager.now_et", return_value=fri):
            assert rm._time_cutoff() is False

    def test_market_close_cutoff_any_day(self):
        rm = _rm(market_close_cutoff="15:30")
        wed = datetime(2026, 7, 8, 15, 45, tzinfo=ET)  # 周三收盘前
        with patch("src.risk.manager.now_et", return_value=wed):
            assert rm._time_cutoff() is True

    async def test_cutoff_rejects_signals(self):
        rm = _rm()
        fri = datetime(2026, 7, 10, 15, 0, tzinfo=ET)
        with patch("src.risk.manager.now_et", return_value=fri):
            orders = await rm.gate([_sig()], _state())
        assert orders == []


# ── PDT 开关 ────────────────────────────────────────────────────────────


class TestPDT:
    async def test_disabled_always_allows(self):
        rm = _rm(pdt_enabled=False)
        st = _state(current_equity=3000.0)  # 低净值
        assert await rm.pdt_allows_entry(st) is True

    async def test_high_equity_exempt(self):
        rm = _rm(pdt_enabled=True, pdt_min_equity=25000.0)
        st = _state(current_equity=30000.0)
        assert await rm.pdt_allows_entry(st) is True

    async def test_no_ibkr_data_allows(self):
        # 低净值 + 无连接 → 拿不到 DTR → 放行不误伤
        rm = _rm(pdt_enabled=True)
        st = _state(current_equity=3000.0)
        assert await rm.pdt_allows_entry(st) is True

    async def test_zero_day_trades_rejects(self):
        rm = _rm(pdt_enabled=True)
        st = _state(current_equity=3000.0)
        with patch.object(RiskManager, "_day_trades_remaining", return_value=0):
            assert await rm.pdt_allows_entry(st) is False

    async def test_positive_day_trades_allows(self):
        rm = _rm(pdt_enabled=True)
        st = _state(current_equity=3000.0)
        with patch.object(RiskManager, "_day_trades_remaining", return_value=2):
            assert await rm.pdt_allows_entry(st) is True

    async def test_one_day_trade_rejects_with_today_entry(self):
        # X-P2: 已有 1 笔今日入场仓 + DTR=1 → 拒
        rm = _rm(pdt_enabled=True)
        st = _state(current_equity=3000.0, positions={
            "A": Position("A", "TF", 10, 100, 93, "2026-07-08"),
        })
        with patch("src.risk.manager.now_et", return_value=SAFE_TIME), \
             patch.object(RiskManager, "_day_trades_remaining", return_value=1):
            assert await rm.pdt_allows_entry(st) is False

    async def test_same_batch_signals_consume_dtr(self):
        # X-P2: DTR=3, 0 已入场, 但本批来了 4 个信号 → 拒
        rm = _rm(pdt_enabled=True, max_positions=5)
        st = _state(current_equity=3000.0)
        with patch.object(RiskManager, "_day_trades_remaining", return_value=3):
            assert await rm.pdt_allows_entry(st, signals_count=4) is False

    async def test_gate_blocks_when_pdt_exhausted(self):
        rm = _rm(pdt_enabled=True)
        st = _state(current_equity=3000.0)
        with patch.object(RiskManager, "_day_trades_remaining", return_value=0):
            orders = await _gate(rm, [_sig()], st)
        assert orders == []


# ── DayTradesRemaining 解析 ─────────────────────────────────────────────


class TestParseDayTrades:
    def test_plain_int(self):
        assert _parse_day_trades_remaining("3") == 3
        assert _parse_day_trades_remaining("0") == 0

    def test_tuple_format_takes_first(self):
        # IBKR 常返回 "(3,3,3,3,3)" —— 旧实现 int(float()) 会抛异常
        assert _parse_day_trades_remaining("(3,3,3,3,3)") == 3
        assert _parse_day_trades_remaining("(2, 2, 2)") == 2

    def test_negative_means_unlimited(self):
        assert _parse_day_trades_remaining("-1") == PDT_UNLIMITED
        assert _parse_day_trades_remaining("(-1,-1,-1)") == PDT_UNLIMITED

    def test_float_string(self):
        assert _parse_day_trades_remaining("3.0") == 3

    def test_none_and_empty(self):
        assert _parse_day_trades_remaining(None) is None
        assert _parse_day_trades_remaining("") is None
        assert _parse_day_trades_remaining("()") is None
        assert _parse_day_trades_remaining("garbage") is None


class TestDayTradesRemainingLive:
    """用假 IB 验证多账号过滤 + tuple 解析端到端."""

    class _Row:
        def __init__(self, tag, value, account=""):
            self.tag = tag
            self.value = value
            self.account = account

    class _IB:
        def __init__(self, rows):
            self._rows = rows

        async def accountSummaryAsync(self):
            return self._rows

    async def test_filters_account_and_parses_tuple(self):
        rm = RiskManager(RiskConfig(), AccountConfig(), account_id="U222")
        rows = [
            self._Row("DayTradesRemaining", "(0,0,0)", "U111"),   # 别的账号
            self._Row("DayTradesRemaining", "(3,3,3,3,3)", "U222"),  # 目标账号
        ]
        st = _state(connected=True, ib=self._IB(rows))
        assert await rm._day_trades_remaining(st) == 3

    async def test_paper_unlimited(self):
        rm = RiskManager(RiskConfig(), AccountConfig(), account_id="")
        rows = [self._Row("DayTradesRemaining", "-1", "DU123")]
        st = _state(connected=True, ib=self._IB(rows))
        assert await rm._day_trades_remaining(st) == PDT_UNLIMITED


# ── R4 VIX 减半滞后 ─────────────────────────────────────────────────────


class TestVIXHysteresis:
    def test_below_threshold_no_trigger(self):
        rm = _rm(vix_halve=40.0)
        st = _state(vix=35.0)
        assert rm.should_halve_positions(st) is False and st.vix_halved is False

    def test_first_breach_triggers_once(self):
        rm = _rm(vix_halve=40.0)
        st = _state(vix=42.0)
        # 突破触发（返回 True）；vix_halved 由 pipeline 在减半成交后置位
        assert rm.should_halve_positions(st) is True and st.vix_halved is False
        # 模拟 pipeline 减半成交后置位
        st.vix_halved = True
        # 已减半 → 持续高位不重复触发
        assert rm.should_halve_positions(st) is False

    def test_hysteresis_zone_holds(self):
        rm = _rm(vix_halve=40.0, vix_recovery_factor=0.9)
        st = _state(vix=42.0)
        rm.should_halve_positions(st)  # 触发
        st.vix_halved = True  # 模拟减半成交后置位
        st.vix = 38.0  # 落在 36~40 滞后区间
        assert rm.should_halve_positions(st) is False and st.vix_halved is True

    def test_recovery_below_factor(self):
        rm = _rm(vix_halve=40.0, vix_recovery_factor=0.9)
        st = _state(vix=42.0)
        rm.should_halve_positions(st)
        st.vix_halved = True  # 模拟减半成交后置位
        st.vix = 35.0  # < 40×0.9=36 → 解除
        assert rm.should_halve_positions(st) is False and st.vix_halved is False
        # 解除后可再次触发
        st.vix = 41.0
        assert rm.should_halve_positions(st) is True

    async def test_vix_reject_gate(self):
        rm = _rm(vix_reject=30.0)
        st = _state(vix=35.0)
        orders = await _gate(rm, [_sig()], st)
        assert orders == []


# ── 综合：no_retry / 已持仓排除 ─────────────────────────────────────────


class TestGateMisc:
    async def test_skips_held_symbols(self):
        rm = _rm()
        st = _state(positions={"AAPL": Position("AAPL", "TF", 10, 100, 93, "2026-07-08")})
        orders = await _gate(rm, [_sig(symbol="AAPL")], st)
        assert orders == []

    async def test_skips_no_retry_today(self):
        rm = _rm()
        st = _state(no_retry_today={"AAPL"})
        orders = await _gate(rm, [_sig(symbol="AAPL")], st)
        assert orders == []

    async def test_empty_signals(self):
        assert await _gate(_rm(), [], _state()) == []

    async def test_sets_day_start_equity(self):
        rm = _rm()
        st = _state()
        await _gate(rm, [_sig()], st)
        assert st.day_start_equity == 5000.0 and st.current_equity == 5000.0


# ── 多账号净值过滤 ──────────────────────────────────────────────────────


class _Row:
    def __init__(self, tag, value, account):
        self.tag = tag
        self.value = value
        self.account = account


class _FakeIB:
    def __init__(self, rows):
        self._rows = rows

    async def accountSummaryAsync(self):
        return self._rows


class TestMultiAccountEquity:
    async def test_filters_target_account(self):
        # 一个用户两个账号，净值不同；应取 account_id 对应的那个
        rm = RiskManager(
            RiskConfig(), AccountConfig(use_ibkr_equity=True), account_id="U222"
        )
        rows = [
            _Row("NetLiquidation", "1000000", "U111"),
            _Row("NetLiquidation", "5000", "U222"),
        ]
        st = _state(connected=True, ib=_FakeIB(rows))
        equity = await rm._get_equity(st)
        assert equity == 5000.0

    async def test_no_account_id_takes_any(self):
        # 单账号场景（account_id 空）→ 取任一非零净值
        rm = RiskManager(RiskConfig(), AccountConfig(use_ibkr_equity=True), account_id="")
        rows = [_Row("NetLiquidation", "7500", "U111")]
        st = _state(connected=True, ib=_FakeIB(rows))
        assert await rm._get_equity(st) == 7500.0

    async def test_fallback_when_disconnected(self):
        rm = RiskManager(
            RiskConfig(), AccountConfig(use_ibkr_equity=True, fallback_equity=5000.0), account_id="U222"
        )
        st = _state(connected=False, ib=None)
        assert await rm._get_equity(st) == 5000.0


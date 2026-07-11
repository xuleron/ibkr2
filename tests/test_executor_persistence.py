"""执行器纯函数 + 持仓/状态持久化 + 候选池重校验单测."""

from __future__ import annotations

import json
from unittest.mock import patch

import pytest

from src.order.executor import OrderExecutor
from src.config.settings import RiskConfig
from src.runtime.state import RuntimeState
from src.screener.candidate_pool import CandidatePool
from src.screener.filters import ScoredCandidate
from src.strategy.base import Position


def _cand(symbol, price=100.0, score=90.0, condition="A") -> ScoredCandidate:
    return ScoredCandidate(symbol=symbol, composite_score=score, condition=condition,
                           base_score=60.0, rs_score=85.0, sma50_slope=0.5,
                           rvol=1.5, last_price=price)


# ── 执行器纯函数 ────────────────────────────────────────────────────────


class TestRoundToTick:
    def test_above_one_dollar_two_decimals(self):
        assert OrderExecutor._round_to_tick(102.567) == 102.57
        assert OrderExecutor._round_to_tick(50.0) == 50.0

    def test_below_one_dollar_four_decimals(self):
        assert OrderExecutor._round_to_tick(0.12345) == 0.1235
        assert OrderExecutor._round_to_tick(0.9999) == 0.9999

    def test_boundary_at_one(self):
        assert OrderExecutor._round_to_tick(1.0) == 1.0


class TestFillPrice:
    def test_uses_avg_fill_when_available(self):
        class T:
            class orderStatus:
                avgFillPrice = 101.5
        assert OrderExecutor._fill_price(T(), 100.0) == 101.5

    def test_fallback_when_no_fill(self):
        class T:
            class orderStatus:
                avgFillPrice = 0
        assert OrderExecutor._fill_price(T(), 100.0) == 100.0


class TestDryRun:
    async def test_submit_entry_dry_run(self):
        from src.risk.manager import SizedOrder
        from src.strategy.base import EntrySignal

        ex = OrderExecutor(RiskConfig())
        st = RuntimeState(ib=None, connected=False)
        order = SizedOrder(signal=EntrySignal("AAPL", "TF", 100.0, 93.0), shares=10, adjusted_stop=93.0)
        # 无连接 → 返回 None，不抛异常
        assert await ex.submit_entry(order, st) is None

    async def test_submit_exit_dry_run(self):
        ex = OrderExecutor(RiskConfig())
        st = RuntimeState(ib=None, connected=False)
        pos = Position("AAPL", "TF", 10, 100.0, 93.0, "2026-07-08")
        ok, px = await ex.submit_exit(pos, "test", st)
        assert ok is False and px == 0.0

    # ── 同日退出门控（P2-8） ──────────────────────────────────────

    async def test_same_day_exit_rejects_when_loss_below_threshold(self):
        from datetime import datetime
        from zoneinfo import ZoneInfo

        from src.risk.manager import _parse_day_trades_remaining

        ET = ZoneInfo("America/New_York")
        today_str = "2026-07-08"
        safe = datetime(2026, 7, 8, 11, 0, tzinfo=ET)
        ex = OrderExecutor(RiskConfig(same_day_exit_loss_pct=0.04))
        st = RuntimeState(ib=object(), connected=True)
        pos = Position("AAPL", "TF", 10, 100.0, 93.0, today_str)
        # 实时价 101 → 亏损 -1% < 4% → 拒
        with patch("src.order.executor.now_et", return_value=safe):
            ok, _ = await ex.submit_exit(pos, "test", st, live_price=101.0)
        assert ok is False

    async def test_same_day_exit_rejects_when_dtr_zero(self):
        from datetime import datetime
        from zoneinfo import ZoneInfo

        ET = ZoneInfo("America/New_York")
        today_str = "2026-07-08"
        safe = datetime(2026, 7, 8, 11, 0, tzinfo=ET)
        ex = OrderExecutor(RiskConfig(same_day_exit_loss_pct=0.04))
        st = RuntimeState(ib=object(), connected=True)
        pos = Position("AAPL", "TF", 10, 100.0, 93.0, today_str)
        with patch("src.order.executor.now_et", return_value=safe), \
             patch.object(OrderExecutor, "_day_trades_remaining", return_value=0):
            ok, _ = await ex.submit_exit(pos, "test", st, live_price=95.0)
        assert ok is False  # DTR=0 拒绝，门控返回前即 halt

    async def test_same_day_exit_skipped_without_live_price(self):
        # /flatten /close 不传 live_price → 跳过门控 → dry-run 守卫返回 False
        ex = OrderExecutor(RiskConfig())
        st = RuntimeState(ib=None, connected=False)
        pos = Position("AAPL", "TF", 10, 100.0, 93.0, "2026-07-08")
        ok, _ = await ex.submit_exit(pos, "test", st)  # 不传 live_price
        assert ok is False  # dry-run 守卫，非门控拒绝

    async def test_same_day_exit_skipped_for_old_entry(self):
        ex = OrderExecutor(RiskConfig())
        st = RuntimeState(ib=None, connected=False)
        # entry_date 是昨天 → 不触发门控
        pos = Position("AAPL", "TF", 10, 100.0, 93.0, "2026-07-07")
        ok, _ = await ex.submit_exit(pos, "test", st, live_price=101.0)
        assert ok is False  # dry-run 守卫

    async def test_sync_positions_no_connection_noop(self):
        ex = OrderExecutor(RiskConfig())
        st = RuntimeState(ib=None, connected=False)
        st.positions = {"AAPL": Position("AAPL", "TF", 10, 100.0, 93.0, "2026-07-08")}
        await ex.sync_positions(st)  # 不应改动或抛异常
        assert "AAPL" in st.positions


class TestMultiAccount:
    async def test_sync_positions_filters_by_account(self):
        # 一个用户多账号：只同步目标账号的持仓
        ex = OrderExecutor(RiskConfig(), account_id="U222")

        class _P:
            def __init__(self, sym, qty, account):
                self.contract = type("C", (), {"symbol": sym})()
                self.position = qty
                self.account = account

        class _IB:
            async def reqPositionsAsync(self):
                return [_P("AAPL", 10, "U111"), _P("MSFT", 5, "U222")]

        st = RuntimeState(ib=_IB(), connected=True)
        st.positions = {
            "AAPL": Position("AAPL", "TF", 10, 100.0, 93.0, "2026-07-08"),
            "MSFT": Position("MSFT", "TF", 5, 200.0, 186.0, "2026-07-08"),
        }
        await ex.sync_positions(st)
        # U111 的 AAPL 不属于本账号 → 本地 AAPL 被移除；MSFT(U222) 保留
        assert "AAPL" not in st.positions and "MSFT" in st.positions

    def test_account_id_defaults_empty(self):
        assert OrderExecutor(RiskConfig()).account_id == ""

    async def test_fetch_ib_positions_filters_and_maps(self):
        # 查真实持仓：按账号过滤 + 提取 symbol/qty(float)/avg_cost/现价，过滤 0 仓
        ex = OrderExecutor(RiskConfig(), account_id="U222")

        class _P:
            def __init__(self, sym, qty, account, avg):
                self.contract = type("C", (), {"symbol": sym})()
                self.position = qty
                self.account = account
                self.avgCost = avg

        class _PF:
            def __init__(self, sym, px):
                self.contract = type("C", (), {"symbol": sym})()
                self.marketPrice = px

        class _IB:
            async def reqPositionsAsync(self):
                return [
                    _P("AAPL", 10, "U111", 150.0),   # 别的账号
                    _P("MSFT", 5.5, "U222", 200.0),  # 目标账号（碎股）
                    _P("ZERO", 0, "U222", 0.0),      # 0 仓过滤
                ]

            def portfolio(self):
                return [_PF("MSFT", 210.0)]

        st = RuntimeState(ib=_IB(), connected=True)
        rows = await ex.fetch_ib_positions(st)
        assert rows == [{"symbol": "MSFT", "qty": 5.5, "avg_cost": 200.0, "market_price": 210.0}]

    async def test_fetch_ib_positions_no_portfolio_price(self):
        # portfolio() 不可用时 market_price=None，不抛异常
        ex = OrderExecutor(RiskConfig())

        class _P:
            def __init__(self, sym, qty, avg):
                self.contract = type("C", (), {"symbol": sym})()
                self.position = qty
                self.account = ""
                self.avgCost = avg

        class _IB:
            async def reqPositionsAsync(self):
                return [_P("DNTH", 7, 98.14)]
            # 无 portfolio 方法 → 内部 try/except 兜底

        st = RuntimeState(ib=_IB(), connected=True)
        rows = await ex.fetch_ib_positions(st)
        assert rows == [{"symbol": "DNTH", "qty": 7.0, "avg_cost": 98.14, "market_price": None}]

    async def test_fetch_ib_positions_snapshot_fallback(self, monkeypatch):
        # portfolio 无现价时，用行情快照补齐（休市/frozen 场景）
        import asyncio as _aio
        ex = OrderExecutor(RiskConfig())

        class _P:
            def __init__(self, sym, qty, avg):
                self.contract = type("C", (), {"symbol": sym})()
                self.position = qty
                self.account = ""
                self.avgCost = avg

        class _Ticker:
            def marketPrice(self):
                return 102.30

        class _IB:
            async def reqPositionsAsync(self):
                return [_P("DNTH", 7, 98.14)]

            def portfolio(self):
                return []  # 无现价

            def reqMktData(self, contract, *a, **k):
                return _Ticker()

            def cancelMktData(self, contract):
                pass

        async def _fast_sleep(*a, **k):
            return None
        monkeypatch.setattr(_aio, "sleep", _fast_sleep)

        st = RuntimeState(ib=_IB(), connected=True)
        rows = await ex.fetch_ib_positions(st)
        assert rows[0]["market_price"] == 102.30  # 快照补齐

    async def test_fetch_ib_positions_no_connection(self):
        ex = OrderExecutor(RiskConfig())
        assert await ex.fetch_ib_positions(RuntimeState(ib=None, connected=False)) == []


# ── 持仓 / 状态持久化 ───────────────────────────────────────────────────


class TestPositionPersistence:
    def test_roundtrip(self, tmp_path):
        path = tmp_path / "positions.json"
        st = RuntimeState()
        st.trading_day = "2026-07-08"
        st.day_start_equity = 5000.0
        st.day_realized_pnl = -150.0
        st.streak = -2
        st.risk_halted = True
        st.positions = {
            "AAPL": Position("AAPL", "TF", 14, 100.0, 93.0, "2026-07-08",
                             high_water_mark=105.0, r_unit=7.0, scaled_out=True),
        }
        st.save_positions(path)

        st2 = RuntimeState()
        st2.load_positions(path)
        assert st2.trading_day == "2026-07-08"
        assert st2.day_start_equity == 5000.0
        assert st2.day_realized_pnl == -150.0
        assert st2.streak == -2
        assert st2.risk_halted is True
        p = st2.positions["AAPL"]
        assert p.shares == 14 and p.stop_price == 93.0 and p.scaled_out is True
        assert p.high_water_mark == 105.0 and p.r_unit == 7.0

    def test_load_missing_file_noop(self, tmp_path):
        st = RuntimeState()
        st.load_positions(tmp_path / "nonexistent.json")
        assert st.positions == {}

    def test_load_corrupt_file_graceful(self, tmp_path):
        path = tmp_path / "bad.json"
        path.write_text("{not valid json", encoding="utf-8")
        st = RuntimeState()
        st.load_positions(path)  # 不应抛异常
        assert st.positions == {}

    def test_position_to_from_dict(self):
        p = Position("MSFT", "ED", 5, 200.0, 190.0, "2026-07-08", meta={"gap_pct": 0.03})
        d = p.to_dict()
        p2 = Position.from_dict(d)
        assert p2.symbol == "MSFT" and p2.meta["gap_pct"] == 0.03

    def test_extended_state_roundtrip(self, tmp_path):
        # 持久化：pending_queue / no_retry_today / vix_halved / r7_size_mult
        # + universe / earnings_today / pre_market_done_date / earnings_calendar（R2-P1-10）
        from datetime import date

        from src.strategy.base import EntrySignal

        path = tmp_path / "positions.json"
        st = RuntimeState()
        st.no_retry_today = {"TSLA", "NVDA"}
        st.vix_halved = True
        st.r7_size_mult = 0.75
        st.pending_queue = [EntrySignal("AMD", "TF", 100.0, 93.0, score=88.0)]
        st.universe = ["AAPL", "MSFT"]
        st.earnings_today = ["AAPL"]
        st.pre_market_done_date = "2026-07-10"
        st.earnings_calendar = {"AAPL": date(2026, 7, 9)}
        st.save_positions(path)

        st2 = RuntimeState()
        st2.load_positions(path)
        assert st2.no_retry_today == {"TSLA", "NVDA"}
        assert st2.vix_halved is True
        assert st2.r7_size_mult == 0.75
        assert len(st2.pending_queue) == 1 and st2.pending_queue[0].symbol == "AMD"
        assert st2.universe == ["AAPL", "MSFT"]
        assert st2.earnings_today == ["AAPL"]
        assert st2.pre_market_done_date == "2026-07-10"
        assert st2.earnings_calendar == {"AAPL": date(2026, 7, 9)}

    def test_entry_signal_to_from_dict(self):
        from src.strategy.base import EntrySignal

        s = EntrySignal("AAPL", "ED", 100.0, 95.0, reason="gap", score=3.0, meta={"gap_dir": "UP"})
        s2 = EntrySignal.from_dict(s.to_dict())
        assert s2.symbol == "AAPL" and s2.meta["gap_dir"] == "UP" and s2.score == 3.0


# ── 候选池 ──────────────────────────────────────────────────────────────


class TestCandidatePool:
    def test_update_and_rank(self):
        pool = CandidatePool()
        pool.update([_cand("A", score=70), _cand("B", score=95), _cand("C", score=80)])
        ranked = pool.ranked()
        assert [c.symbol for c in ranked] == ["B", "C", "A"]

    def test_update_keeps_higher_score(self):
        pool = CandidatePool()
        pool.update([_cand("A", score=70)])
        pool.update([_cand("A", score=90)])
        assert pool.get("A").composite_score == 90

    def test_revalidate_removes_below_sma50(self):
        pool = CandidatePool()
        pool.update([_cand("A", price=100)])
        # 价格 90 < SMA50(100)×0.98=98 → 移除
        result = pool.revalidate({"A": 90.0}, sma50_values={"A": 100.0})
        assert "A" in result["removed"] and "A" not in pool.candidates

    def test_revalidate_moves_to_watchlist_on_spike(self):
        pool = CandidatePool()
        pool.update([_cand("X", price=100, condition="B")])  # 非突破首日
        # 昨收 100，现价 107 → 涨 7% > 6% → 观察列表
        result = pool.revalidate({"X": 107.0}, previous_close={"X": 100.0})
        assert "X" in result["moved_to_watchlist"]
        assert "X" not in pool.candidates and "X" in pool.watchlist

    def test_breakout_first_day_exempt_from_watchlist(self):
        # 条件A(突破首日)涨超6%不移观察列表（R2-P2-11）
        pool = CandidatePool()
        pool.update([_cand("BRK", price=100, condition="A")])
        result = pool.revalidate({"BRK": 108.0}, previous_close={"BRK": 100.0})
        assert "BRK" not in result["moved_to_watchlist"]
        assert "BRK" in pool.candidates

    def test_watchlist_restore_on_pullback(self):
        # 涨幅回落后从观察列表回迁候选池（R2-P2-12）
        pool = CandidatePool()
        pool.update([_cand("X", price=100, condition="B")])
        pool.revalidate({"X": 108.0}, previous_close={"X": 100.0})  # 先进观察列表
        assert "X" in pool.watchlist
        result = pool.revalidate({"X": 103.0}, previous_close={"X": 100.0})  # 涨幅回落到3%
        assert "X" in result["restored"] and "X" in pool.candidates and "X" not in pool.watchlist

    def test_revalidate_keeps_healthy(self):
        pool = CandidatePool()
        pool.update([_cand("A", price=100)])
        result = pool.revalidate({"A": 102.0}, sma50_values={"A": 100.0}, previous_close={"A": 100.0})
        assert result["removed"] == [] and result["moved_to_watchlist"] == []
        assert "A" in pool.candidates

    def test_snapshot_roundtrip(self, tmp_path):
        pool = CandidatePool()
        pool.update([_cand("A", score=90), _cand("B", score=80)])
        path = tmp_path / "pool.json"
        pool.save(path)
        loaded = CandidatePool.load(path)
        assert loaded is not None
        assert set(loaded.candidates.keys()) == {"A", "B"}

    def test_load_missing_returns_none(self, tmp_path):
        assert CandidatePool.load(tmp_path / "none.json") is None

    def test_stats(self):
        pool = CandidatePool()
        pool.update([_cand("A", score=90), _cand("B", score=80)])
        s = pool.stats()
        assert s["total"] == 2 and s["score_max"] == 90 and s["score_min"] == 80

"""管线纯编排逻辑单测 — streak 结算 / 排队放行 / 持有天数.

pipeline 传递依赖 ib_async；这里注入最小 stub 使模块可导入，
仅测试不依赖真实 IBKR 的纯逻辑方法。
"""

from __future__ import annotations

import sys
import types

# ── ib_async 最小 stub（必须在导入 pipeline 之前）──────────────────────
if "ib_async" not in sys.modules:
    stub = types.ModuleType("ib_async")
    for name in ("IB", "Stock", "Index", "LimitOrder", "MarketOrder", "util"):
        setattr(stub, name, type(name, (), {}))
    sys.modules["ib_async"] = stub

import pytest

from src.runtime.state import RuntimeState
from src.strategy.base import Position


class _MiniPipeline:
    """借用真实 TradingPipeline 的方法，但不跑 __init__（避免组装真实组件）."""

    @staticmethod
    def make():
        from src.runtime.pipeline import TradingPipeline
        from src.config.settings import AccountConfig, RiskConfig
        from src.risk.manager import RiskManager

        obj = TradingPipeline.__new__(TradingPipeline)
        obj.state = RuntimeState()
        obj.notifier = None
        obj.risk = RiskManager(RiskConfig(), AccountConfig())
        return obj


def _pos(symbol="AAPL", entry=100.0, shares=10, strategy="TF") -> Position:
    return Position(symbol, strategy, shares, entry, entry * 0.93, "2026-07-08")


# ── streak 结算 (R7 输入) ───────────────────────────────────────────────


class TestSettleStreak:
    def test_win_from_zero(self):
        p = _MiniPipeline.make()
        p.state.streak = 0
        p._settle_closed(_pos(entry=100.0), exit_price=110.0)
        assert p.state.streak == 1

    def test_consecutive_wins_accumulate(self):
        p = _MiniPipeline.make()
        p.state.streak = 2
        p._settle_closed(_pos(entry=100.0), exit_price=110.0)
        assert p.state.streak == 3

    def test_loss_from_zero(self):
        p = _MiniPipeline.make()
        p.state.streak = 0
        p._settle_closed(_pos(entry=100.0), exit_price=90.0)
        assert p.state.streak == -1

    def test_consecutive_losses_accumulate(self):
        p = _MiniPipeline.make()
        p.state.streak = -2
        p._settle_closed(_pos(entry=100.0), exit_price=90.0)
        assert p.state.streak == -3

    def test_win_breaks_losing_streak(self):
        # 关键：连亏中来一笔盈利，streak 应重置为 +1 而非继续累加
        p = _MiniPipeline.make()
        p.state.streak = -4
        p._settle_closed(_pos(entry=100.0), exit_price=110.0)
        assert p.state.streak == 1

    def test_loss_breaks_winning_streak(self):
        p = _MiniPipeline.make()
        p.state.streak = 3
        p._settle_closed(_pos(entry=100.0), exit_price=90.0)
        assert p.state.streak == -1


# ── 持有交易日数 (ED T+N 输入) ─────────────────────────────────────────


class TestTradingDaysHeld:
    def test_returns_dict_for_positions(self, monkeypatch):
        from src.runtime import pipeline as pl
        from src.runtime import clock

        # 冻结交易日历，避免依赖真实 pandas_market_calendars
        import datetime as _dt

        recent = [
            _dt.date(2026, 7, 6),
            _dt.date(2026, 7, 7),
            _dt.date(2026, 7, 8),
            _dt.date(2026, 7, 9),
        ]
        # _trading_days_held 内部 from src.runtime.clock import get_last_n_trading_days
        monkeypatch.setattr(clock, "get_last_n_trading_days", lambda n: recent)

        class _FakeNow:
            @staticmethod
            def strftime(fmt):
                return "2026-07-09"

        # now_et 在 pipeline 模块级导入
        monkeypatch.setattr(pl, "now_et", lambda: _FakeNow())

        p = _MiniPipeline.make()
        p.state.positions = {"AAPL": _pos(strategy="ED")}
        p.state.positions["AAPL"].entry_date = "2026-07-07"
        held = p._trading_days_held()
        # 7/7 入场，今日 7/9 → 相隔 2 个交易日
        assert held["AAPL"] == 2


# ── 排队放行引用正确性 ──────────────────────────────────────────────────


class TestDrainQueueRef:
    async def test_no_room_keeps_queue(self):
        # 验证 self.risk.risk.max_positions 引用链正确（曾担心是 bug）
        from src.config.settings import AccountConfig, RiskConfig
        from src.risk.manager import RiskManager
        from src.strategy.base import EntrySignal

        p = _MiniPipeline.make()
        p.risk = RiskManager(RiskConfig(max_positions=2), AccountConfig())
        p.state.positions = {"X": _pos("X"), "Y": _pos("Y")}  # 已满
        p.state.pending_queue = [EntrySignal("Z", "TF", 100.0, 93.0)]

        await p._drain_pending_queue({})
        # 满仓 → 队列保持不变，且不抛 AttributeError
        assert len(p.state.pending_queue) == 1

    async def test_global_reject_does_not_lose_signals(self):
        # 修复 P1-4：全局拒绝(如 R2 熔断)时排队信号不应丢失
        from datetime import datetime
        from unittest.mock import patch
        from zoneinfo import ZoneInfo
        from src.config.settings import AccountConfig, RiskConfig
        from src.risk.manager import RiskManager
        from src.strategy.base import EntrySignal

        p = _MiniPipeline.make()
        p.risk = RiskManager(RiskConfig(max_positions=5, max_daily_loss_pct=0.04),
                             AccountConfig(use_ibkr_equity=False, fallback_equity=5000.0))
        p.executor = None  # 不应走到下单（gate 因 R2 熔断返回空）
        # 制造 R2 熔断：当日已实现亏损 6%（净值 5000，亏 300）
        p.state.day_realized_pnl = -300.0
        p.state.pending_queue = [EntrySignal("Z", "TF", 100.0, 93.0)]

        safe_time = datetime(2026, 7, 8, 11, 0, tzinfo=ZoneInfo("America/New_York"))
        with patch("src.risk.manager.now_et", return_value=safe_time):
            await p._drain_pending_queue({})
        # 熔断导致 gate 返回空，但信号必须回补到队列，不丢
        assert [s.symbol for s in p.state.pending_queue] == ["Z"]


# ── ED 快照价源：校验末根是否今日（R3-P0-2）────────────────────────────

class TestEdSnapshotBarDate:
    def _pipe_with_cache(self, df):
        from src.runtime.pipeline import TradingPipeline

        obj = TradingPipeline.__new__(TradingPipeline)
        obj.state = RuntimeState()
        obj.state.earnings_calendar = {}
        obj.state.trading_day = "2026-07-08"

        class _Cache:
            async def get_bars(self, sym, lookback_days=5):
                return df
        obj.cache = _Cache()
        return obj

    async def test_today_bar_uses_iloc_minus2(self, monkeypatch):
        import pandas as pd
        from src.runtime import pipeline as pl

        # 末根为今日 → 昨收=[-2].close=100, 今开=[-1].open=110
        import datetime as _dt
        today = _dt.date(2026, 7, 8)
        monkeypatch.setattr(pl, "now_et", lambda: _dt.datetime(2026, 7, 8, 10, 30))
        idx = pd.to_datetime([_dt.date(2026, 7, 7), today])
        df = pd.DataFrame({"open": [98, 110], "close": [100, 112]}, index=idx)
        p = self._pipe_with_cache(df)
        snaps = await p._build_ed_snapshots(["AAPL"], {"AAPL": 112.0})
        assert snaps["AAPL"].prev_close == 100.0 and snaps["AAPL"].today_open == 110.0

    async def test_no_today_bar_uses_last_close_and_live(self, monkeypatch):
        import pandas as pd
        from src.runtime import pipeline as pl

        # 末根为昨天 → 昨收=[-1].close=112，今开用实时价
        import datetime as _dt
        monkeypatch.setattr(pl, "now_et", lambda: _dt.datetime(2026, 7, 8, 10, 30))
        idx = pd.to_datetime([_dt.date(2026, 7, 6), _dt.date(2026, 7, 7)])
        df = pd.DataFrame({"open": [98, 108], "close": [100, 112]}, index=idx)
        p = self._pipe_with_cache(df)
        snaps = await p._build_ed_snapshots(["AAPL"], {"AAPL": 115.0})
        assert snaps["AAPL"].prev_close == 112.0 and snaps["AAPL"].today_open == 115.0

    async def test_no_today_bar_no_live_skipped(self, monkeypatch):
        import pandas as pd
        from src.runtime import pipeline as pl

        # 末根非今日且无实时价 → 跳过（不造假跳空）
        import datetime as _dt
        monkeypatch.setattr(pl, "now_et", lambda: _dt.datetime(2026, 7, 8, 10, 30))
        idx = pd.to_datetime([_dt.date(2026, 7, 6), _dt.date(2026, 7, 7)])
        df = pd.DataFrame({"open": [98, 108], "close": [100, 112]}, index=idx)
        p = self._pipe_with_cache(df)
        snaps = await p._build_ed_snapshots(["AAPL"], {})  # 无实时价
        assert "AAPL" not in snaps


# ── Pipeline 方法测试（批次 5） ──────────────────────────────────────────


class TestOpenPosition:
    async def test_stores_position(self):
        from src.risk.manager import SizedOrder
        from src.strategy.base import EntrySignal, Position

        p = _MiniPipeline.make()
        p.ed = type("_ed", (), {"stats": type("_s", (), {"record_entry": lambda self, **kw: None})()})()

        class _Ex:
            async def submit_entry(self, order, state):
                return Position("AAPL", "TF", 10, 100.0, 93.0, "2026-07-08")
        p.executor = _Ex()

        order = SizedOrder(signal=EntrySignal("AAPL", "TF", 100.0, 93.0), shares=10, adjusted_stop=93.0)
        pos = await p._open_position(order)
        assert pos is not None and p.state.positions["AAPL"] is pos
        assert pos.shares == 10 and pos.stop_price == 93.0

    async def test_returns_none_on_failure(self):
        from src.risk.manager import SizedOrder
        from src.strategy.base import EntrySignal

        p = _MiniPipeline.make()
        p.ed = type("_ed", (), {"stats": type("_s", (), {"record_entry": lambda self, **kw: None})()})()
        p.ed = type("_ed", (), {"stats": type("_s", (), {"record_entry": lambda self, **kw: None})()})()

        class _Ex:
            async def submit_entry(self, order, state):
                return None
        p.executor = _Ex()

        order = SizedOrder(signal=EntrySignal("AAPL", "TF", 100.0, 93.0), shares=10, adjusted_stop=93.0)
        assert await p._open_position(order) is None
        assert "AAPL" not in p.state.positions


class TestEvaluateAndExecute:
    async def test_paused_skips_evaluation(self):
        p = _MiniPipeline.make()
        p.state.paused = True

        class _Tf:
            async def evaluate(self, pool, held, live_prices=None):
                raise AssertionError("不应在暂停时调用")
        p.tf = _Tf()
        p.ed = type("_ed", (), {"evaluate": lambda self, snaps, held, earnings: []})()

        await p._evaluate_and_execute({}, True)

    async def test_no_signals_returns_early(self):
        p = _MiniPipeline.make()

        class _Tf:
            async def evaluate(self, pool, held, live_prices=None):
                return []
        p.tf = _Tf()
        p.ed = type("_ed", (), {"evaluate": lambda self, snaps, held, earnings: []})()

        await p._evaluate_and_execute({}, True)  # 不应抛异常


class TestRescan:
    async def test_no_universe_returns_early(self):
        p = _MiniPipeline.make()
        p.state.universe = []
        await p._rescan()  # 不应抛异常

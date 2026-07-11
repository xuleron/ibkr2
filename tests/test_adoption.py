"""持仓接管 + 幽灵平仓修复单测.

pipeline 传递依赖 ib_async；注入最小 stub 使模块可导入。
"""

from __future__ import annotations

import sys
import types

if "ib_async" not in sys.modules:
    stub = types.ModuleType("ib_async")
    for name in ("IB", "Stock", "Index", "LimitOrder", "MarketOrder", "util"):
        setattr(stub, name, type(name, (), {}))
    sys.modules["ib_async"] = stub

import numpy as np
import pytest

from src.config.settings import AccountConfig, RiskConfig
from src.risk.manager import RiskManager
from src.runtime.state import RuntimeState
from src.strategy.base import ExitDecision, Position
from src.strategy.trend_follow import TrendFollowParams, TrendFollowStrategy
from tests.conftest import FakeCache, make_ohlcv


class _FakeExecutor:
    """可控的 executor 替身."""

    def __init__(self, ib_positions=None, exit_ok=True):
        self._ib_positions = ib_positions or []
        self.exit_ok = exit_ok
        self.exit_calls = []

    async def fetch_ib_positions(self, state):
        return list(self._ib_positions)

    async def submit_exit(self, pos, reason, state, exit_shares=None, **kwargs):
        self.exit_calls.append(pos.symbol)
        return (self.exit_ok, 100.0 if self.exit_ok else 0.0)


def _pipeline(*, executor, positions=None, excluded=frozenset(), connected=True, adopt=True):
    from src.runtime.pipeline import TradingPipeline

    obj = TradingPipeline.__new__(TradingPipeline)
    obj.state = RuntimeState(ib=object() if connected else None, connected=connected)
    obj.state.positions = positions or {}
    obj.state.excluded_symbols = excluded
    obj.notifier = None
    obj.executor = executor
    obj.risk = RiskManager(RiskConfig(), AccountConfig())

    class _S:
        class risk:
            adopt_untracked_positions = adopt
            adopt_stop_loss_pct = 0.07

        class notify:
            notify_system = True

    obj.settings = _S()
    obj.positions_path = None
    # 覆盖会写盘/发通知/取实时价/连接的方法
    obj.state.save_positions = lambda p: None

    async def _ensure():
        return None
    obj._ensure_connected = _ensure
    return obj


# ── 幽灵平仓修复 ────────────────────────────────────────────────────────


class TestGhostLiquidation:
    async def _tf(self, stop_hit=True):
        # 构造会触发止损的 TF 持仓
        df = make_ohlcv(np.linspace(100, 120, 60))
        tf = TrendFollowStrategy(TrendFollowParams(), FakeCache(default=df))
        return tf

    async def test_disconnected_does_not_clear_position(self, monkeypatch):
        # 断连时触发止损 → submit_exit 返回 False → 持仓不被清、不结算
        ex = _FakeExecutor(exit_ok=False)  # 未成交
        pos = Position("AAPL", "TF", 10, 120.0, 119.0, "2026-07-08", high_water_mark=120, r_unit=1.0)
        p = _pipeline(executor=ex, positions={"AAPL": pos}, connected=False)
        p.tf = await self._tf()

        # ED 桩
        class _ED:
            async def check_exits(self, positions, live_prices, held):
                return []
        p.ed = _ED()
        p._trading_days_held = lambda: {}
        p._drain_pending_queue = lambda lp: _noop()

        streak_before = p.state.streak
        await p._process_exits({"AAPL": 115.0})  # 现价跌破止损
        # 幽灵平仓修复：断连时持仓保留，不结算
        assert "AAPL" in p.state.positions
        assert p.state.streak == streak_before

    async def test_filled_exit_clears_position(self, monkeypatch):
        ex = _FakeExecutor(exit_ok=True)  # 成交
        pos = Position("AAPL", "TF", 10, 120.0, 119.0, "2026-07-08", high_water_mark=120, r_unit=1.0)
        p = _pipeline(executor=ex, positions={"AAPL": pos}, connected=True)
        p.tf = await self._tf()

        class _ED:
            async def check_exits(self, positions, live_prices, held):
                return []
        p.ed = _ED()
        p._trading_days_held = lambda: {}

        async def _drain(lp):
            return None
        p._drain_pending_queue = _drain

        await p._process_exits({"AAPL": 115.0})
        # 成交 → 正常清仓
        assert "AAPL" not in p.state.positions


async def _noop():
    return None


# ── 持仓接管 ────────────────────────────────────────────────────────────


class TestAdoption:
    async def _run_adopt(self, p, prices):
        async def _lp(symbols):
            return prices
        p._get_live_prices = _lp
        await p._adopt_untracked_positions()

    async def test_adopts_regular_position(self):
        ex = _FakeExecutor(ib_positions=[{"symbol": "DNTH", "qty": 7, "avg_cost": 98.14}])
        p = _pipeline(executor=ex)
        await self._run_adopt(p, {"DNTH": 100.0})
        assert "DNTH" in p.state.positions
        pos = p.state.positions["DNTH"]
        assert pos.strategy == "ADOPTED" and pos.shares == 7
        assert pos.entry_price == 98.14  # 记录真实成本
        assert pos.stop_price == pytest.approx(100.0 * 0.93, rel=1e-3)  # 当前价 -7%

    async def test_skips_excluded_etf(self):
        ex = _FakeExecutor(ib_positions=[{"symbol": "QQQM", "qty": 3, "avg_cost": 293.56}])
        p = _pipeline(executor=ex, excluded=frozenset({"QQQM"}))
        await self._run_adopt(p, {"QQQM": 295.0})
        assert "QQQM" not in p.state.positions  # ETF 不接管

    async def test_skips_already_managed(self):
        existing = Position("AAPL", "TF", 10, 100.0, 93.0, "2026-07-08")
        ex = _FakeExecutor(ib_positions=[{"symbol": "AAPL", "qty": 10, "avg_cost": 100.0}])
        p = _pipeline(executor=ex, positions={"AAPL": existing})
        await self._run_adopt(p, {"AAPL": 110.0})
        # 不覆盖已管理仓（止损仍是原来的 93，不被改成 110×0.93）
        assert p.state.positions["AAPL"].stop_price == 93.0
        assert p.state.positions["AAPL"].strategy == "TF"

    async def test_disabled_switch(self):
        ex = _FakeExecutor(ib_positions=[{"symbol": "DNTH", "qty": 7, "avg_cost": 98.14}])
        p = _pipeline(executor=ex, adopt=False)
        await self._run_adopt(p, {"DNTH": 100.0})
        assert p.state.positions == {}

    async def test_no_ib_positions_noop(self):
        ex = _FakeExecutor(ib_positions=[])
        p = _pipeline(executor=ex)
        await self._run_adopt(p, {})
        assert p.state.positions == {}

    async def test_mixed_batch(self):
        # DNTH/ROKU 接管、QQQM 排除跳过
        ex = _FakeExecutor(ib_positions=[
            {"symbol": "DNTH", "qty": 7, "avg_cost": 98.14},
            {"symbol": "ROKU", "qty": 6, "avg_cost": 141.45},
            {"symbol": "QQQM", "qty": 3, "avg_cost": 293.56},
        ])
        p = _pipeline(executor=ex, excluded=frozenset({"QQQM"}))
        await self._run_adopt(p, {"DNTH": 100.0, "ROKU": 145.0, "QQQM": 295.0})
        assert set(p.state.positions) == {"DNTH", "ROKU"}
        assert all(pos.strategy == "ADOPTED" for pos in p.state.positions.values())


class TestAdoptedExit:
    async def test_adopted_stop_loss_triggers(self):
        df = make_ohlcv(np.linspace(100, 120, 60))
        tf = TrendFollowStrategy(TrendFollowParams(), FakeCache(default=df))
        pos = Position("DNTH", "ADOPTED", 7, 98.14, 93.0, "2026-07-08", high_water_mark=100, r_unit=7.0)
        decisions = await tf.check_exits({"DNTH": pos}, {"DNTH": 90.0})  # 跌破止损 93
        assert len(decisions) == 1 and decisions[0].kind == "FULL" and "止损" in decisions[0].reason

    async def test_adopted_processed_by_check_exits(self):
        df = make_ohlcv(np.linspace(100, 120, 60))
        tf = TrendFollowStrategy(TrendFollowParams(), FakeCache(default=df))
        # ADOPTED 与 TF 都处理，ED 不处理
        positions = {
            "DNTH": Position("DNTH", "ADOPTED", 7, 98.14, 93.0, "2026-07-08", high_water_mark=100, r_unit=7.0),
            "MSFT": Position("MSFT", "ED", 5, 200.0, 190.0, "2026-07-08"),
        }
        decisions = await tf.check_exits(positions, {"DNTH": 90.0, "MSFT": 180.0})
        assert all(d.position.symbol == "DNTH" for d in decisions)

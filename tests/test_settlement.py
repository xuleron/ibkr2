"""退出状态机一致性单测（round2 批1）：成交价结算 / sync删仓结算 / 手动平仓结算 / vix_halved 时机."""

from __future__ import annotations

import sys
import types

if "ib_async" not in sys.modules:
    stub = types.ModuleType("ib_async")
    for name in ("IB", "Stock", "Index", "LimitOrder", "MarketOrder", "util"):
        setattr(stub, name, type(name, (), {}))
    sys.modules["ib_async"] = stub

import pytest

from src.config.settings import AccountConfig, NotifyConfig, RiskConfig
from src.risk.manager import RiskManager
from src.runtime.state import RuntimeState
from src.strategy.base import Position


def _pos(symbol="AAPL", entry=100.0, shares=10, strategy="TF") -> Position:
    return Position(symbol, strategy, shares, entry, entry * 0.93, "2026-07-08")


class _Cache:
    def __init__(self, closes=None):
        self._closes = closes or {}

    async def get_bars(self, symbol, lookback_days=365):
        import pandas as pd
        px = self._closes.get(symbol)
        if px is None:
            return None
        return pd.DataFrame({"close": [px]})


def _mini(*, positions=None, sync_vanished=None, cache=None):
    """构造裸 pipeline（不跑 __init__），注入所需依赖."""
    from src.runtime.pipeline import TradingPipeline

    obj = TradingPipeline.__new__(TradingPipeline)
    obj.state = RuntimeState()
    obj.state.positions = positions or {}
    obj.notifier = None
    obj.risk = RiskManager(RiskConfig(), AccountConfig())
    obj.cache = cache or _Cache()
    obj.positions_path = None
    obj.state.save_positions = lambda p: None

    class _ED:
        class stats:
            calls = []

            @classmethod
            def record_exit(cls, *a, **k):
                cls.calls.append((a, k))
    obj.ed = _ED()

    class _Ex:
        def __init__(self):
            self.exit_calls = []
            self._vanished = sync_vanished or []

        async def submit_exit(self, pos, reason, state, exit_shares=None, **kwargs):
            self.exit_calls.append(pos.symbol)
            return (True, 105.0)  # 成交价 105

        async def sync_positions(self, state):
            for p in self._vanished:
                state.positions.pop(p.symbol, None)
            return list(self._vanished)
    obj.executor = _Ex()
    return obj


class TestSettleWithFillPrice:
    def test_settle_uses_given_price(self):
        p = _mini()
        pos = _pos(entry=100.0, shares=10)
        p._settle_closed(pos, 110.0)  # +10/share
        assert p.state.streak == 1  # 盈利 → 连胜+1

    def test_settle_idempotent_no_double_count(self):
        # 已结算的持仓再次结算不重复计 streak / 已实现盈亏（R3-P0-3）
        p = _mini()
        pos = _pos(entry=100.0, shares=10)
        p._settle_closed(pos, 90.0)   # 亏损 → streak -1
        assert p.state.streak == -1 and pos.settled is True
        realized = p.state.day_realized_pnl
        p._settle_closed(pos, 90.0)   # 再次结算应被跳过
        assert p.state.streak == -1 and p.state.day_realized_pnl == realized

    def test_settle_accumulates_realized_pnl(self):
        p = _mini()
        p._settle_closed(_pos("A", entry=100.0, shares=10), 90.0)   # -100
        p._settle_closed(_pos("B", entry=100.0, shares=10), 95.0)   # -50
        assert p.state.day_realized_pnl == pytest.approx(-150.0)

    def test_settle_loss(self):
        p = _mini()
        pos = _pos(entry=100.0, shares=10)
        p._settle_closed(pos, 90.0)
        assert p.state.streak == -1


class TestSyncSettlement:
    async def test_vanished_position_settled(self):
        # sync 发现本地有但 IBKR 无 → 结算（更新 streak），用缓存收盘价
        pos = _pos("DNTH", entry=98.0, shares=7)
        p = _mini(positions={"DNTH": pos}, sync_vanished=[pos],
                  cache=_Cache({"DNTH": 110.0}))  # 收盘 110 > 成本 98 → 盈利
        await p._sync_and_settle()
        assert "DNTH" not in p.state.positions
        assert p.state.streak == 1  # 外部平仓也结算 streak


class TestVixHalvedTiming:
    async def test_vix_halved_set_only_after_fill(self):
        # 减半成交后才置位 vix_halved
        pos = _pos("AAPL", shares=10)
        p = _mini(positions={"AAPL": pos})
        p.state.vix = 45.0
        p._notify = lambda *a, **k: None
        await p._halve_positions()
        assert p.state.vix_halved is True  # 有成交 → 置位
        assert pos.shares == 5  # 减半

    async def test_vix_halved_not_set_when_no_fill(self):
        # 无持仓可减 → 不置位
        p = _mini(positions={})
        p.state.vix = 45.0
        p._notify = lambda *a, **k: None
        await p._halve_positions()
        assert p.state.vix_halved is False

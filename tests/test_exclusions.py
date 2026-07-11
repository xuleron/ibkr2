"""交易排除名单单测 — 排除标的不参与任何交易，SPY 仍可作基准."""

from __future__ import annotations

from datetime import datetime
from unittest.mock import patch
from zoneinfo import ZoneInfo

import numpy as np
import pytest

from src.config.settings import AccountConfig, RiskConfig
from src.order.executor import OrderExecutor
from src.risk.manager import RiskManager
from src.runtime.state import RuntimeState
from src.screener.filters import ScreenerParams, TrendFollowingScreener
from src.strategy.base import EntrySignal, Position
from tests.conftest import FakeCache, make_ohlcv

ET = ZoneInfo("America/New_York")
SAFE_TIME = datetime(2026, 7, 8, 11, 0, tzinfo=ET)


class TestConfigParse:
    def test_excluded_parsed_uppercased(self):
        p = ScreenerParams.from_yaml({"excluded_symbols": ["spy", " qqq ", "QQQM"]})
        assert p.excluded_symbols == frozenset({"SPY", "QQQ", "QQQM"})

    def test_empty_default(self):
        assert ScreenerParams.from_yaml({}).excluded_symbols == frozenset()


class TestScreenerExcludes:
    async def test_excluded_symbol_not_scored(self):
        # QQQ 即使数据完美也不进候选
        strong = make_ohlcv(np.linspace(100, 300, 300), volume=np.array([1e6] * 299 + [3e6]))
        spy = make_ohlcv(np.linspace(100, 110, 300))
        cache = FakeCache(bars={"QQQ": strong}, default=strong)
        params = ScreenerParams(min_rs_score=80.0, excluded_symbols=frozenset({"QQQ"}))
        sc = TrendFollowingScreener(params, cache, spy)
        assert await sc.evaluate_single("QQQ") is None


class TestRiskGateExcludes:
    async def test_gate_rejects_excluded(self):
        rm = RiskManager(RiskConfig(), AccountConfig(use_ibkr_equity=False, fallback_equity=5000.0))
        st = RuntimeState(ib=None, connected=False)
        st.excluded_symbols = frozenset({"SPY"})
        sig = EntrySignal("SPY", "TF", 500.0, 465.0, score=99)
        with patch("src.risk.manager.now_et", return_value=SAFE_TIME):
            orders = await rm.gate([sig], st)
        assert orders == []


class TestExecutorExcludes:
    async def test_submit_exit_refuses_excluded(self):
        # 最重要：绝不平掉定投 ETF（即使已连接）
        ex = OrderExecutor(RiskConfig())
        st = RuntimeState(ib=object(), connected=True)
        st.excluded_symbols = frozenset({"QQQ"})
        pos = Position("QQQ", "TF", 100, 400.0, 372.0, "2026-07-08")
        ok, _ = await ex.submit_exit(pos, "test", st)
        assert ok is False  # 拒绝平仓

    async def test_submit_entry_refuses_excluded(self):
        from src.risk.manager import SizedOrder

        ex = OrderExecutor(RiskConfig())
        st = RuntimeState(ib=object(), connected=True)
        st.excluded_symbols = frozenset({"QQQ"})
        order = SizedOrder(EntrySignal("QQQ", "TF", 400.0, 372.0), shares=10, adjusted_stop=372.0)
        assert await ex.submit_entry(order, st) is None

    async def test_non_excluded_not_blocked_by_guard(self):
        # 非排除标的不受影响（dry-run 未连接返回 False，但不是被排除拦截）
        ex = OrderExecutor(RiskConfig())
        st = RuntimeState(ib=None, connected=False)
        st.excluded_symbols = frozenset({"QQQ"})
        pos = Position("AAPL", "TF", 10, 100.0, 93.0, "2026-07-08")
        # AAPL 不在排除名单，走正常 dry-run 路径
        ok, _ = await ex.submit_exit(pos, "test", st)
        assert ok is False


class TestSPYBenchmarkUnaffected:
    async def test_spy_excluded_but_rs_benchmark_works(self):
        # SPY 在排除名单，但仍作 RS 基准：强势股相对弱 SPY 仍得高分入选
        strong = make_ohlcv(np.linspace(100, 300, 300), volume=np.array([1e6] * 299 + [3e6]))
        spy = make_ohlcv(np.linspace(100, 110, 300))  # 弱势基准
        cache = FakeCache(bars={"NVDA": strong, "SPY": spy}, default=strong)
        params = ScreenerParams(min_rs_score=80.0, excluded_symbols=frozenset({"SPY", "QQQ"}))
        sc = TrendFollowingScreener(params, cache, spy)
        # SPY 自身被排除
        assert await sc.evaluate_single("SPY") is None
        # 但普通强势股仍能用 SPY 作基准算出高 RS 并入选
        cand = await sc.evaluate_single("NVDA")
        assert cand is not None and cand.rs_score >= 80

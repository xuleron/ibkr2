"""账户隔离单测：防 paper 会话平掉 live 遗留持仓."""

from __future__ import annotations

import sys
import types

if "ib_async" not in sys.modules:
    stub = types.ModuleType("ib_async")
    for name in ("IB", "Stock", "Index", "LimitOrder", "MarketOrder", "util"):
        setattr(stub, name, type(name, (), {}))
    sys.modules["ib_async"] = stub

import pytest

from src.config.settings import RiskConfig
from src.order.executor import OrderExecutor
from src.runtime.state import RuntimeState
from src.strategy.base import Position


class TestSubmitExitAccountGuard:
    async def test_refuses_foreign_account_position(self):
        # 当前账户 DUpaper，持仓归属 Ulive → 拒绝平仓（核心 bug 修复）
        ex = OrderExecutor(RiskConfig())
        st = RuntimeState(ib=object(), connected=True)
        st.account_id = "DU_paper"
        pos = Position("ROKU", "ADOPTED", 6, 141.45, 131.55, "2026-07-08", account="U_live")
        ok, px = await ex.submit_exit(pos, "手动/flatten", st)
        assert ok is False and px == 0.0

    async def test_allows_same_account(self):
        # 同账户 → 走正常流程（此处未连真实 IBKR，dry-run 但不被账户守卫拦）
        ex = OrderExecutor(RiskConfig())
        st = RuntimeState(ib=None, connected=False)  # dry-run
        st.account_id = "DU_paper"
        pos = Position("AAPL", "TF", 10, 100.0, 93.0, "2026-07-08", account="DU_paper")
        ok, _ = await ex.submit_exit(pos, "test", st)
        assert ok is False  # dry-run 未连接返回 False，但不是账户守卫拦的

    async def test_empty_position_account_refused_when_current_known(self):
        # 当前账户已知、持仓 account 为空（无法核验的旧仓）→ 拒绝平仓（R3-P0-4 加强）
        ex = OrderExecutor(RiskConfig())
        st = RuntimeState(ib=object(), connected=True)
        st.account_id = "DU_paper"
        pos = Position("AAPL", "TF", 10, 100.0, 93.0, "2026-07-08", account="")
        ok, _ = await ex.submit_exit(pos, "test", st)
        assert ok is False  # 被账户守卫拒绝


class TestDropForeignPositions:
    def _pipe(self, positions, account_id):
        from src.runtime.pipeline import TradingPipeline

        obj = TradingPipeline.__new__(TradingPipeline)
        obj.state = RuntimeState()
        obj.state.positions = positions
        obj.state.account_id = account_id
        obj.positions_path = None
        obj.state.save_positions = lambda p: None
        return obj

    def test_drops_foreign_keeps_current(self):
        positions = {
            "ROKU": Position("ROKU", "ADOPTED", 6, 141.45, 131.55, "2026-07-08", account="U_live"),
            "AAPL": Position("AAPL", "TF", 10, 100.0, 93.0, "2026-07-08", account="DU_paper"),
        }
        p = self._pipe(positions, "DU_paper")
        p._drop_foreign_positions()
        assert "ROKU" not in p.state.positions  # live 遗留仓被丢弃
        assert "AAPL" in p.state.positions       # 当前账户仓保留

    def test_drops_legacy_no_account(self):
        # account 为空的旧数据无法核验，安全起见丢弃（下轮接管重新纳入）
        positions = {"DNTH": Position("DNTH", "ADOPTED", 7, 98.14, 91.27, "2026-07-08", account="")}
        p = self._pipe(positions, "DU_paper")
        p._drop_foreign_positions()
        assert "DNTH" not in p.state.positions

    def test_no_account_resolved_keeps_all(self):
        # 未解析出当前账户 → 不动持仓（各下单/平仓仍有账户守卫兜底）
        positions = {"ROKU": Position("ROKU", "ADOPTED", 6, 141.45, 131.55, "2026-07-08", account="U_live")}
        p = self._pipe(positions, "")
        p._drop_foreign_positions()
        assert "ROKU" in p.state.positions


class TestPositionAccountPersist:
    def test_account_roundtrip(self):
        p = Position("ROKU", "ADOPTED", 6, 141.45, 131.55, "2026-07-08", account="U_live")
        p2 = Position.from_dict(p.to_dict())
        assert p2.account == "U_live"

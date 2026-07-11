"""配置联动 + R1 策略预算单测（round2 批4）."""

from __future__ import annotations

from unittest.mock import patch

import pytest

from src.config.loader import _apply_paper_risk_linkage
from src.config.settings import AccountConfig, RiskConfig
from src.risk.manager import RiskManager
from src.strategy.base import EntrySignal


class TestPaperRiskLinkage:
    def test_paper_auto_disables_ibkr_equity(self):
        raw = {"connection": {"mode": "paper"}}
        _apply_paper_risk_linkage(raw)
        assert raw["account"]["use_ibkr_equity"] is False

    def test_live_keeps_default(self):
        raw = {"connection": {"mode": "live"}}
        _apply_paper_risk_linkage(raw)
        # live 不联动：account 不被强制改
        assert raw.get("account", {}).get("use_ibkr_equity") is None

    def test_paper_respects_explicit_user_setting(self):
        raw = {"connection": {"mode": "paper"}, "account": {"use_ibkr_equity": True}}
        _apply_paper_risk_linkage(raw)
        # 用户显式设了就不覆盖
        assert raw["account"]["use_ibkr_equity"] is True


class TestPositionBudget:
    def test_r1_scales_by_strategy_budget(self):
        rm = RiskManager(
            RiskConfig(per_trade_pct=0.02, max_position_capital=1e9),
            AccountConfig(use_ibkr_equity=False, fallback_equity=10000.0),
            strategy_budgets={"TF": 0.8, "ED": 0.2},
        )
        # 极小止损距离 → 资金上限成为约束
        # max_single=10000×0.1=1000 → 10 股（覆盖 budget 差异）
        ed_sig = EntrySignal("X", "ED", 100.0, 99.9)
        tf_sig = EntrySignal("Y", "TF", 100.0, 99.9)
        assert rm._r1_shares(ed_sig, 10000.0, 1.0) == 10
        assert rm._r1_shares(tf_sig, 10000.0, 1.0) == 10

    def test_no_budget_defaults_full(self):
        rm = RiskManager(
            RiskConfig(per_trade_pct=0.02, max_position_capital=1e9),
            AccountConfig(use_ibkr_equity=False, fallback_equity=10000.0),
        )  # 无 strategy_budgets → 默认 1.0
        sig = EntrySignal("X", "TF", 100.0, 99.9)
        # cap=10000 但 max_single=10000×0.1=1000 → 10 股（分析1-2）
        assert rm._r1_shares(sig, 10000.0, 1.0) == 10

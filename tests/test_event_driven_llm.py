"""事件驱动策略 EventDriven + LLM 客户端单测."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import pytest

from src.config.settings import LLMConfig
from src.llm.client import LLMClient
from src.strategy import event_driven as _ed_mod
from src.strategy.base import Position
from src.strategy.event_driven import (
    EarningsStatsTracker,
    EventDrivenParams,
    EventDrivenStrategy,
    MarketSnapshot,
)
from tests.conftest import FakeCache, make_ohlcv

_ET = ZoneInfo("America/New_York")
_IN_WINDOW = datetime(2026, 7, 8, 10, 30, tzinfo=_ET)  # 10:30 在 10:00-11:00 入场窗内


@pytest.fixture(autouse=True)
def _freeze_in_window(monkeypatch):
    """默认把 ED 的当前时间冻结在入场窗内，使入场类测试不被时间窗拦截."""
    monkeypatch.setattr(_ed_mod, "now_et", lambda: _IN_WINDOW)


class StubLLM:
    """可控判断的 LLM 替身."""

    def __init__(self, judgment: str = "NEUTRAL", provider: str = "openai") -> None:
        self._judgment = judgment
        self._provider = provider

        class _Cfg:
            pass

        self.config = _Cfg()
        self.config.provider = provider

    async def judge_earnings_impact(self, symbol, headline, summary, price_direction) -> str:
        return self._judgment

    async def judge_earnings_impact_ex(self, symbol, headline, summary, price_direction):
        return self._judgment, self._provider


def _ed(cache, llm, stats, params=None) -> EventDrivenStrategy:
    return EventDrivenStrategy(params or EventDrivenParams(), cache, llm, stats)


def _stats(tmp_path) -> EarningsStatsTracker:
    return EarningsStatsTracker(tmp_path / "stats.json")


# ── 入场 ────────────────────────────────────────────────────────────────


class TestEventEntry:
    async def test_gap_up_trend_up_full_size(self, tmp_path):
        df = make_ohlcv(np.linspace(80, 120, 60))  # 趋势向上
        ed = _ed(FakeCache(default=df), StubLLM("POSITIVE"), _stats(tmp_path))
        snap = MarketSnapshot("AAPL", prev_close=100.0, today_open=102.0, current_price=103.0)
        sigs = await ed.evaluate({"AAPL": snap}, set(), ["AAPL"])
        assert len(sigs) == 1
        s = sigs[0]
        assert s.meta["gap_dir"] == "UP"
        assert s.meta["size_mult"] == 1.0
        assert s.stop_price == pytest.approx(103.0 * 0.95, rel=1e-3)  # 默认 5% 止损

    async def test_gap_down_rejected(self, tmp_path):
        df = make_ohlcv(np.linspace(80, 120, 60))
        ed = _ed(FakeCache(default=df), StubLLM("POSITIVE"), _stats(tmp_path))
        snap = MarketSnapshot("AAPL", prev_close=100.0, today_open=97.0, current_price=97.0)
        assert await ed.evaluate({"AAPL": snap}, set(), ["AAPL"]) == []

    async def test_gap_filled_rejected(self, tmp_path):
        # 向上跳空但价格回落到昨收之下 = 缺口回补
        df = make_ohlcv(np.linspace(80, 120, 60))
        ed = _ed(FakeCache(default=df), StubLLM("POSITIVE"), _stats(tmp_path))
        snap = MarketSnapshot("AAPL", prev_close=100.0, today_open=102.0, current_price=99.0)
        assert await ed.evaluate({"AAPL": snap}, set(), ["AAPL"]) == []

    async def test_gap_too_small_rejected(self, tmp_path):
        df = make_ohlcv(np.linspace(80, 120, 60))
        ed = _ed(FakeCache(default=df), StubLLM("POSITIVE"), _stats(tmp_path),
                 EventDrivenParams(min_gap_pct=0.01))
        # 0.5% 跳空 < 1% 门槛
        snap = MarketSnapshot("AAPL", prev_close=100.0, today_open=100.5, current_price=100.6)
        assert await ed.evaluate({"AAPL": snap}, set(), ["AAPL"]) == []

    async def test_llm_negative_no_longer_blocks(self, tmp_path):
        # FIX-10: LLM 门控移除后，NEGATIVE 不影响纯价格入场
        df = make_ohlcv(np.linspace(80, 120, 60))
        ed = _ed(FakeCache(default=df), StubLLM("NEGATIVE"), _stats(tmp_path))
        snap = MarketSnapshot("AAPL", prev_close=100.0, today_open=102.0, current_price=103.0)
        sigs = await ed.evaluate({"AAPL": snap}, set(), ["AAPL"])
        assert len(sigs) == 1

    async def test_llm_neutral_passes(self, tmp_path):
        df = make_ohlcv(np.linspace(80, 120, 60))
        ed = _ed(FakeCache(default=df), StubLLM("NEUTRAL"), _stats(tmp_path))
        snap = MarketSnapshot("AAPL", prev_close=100.0, today_open=102.0, current_price=103.0)
        sigs = await ed.evaluate({"AAPL": snap}, set(), ["AAPL"])
        assert len(sigs) == 1

    async def test_trend_opposite_halves_and_tightens(self, tmp_path):
        # 下降趋势 + 向上跳空 = 趋势反向 → 减半 + 止损收紧 4%
        df = make_ohlcv(np.linspace(120, 80, 60))
        ed = _ed(FakeCache(default=df), StubLLM("NEUTRAL"), _stats(tmp_path))
        snap = MarketSnapshot("AAPL", prev_close=100.0, today_open=102.0, current_price=103.0)
        sigs = await ed.evaluate({"AAPL": snap}, set(), ["AAPL"])
        assert len(sigs) == 1
        s = sigs[0]
        assert s.meta["size_mult"] == 0.5
        assert s.stop_price == pytest.approx(103.0 * 0.96, rel=1e-3)  # 4% 止损

    async def test_excludes_held(self, tmp_path):
        df = make_ohlcv(np.linspace(80, 120, 60))
        ed = _ed(FakeCache(default=df), StubLLM("POSITIVE"), _stats(tmp_path))
        snap = MarketSnapshot("AAPL", prev_close=100.0, today_open=102.0, current_price=103.0)
        assert await ed.evaluate({"AAPL": snap}, {"AAPL"}, ["AAPL"]) == []

    async def test_outside_entry_window_rejected(self, tmp_path):
        # R2-P0-3：入场时间窗外不评估
        df = make_ohlcv(np.linspace(80, 120, 60))
        ed = _ed(FakeCache(default=df), StubLLM("POSITIVE"), _stats(tmp_path))
        snap = MarketSnapshot("AAPL", prev_close=100.0, today_open=102.0, current_price=103.0)
        before = datetime(2026, 7, 8, 9, 45, tzinfo=_ET)   # 09:45 早于 10:00 窗口
        after = datetime(2026, 7, 8, 13, 0, tzinfo=_ET)     # 13:00 晚于 11:00 窗口
        assert await ed.evaluate({"AAPL": snap}, set(), ["AAPL"], now=before) == []
        assert await ed.evaluate({"AAPL": snap}, set(), ["AAPL"], now=after) == []
        # 窗口内则正常出信号
        in_win = datetime(2026, 7, 8, 10, 30, tzinfo=_ET)
        assert len(await ed.evaluate({"AAPL": snap}, set(), ["AAPL"], now=in_win)) == 1


# ── 退出 ────────────────────────────────────────────────────────────────


class TestEventExit:
    async def test_stop_loss(self, tmp_path):
        ed = _ed(FakeCache(), StubLLM(), _stats(tmp_path))
        pos = Position("AAPL", "ED", 10, 100.0, 95.0, "2026-07-08")
        decisions = await ed.check_exits({"AAPL": pos}, {"AAPL": 94.0}, {"AAPL": 1})
        assert len(decisions) == 1 and "止损" in decisions[0].reason

    async def test_tplus_n_exit(self, tmp_path):
        ed = _ed(FakeCache(), StubLLM(), _stats(tmp_path), EventDrivenParams(holding_days=3))
        pos = Position("AAPL", "ED", 10, 100.0, 95.0, "2026-07-08")
        decisions = await ed.check_exits({"AAPL": pos}, {"AAPL": 105.0}, {"AAPL": 3})
        assert len(decisions) == 1 and "T+3" in decisions[0].reason

    async def test_hold_before_tplus_n(self, tmp_path):
        ed = _ed(FakeCache(), StubLLM(), _stats(tmp_path), EventDrivenParams(holding_days=3))
        pos = Position("AAPL", "ED", 10, 100.0, 95.0, "2026-07-08")
        assert await ed.check_exits({"AAPL": pos}, {"AAPL": 105.0}, {"AAPL": 1}) == []

    async def test_ignores_tf_positions(self, tmp_path):
        ed = _ed(FakeCache(), StubLLM(), _stats(tmp_path))
        pos = Position("AAPL", "TF", 10, 100.0, 95.0, "2026-07-08")
        assert await ed.check_exits({"AAPL": pos}, {"AAPL": 90.0}, {"AAPL": 5}) == []

    async def test_stop_falls_back_to_cached_close(self, tmp_path):
        # 无 live price 时应回退缓存收盘价检查止损（修复：ED-4）
        import numpy as np
        df = make_ohlcv(np.array([100.0] * 4 + [94.0]))  # 最后收盘 94 < 止损 95
        ed = _ed(FakeCache(default=df), StubLLM(), _stats(tmp_path))
        pos = Position("AAPL", "ED", 10, 100.0, 95.0, "2026-07-08")
        decisions = await ed.check_exits({"AAPL": pos}, live_prices={}, trading_days_held={"AAPL": 1})
        assert len(decisions) == 1 and "止损" in decisions[0].reason


class TestEarningsDateMeta:
    async def test_earnings_date_in_signal_meta(self, tmp_path):
        # 修复 ED-6：earnings_date 必须写入 meta，避免统计配对错位
        import numpy as np
        df = make_ohlcv(np.linspace(80, 120, 60))
        ed = _ed(FakeCache(default=df), StubLLM("POSITIVE"), _stats(tmp_path))
        snap = MarketSnapshot("AAPL", prev_close=100.0, today_open=102.0,
                              current_price=103.0, earnings_date="2026-07-08")
        sigs = await ed.evaluate({"AAPL": snap}, set(), ["AAPL"])
        assert sigs[0].meta["earnings_date"] == "2026-07-08"


# ── 统计追踪 ────────────────────────────────────────────────────────────


class TestEarningsStats:
    def test_record_and_accuracy(self, tmp_path):
        s = EarningsStatsTracker(tmp_path / "stats.json")
        s.record_entry("AAPL", "2026-07-08", "POSITIVE", "openai", 100.0)
        s.record_exit("AAPL", "2026-07-08", 110.0)  # 涨 → POSITIVE 正确
        assert s.accuracy() == 1.0

    def test_negative_correct(self, tmp_path):
        s = EarningsStatsTracker(tmp_path / "stats.json")
        s.record_entry("X", "2026-07-08", "NEGATIVE", "openai", 100.0)
        s.record_exit("X", "2026-07-08", 90.0)  # 跌 → NEGATIVE 正确
        assert s.accuracy() == 1.0

    def test_mixed_accuracy(self, tmp_path):
        s = EarningsStatsTracker(tmp_path / "stats.json")
        s.record_entry("A", "2026-07-08", "POSITIVE", "openai", 100.0)
        s.record_exit("A", "2026-07-08", 110.0)  # 对
        s.record_entry("B", "2026-07-08", "POSITIVE", "openai", 100.0)
        s.record_exit("B", "2026-07-08", 90.0)  # 错
        assert s.accuracy() == 0.5

    def test_provider_filter(self, tmp_path):
        s = EarningsStatsTracker(tmp_path / "stats.json")
        s.record_entry("A", "2026-07-08", "POSITIVE", "openai", 100.0)
        s.record_exit("A", "2026-07-08", 110.0)
        s.record_entry("B", "2026-07-08", "POSITIVE", "claude", 100.0)
        s.record_exit("B", "2026-07-08", 90.0)
        assert s.accuracy("openai") == 1.0
        assert s.accuracy("claude") == 0.0

    def test_empty_accuracy(self, tmp_path):
        assert EarningsStatsTracker(tmp_path / "stats.json").accuracy() == 0.0

    def test_accuracy_excludes_neutral(self, tmp_path):
        # NEUTRAL 记录不计入分母（R3-P1-9）
        s = EarningsStatsTracker(tmp_path / "stats.json")
        s.record_entry("A", "2026-07-08", "POSITIVE", "openai", 100.0)
        s.record_exit("A", "2026-07-08", 110.0)  # 方向对
        # 一堆 NEUTRAL 亏损记录（原实现会把准确率拉到 0.33）
        for sym in ("B", "C"):
            s.record_entry(sym, "2026-07-08", "NEUTRAL", "openai", 100.0)
            s.record_exit(sym, "2026-07-08", 90.0)
        # 只统计有方向的样本 → 1/1 = 1.0
        assert s.accuracy("openai") == 1.0


    def test_persistence_roundtrip(self, tmp_path):
        path = tmp_path / "stats.json"
        s1 = EarningsStatsTracker(path)
        s1.record_entry("A", "2026-07-08", "POSITIVE", "openai", 100.0)
        s1.record_exit("A", "2026-07-08", 110.0)
        s2 = EarningsStatsTracker(path)  # 重新加载
        assert s2.accuracy() == 1.0


# ── LLM 客户端 ──────────────────────────────────────────────────────────


class TestLLMClient:
    async def test_disabled_returns_neutral(self):
        client = LLMClient(LLMConfig(enabled=False))
        assert await client.judge_earnings_impact("AAPL", "h", "s", "UP") == "NEUTRAL"

    async def test_no_api_key_returns_neutral(self):
        # conftest 已清空所有 key
        client = LLMClient(LLMConfig(enabled=True, provider="openai", fallback_provider="claude"))
        assert client.available is False
        assert await client.judge_earnings_impact("AAPL", "h", "s", "UP") == "NEUTRAL"

    def test_parse_variants(self):
        assert LLMClient._parse("POSITIVE") == "POSITIVE"
        assert LLMClient._parse("  negative  ") == "NEGATIVE"
        assert LLMClient._parse("POSITIVE.") == "POSITIVE"

    def test_parse_unknown_defaults_neutral(self):
        assert LLMClient._parse("garbage") == "NEUTRAL"

    def test_parse_not_positive_not_matched(self):
        # P2-15: 子串匹配不应抓取 "NOT POSITIVE" 中的 "POSITIVE"
        assert LLMClient._parse("NOT POSITIVE") == "NEUTRAL"
        # 多词场景安全回退（prompt 要求只输出一个词）
        assert LLMClient._parse("我认为是 positive 的") == "NEUTRAL"
        assert LLMClient._parse("The answer is NEUTRAL.") == "NEUTRAL"


# ── ED _trend_up 单测（P2-10） ────────────────────────────────────────────


class TestTrendUp:
    async def test_trend_up_with_rising_prices(self, tmp_path):
        cache = FakeCache({"AAPL": make_ohlcv(np.linspace(80, 120, 300))})
        ed = EventDrivenStrategy(EventDrivenParams(), cache, None, EarningsStatsTracker(tmp_path / "stats.json"))
        assert await ed._trend_up("AAPL") is True

    async def test_trend_down_returns_false(self, tmp_path):
        cache = FakeCache({"AAPL": make_ohlcv(np.linspace(120, 80, 300))})
        ed = EventDrivenStrategy(EventDrivenParams(), cache, None, EarningsStatsTracker(tmp_path / "stats.json"))
        assert await ed._trend_up("AAPL") is False

    async def test_insufficient_data_returns_false(self, tmp_path):
        cache = FakeCache({"AAPL": make_ohlcv(np.linspace(100, 110, 30))})  # < 55 bars
        ed = EventDrivenStrategy(EventDrivenParams(), cache, None, EarningsStatsTracker(tmp_path / "stats.json"))
        assert await ed._trend_up("AAPL") is False
        assert LLMClient._parse("garbage") == "NEUTRAL"
        assert LLMClient._parse("") == "NEUTRAL"

    async def test_provider_exception_falls_back_to_neutral(self):
        import os

        os.environ["OPENAI_API_KEY"] = "test-key"
        try:
            client = LLMClient(LLMConfig(enabled=True, provider="openai", fallback_provider="", timeout_sec=1))

            async def boom(prompt):
                raise RuntimeError("network down")

            client.primary.complete = boom
            result = await client.judge_earnings_impact("AAPL", "h", "s", "UP")
            assert result == "NEUTRAL"
        finally:
            os.environ.pop("OPENAI_API_KEY", None)

    async def test_primary_fails_fallback_succeeds(self):
        import os

        os.environ["OPENAI_API_KEY"] = "k1"
        os.environ["CLAUDE_API_KEY"] = "k2"
        try:
            client = LLMClient(LLMConfig(enabled=True, provider="openai", fallback_provider="claude", timeout_sec=1))

            async def boom(prompt):
                raise RuntimeError("primary down")

            async def ok(prompt):
                return "POSITIVE"

            client.primary.complete = boom
            client.fallback.complete = ok
            result = await client.judge_earnings_impact("AAPL", "h", "s", "UP")
            assert result == "POSITIVE"
        finally:
            os.environ.pop("OPENAI_API_KEY", None)
            os.environ.pop("CLAUDE_API_KEY", None)

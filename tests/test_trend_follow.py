"""趋势追踪策略 TrendFollow 单测 — 入场信号 + 6 种退出路径."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from src.screener.candidate_pool import CandidatePool
from src.screener.filters import ScoredCandidate
from src.strategy.base import Position
from src.strategy.trend_follow import TrendFollowParams, TrendFollowStrategy
from tests.conftest import FakeCache, make_ohlcv


def _cand(symbol="AAPL", price=100.0, score=90.0, condition="A", rs=85.0) -> ScoredCandidate:
    return ScoredCandidate(
        symbol=symbol, composite_score=score, condition=condition,
        base_score=60.0, rs_score=rs, sma50_slope=0.5, rvol=1.5, last_price=price,
    )


def _pool(cands) -> CandidatePool:
    p = CandidatePool()
    p.update(cands)
    return p


def _pos(symbol="AAPL", entry=120.0, stop=111.6, r_unit=8.4, hwm=120.0, scaled=False) -> Position:
    return Position(symbol=symbol, strategy="TF", shares=10, entry_price=entry,
                    stop_price=stop, entry_date="2026-06-01", high_water_mark=hwm,
                    r_unit=r_unit, scaled_out=scaled)


# ── 入场 ────────────────────────────────────────────────────────────────


class TestEntry:
    async def test_generates_signal_with_fixed_stop(self):
        tf = TrendFollowStrategy(TrendFollowParams(stop_loss_pct=0.07), FakeCache())
        pool = _pool([_cand(price=100.0)])
        sigs = await tf.evaluate(pool, held_symbols=set())
        assert len(sigs) == 1
        s = sigs[0]
        assert s.symbol == "AAPL" and s.strategy == "TF"
        assert s.stop_price == pytest.approx(93.0)  # 100×(1-0.07)

    async def test_excludes_held_symbols(self):
        tf = TrendFollowStrategy(TrendFollowParams(), FakeCache())
        pool = _pool([_cand(symbol="AAPL"), _cand(symbol="MSFT")])
        sigs = await tf.evaluate(pool, held_symbols={"AAPL"})
        assert [s.symbol for s in sigs] == ["MSFT"]

    async def test_ranked_by_composite(self):
        tf = TrendFollowStrategy(TrendFollowParams(), FakeCache())
        pool = _pool([_cand(symbol="LOW", score=70), _cand(symbol="HIGH", score=95)])
        sigs = await tf.evaluate(pool, held_symbols=set())
        assert sigs[0].symbol == "HIGH"

    async def test_skips_nonpositive_price(self):
        tf = TrendFollowStrategy(TrendFollowParams(), FakeCache())
        pool = _pool([_cand(price=0.0)])
        assert await tf.evaluate(pool, held_symbols=set()) == []


# ── 退出 ────────────────────────────────────────────────────────────────


class TestExitStopLoss:
    async def test_stop_triggered(self):
        df = make_ohlcv(np.linspace(100, 120, 60))
        tf = TrendFollowStrategy(TrendFollowParams(), FakeCache(default=df))
        pos = _pos(entry=120.0, stop=119.0)
        dec = await tf._check_one(pos, live_price=115.0)
        assert dec and dec.kind == "FULL" and "止损" in dec.reason

    async def test_no_exit_when_above_stop(self):
        # 平价：无止损、无移动(price 不 > entry)、无其他退出
        df = make_ohlcv(np.linspace(100, 120, 60))
        tf = TrendFollowStrategy(TrendFollowParams(), FakeCache(default=df))
        pos = _pos(entry=120.0, stop=111.6)
        dec = await tf._check_one(pos, live_price=120.0)
        assert dec is None


class TestExitDeathCross:
    async def test_death_cross_exits(self):
        # 死叉需为"下穿事件"：前一日 SMA50≥SMA200 且今日 SMA50<SMA200（R2-P2-13）
        # 直接验证 _death_cross 辅助（精确控制穿越发生在最后一根）
        import pandas as pd
        s50 = pd.Series([101, 101, 100, 99])   # 最后一根跌破
        s200 = pd.Series([100, 100, 100, 100])
        assert TrendFollowStrategy._death_cross(s50, s200) is True
        # 已在死叉状态（前一日就已 <）→ 非新下穿事件 → False
        s50b = pd.Series([99, 98, 97, 96])
        assert TrendFollowStrategy._death_cross(s50b, s200) is False

    async def test_no_death_cross_in_uptrend(self):
        df = make_ohlcv(np.linspace(80, 200, 260))  # SMA50 > SMA200
        tf = TrendFollowStrategy(TrendFollowParams(), FakeCache(default=df))
        pos = _pos(entry=100.0, stop=1.0, r_unit=100.0)
        dec = await tf._check_one(pos, live_price=200.0)
        # 上升趋势不应死叉退出（可能触发移动止损 TRAIL，但不是 FULL 死叉）
        assert not (dec and "死叉" in dec.reason)


class TestExit3DaysBelowSMA50:
    async def test_three_days_below(self):
        # 前段上涨建立 SMA50，最后 3 日明显跌破 SMA50
        closes = np.concatenate([np.linspace(100, 160, 57), [120, 118, 116]])
        df = make_ohlcv(closes)
        tf = TrendFollowStrategy(TrendFollowParams(sma50_3day_below_exit=True,
                                                   sma50_death_cross_exit=False), FakeCache(default=df))
        pos = _pos(entry=116.0, stop=1.0, r_unit=100.0, hwm=116.0)
        dec = await tf._check_one(pos, live_price=116.0)
        assert dec and "连续3日跌破SMA50" in dec.reason


class TestExitVolumeDivergence:
    async def test_below_sma20_low_rvol(self):
        # 价格跌破 SMA20 且 RVOL < 0.8
        closes = np.concatenate([np.linspace(100, 160, 57), [150, 145, 140]])
        vols = np.array([1_000_000.0] * 57 + [200_000, 200_000, 200_000])  # 近期缩量
        df = make_ohlcv(closes, volume=vols)
        tf = TrendFollowStrategy(TrendFollowParams(rvol_divergence_threshold=0.8,
                                                   sma50_3day_below_exit=False,
                                                   sma50_death_cross_exit=False), FakeCache(default=df))
        pos = _pos(entry=140.0, stop=1.0, r_unit=100.0, hwm=160.0)
        dec = await tf._check_one(pos, live_price=140.0)
        assert dec and "量价背离" in dec.reason


class TestExit3R:
    async def test_scale_out_at_3r(self):
        df = make_ohlcv(np.linspace(100, 120, 60))
        tf = TrendFollowStrategy(TrendFollowParams(take_profit_r=3.0), FakeCache(default=df))
        # r_unit=2, entry=100 → 3R=6 点收益 → price>=106 触发减仓
        pos = _pos(entry=100.0, stop=98.0, r_unit=2.0, hwm=100.0, scaled=False)
        pos.shares = 10
        dec = await tf._check_one(pos, live_price=107.0)
        assert dec and dec.kind == "PARTIAL" and dec.exit_shares == 5

    async def test_no_scale_when_already_scaled(self):
        df = make_ohlcv(np.linspace(100, 120, 60))
        tf = TrendFollowStrategy(TrendFollowParams(take_profit_r=3.0), FakeCache(default=df))
        pos = _pos(entry=100.0, stop=98.0, r_unit=2.0, hwm=107.0, scaled=True)
        dec = await tf._check_one(pos, live_price=107.0)
        # 已减仓 → 不再 PARTIAL（可能 TRAIL 移动止损）
        assert not (dec and dec.kind == "PARTIAL")


class TestExitTrailingStop:
    async def test_trail_up_to_sma20_on_new_high(self):
        df = make_ohlcv(np.linspace(100, 160, 60))
        tf = TrendFollowStrategy(TrendFollowParams(), FakeCache(default=df))
        # 创新高（price > hwm）、盈利中、SMA20 高于当前 stop → 移动止损上移
        pos = _pos(entry=120.0, stop=110.0, r_unit=100.0, hwm=150.0, scaled=True)
        dec = await tf._check_one(pos, live_price=160.0)
        assert dec and dec.kind == "TRAIL" and dec.new_stop is not None
        assert dec.new_stop > 110.0

    async def test_no_trail_without_new_high(self):
        # 未创新高（price <= hwm）→ 不移动止损（回撤中不收紧）
        df = make_ohlcv(np.linspace(100, 160, 60))
        tf = TrendFollowStrategy(TrendFollowParams(), FakeCache(default=df))
        pos = _pos(entry=120.0, stop=110.0, r_unit=100.0, hwm=160.0, scaled=True)
        dec = await tf._check_one(pos, live_price=155.0)  # 低于 hwm
        assert not (dec and dec.kind == "TRAIL")


class TestCheckExitsDispatch:
    async def test_only_tf_positions(self):
        df = make_ohlcv(np.linspace(100, 120, 60))
        tf = TrendFollowStrategy(TrendFollowParams(), FakeCache(default=df))
        positions = {
            "AAPL": _pos(symbol="AAPL", entry=120.0, stop=119.0),
            "MSFT": Position("MSFT", "ED", 10, 100, 95, "2026-06-01"),  # ED 不处理
        }
        decisions = await tf.check_exits(positions, {"AAPL": 115.0, "MSFT": 90.0})
        # 只应处理 AAPL(TF)
        assert all(d.position.symbol == "AAPL" for d in decisions)

    async def test_insufficient_data_holds_when_above_stop(self):
        # 数据不足(<55)且价格在止损上方 → 继续持有
        df = make_ohlcv(np.linspace(100, 110, 30))
        tf = TrendFollowStrategy(TrendFollowParams(), FakeCache(default=df))
        pos = _pos(entry=120.0, stop=111.6)
        dec = await tf._check_one(pos, live_price=115.0)  # 高于止损
        assert dec is None

    async def test_insufficient_data_still_stops_out(self):
        # 数据不足(<55)但价格跌破止损 → 仍止损，不裸奔（R2-P2-19）
        df = make_ohlcv(np.linspace(100, 110, 30))
        tf = TrendFollowStrategy(TrendFollowParams(), FakeCache(default=df))
        pos = _pos(entry=120.0, stop=111.6)
        dec = await tf._check_one(pos, live_price=50.0)  # 远低于止损
        assert dec and dec.kind == "FULL" and "止损" in dec.reason

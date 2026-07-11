"""Telegram 命令监听 + 状态摘要单测."""

from __future__ import annotations

import asyncio

import pytest

from src.config.settings import AccountConfig, NotifyConfig, RiskConfig
from src.notify.commands import CommandListener
from src.notify.summary import build_status_summary
from src.risk.manager import RiskManager
from src.runtime.state import RuntimeState
from src.strategy.base import Position


def _state(**kw) -> RuntimeState:
    st = RuntimeState(ib=None, connected=False)
    st.day_start_equity = 5000.0
    for k, v in kw.items():
        setattr(st, k, v)
    return st


def _risk() -> RiskManager:
    return RiskManager(RiskConfig(), AccountConfig(use_ibkr_equity=False, fallback_equity=5000.0))


class _FakeExecutor:
    """记录平仓调用；ok 控制是否"成交"."""

    def __init__(self, ok=True):
        self.ok = ok
        self.calls = []

    async def submit_exit(self, pos, reason, state, exit_shares=None, **kwargs):
        self.calls.append((pos.symbol, reason))
        return (self.ok, 100.0 if self.ok else 0.0)


# ── 状态摘要 ────────────────────────────────────────────────────────────


class TestSummary:
    async def test_contains_key_fields(self):
        # 账户持仓来自 IBKR（executor），常规仓归"账户持仓"，附系统止损
        class _Ex:
            async def fetch_ib_positions(self, state):
                return [{"symbol": "AAPL", "qty": 14, "avg_cost": 100.0}]

        st = _state(positions={"AAPL": Position("AAPL", "TF", 14, 100.0, 93.0, "2026-07-08")})
        text = await build_status_summary(st, _risk(), executor=_Ex())
        assert "账户" in text and "账户持仓（1 个，系统管理）" in text and "AAPL" in text
        assert "止损93.00" in text
        assert "净值: $5,000.00" in text

    async def test_no_positions(self):
        text = await build_status_summary(_state(), _risk())
        assert "账户持仓（0 个" in text

    async def test_regular_and_etf_split(self):
        # 常规仓归"账户持仓"，排除名单 ETF 归"ETF 持仓（不交易）"
        class _Ex:
            async def fetch_ib_positions(self, state):
                return [
                    {"symbol": "DNTH", "qty": 7, "avg_cost": 98.14},
                    {"symbol": "QQQM", "qty": 3, "avg_cost": 293.56},
                ]

        st = _state(excluded_symbols=frozenset({"QQQM"}))
        text = await build_status_summary(st, _risk(), executor=_Ex())
        assert "账户持仓（1 个，系统管理）" in text and "DNTH 7股" in text
        assert "ETF 持仓（1 个，不交易）" in text and "QQQM 3股" in text
        # DNTH 不应出现在 ETF 段、QQQM 不应出现在账户持仓段（顺序校验）
        acct_idx = text.index("账户持仓")
        etf_idx = text.index("ETF 持仓")
        assert text.index("DNTH") < etf_idx and text.index("QQQM") > acct_idx

    async def test_current_price_and_fractional_shares(self):
        # 现价显示 + 碎股不显示为整数
        class _Ex:
            async def fetch_ib_positions(self, state):
                return [
                    {"symbol": "DNTH", "qty": 7.5, "avg_cost": 98.14, "market_price": 101.20},
                    {"symbol": "QQQM", "qty": 3.25, "avg_cost": 293.56, "market_price": 295.0},
                ]

        st = _state(excluded_symbols=frozenset({"QQQM"}))
        text = await build_status_summary(st, _risk(), executor=_Ex())
        assert "DNTH 7.5股" in text and "现价101.20" in text  # 碎股 + 现价
        assert "QQQM 3.25股" in text and "现价295.00" in text
        assert "7.0股" not in text  # 不出现 .0 整数尾巴

    async def test_flags_shown(self):
        st = _state(paused=True, risk_halted=True)
        text = await build_status_summary(st, _risk())
        assert "已暂停" in text and "R2熔断" in text

    async def test_does_not_raise_on_bad_state(self):
        # 缺字段也不应抛异常
        st = RuntimeState(ib=None, connected=False)
        text = await build_status_summary(st, _risk())
        assert isinstance(text, str) and len(text) > 0


# ── 命令分派 ────────────────────────────────────────────────────────────


class TestDispatch:
    def _cl(self, executor=None, cfg=None):
        return CommandListener(_state(positions={
            "AAPL": Position("AAPL", "TF", 10, 100.0, 93.0, "2026-07-08"),
            "MSFT": Position("MSFT", "ED", 5, 200.0, 190.0, "2026-07-08"),
        }), _risk(), executor or _FakeExecutor(), cfg or NotifyConfig())

    async def test_status(self):
        out = await self._cl().dispatch("/status")
        assert "账户" in out

    async def test_help(self):
        out = await self._cl().dispatch("/help")
        assert "/flatten" in out and "/pause" in out

    async def test_pause_resume(self):
        cl = self._cl()
        await cl.dispatch("/pause")
        assert cl.state.paused is True
        await cl.dispatch("/resume")
        assert cl.state.paused is False

    async def test_unknown_command(self):
        out = await self._cl().dispatch("/nope")
        assert "未知命令" in out

    async def test_non_command_ignored(self):
        assert await self._cl().dispatch("hello world") == ""

    async def test_flatten_closes_all(self):
        ex = _FakeExecutor(ok=True)
        cl = self._cl(executor=ex)
        out = await cl.dispatch("/flatten")
        assert {c[0] for c in ex.calls} == {"AAPL", "MSFT"}
        assert cl.state.positions == {}
        assert "平仓完成" in out

    async def test_flatten_triggers_settlement(self):
        # /flatten 成功后应调用结算回调（更新 streak/ED 统计）
        ex = _FakeExecutor(ok=True)
        settled = []
        cl = self._cl(executor=ex)
        cl.settle_cb = lambda pos, px: settled.append((pos.symbol, px))
        await cl.dispatch("/flatten")
        assert {s[0] for s in settled} == {"AAPL", "MSFT"}
        assert all(px == 100.0 for _, px in settled)  # 用成交价结算

    async def test_flatten_failed_keeps_position(self):
        ex = _FakeExecutor(ok=False)  # 未成交
        cl = self._cl(executor=ex)
        out = await cl.dispatch("/flatten")
        assert cl.state.positions != {}  # 未成交不移除
        assert "未确认成交" in out

    async def test_close_one(self):
        ex = _FakeExecutor(ok=True)
        cl = self._cl(executor=ex)
        out = await cl.dispatch("/close AAPL")
        assert "AAPL" not in cl.state.positions and "MSFT" in cl.state.positions
        assert "已平仓 AAPL" in out

    async def test_close_missing_symbol(self):
        out = await self._cl().dispatch("/close ZZZZ")
        assert "无持仓" in out

    async def test_close_no_arg(self):
        out = await self._cl().dispatch("/close")
        assert "用法" in out

    async def test_command_with_bot_suffix(self):
        # /status@MyBot 也应识别
        out = await self._cl().dispatch("/status@ibkr2bot")
        assert "账户" in out


# ── 安全 / 启动门控 ─────────────────────────────────────────────────────


class TestCanRun:
    def test_disabled_by_config(self, monkeypatch):
        monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "t")
        monkeypatch.setenv("TELEGRAM_CHAT_ID", "c")
        cl = CommandListener(_state(), _risk(), _FakeExecutor(), NotifyConfig(commands_enabled=False))
        assert cl.can_run is False

    def test_no_chat_id_cannot_run(self, monkeypatch):
        monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "t")
        monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)
        cl = CommandListener(_state(), _risk(), _FakeExecutor(), NotifyConfig())
        assert cl.can_run is False

    def test_full_config_can_run(self, monkeypatch):
        monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "t")
        monkeypatch.setenv("TELEGRAM_CHAT_ID", "c")
        cl = CommandListener(_state(), _risk(), _FakeExecutor(), NotifyConfig())
        assert cl.can_run is True

    async def test_run_refuses_without_chat_id(self, monkeypatch):
        # 无 chat_id → run() 立即返回，不阻塞
        monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "t")
        monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)
        cl = CommandListener(_state(), _risk(), _FakeExecutor(), NotifyConfig())
        stop = asyncio.Event()
        await asyncio.wait_for(cl.run(stop), timeout=2.0)  # 应立即返回

    async def test_handle_update_ignores_foreign_chat(self, monkeypatch):
        # 非白名单 chat_id 的消息应被忽略（不改状态）
        monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "t")
        monkeypatch.setenv("TELEGRAM_CHAT_ID", "111")
        cl = CommandListener(_state(), _risk(), _FakeExecutor(), NotifyConfig())
        upd = {"message": {"chat": {"id": 999}, "text": "/pause"}}
        await cl._handle_update(upd)
        assert cl.state.paused is False  # 外部 chat 无效

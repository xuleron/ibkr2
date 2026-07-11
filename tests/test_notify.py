"""Telegram 通知单测 — 配置门控 + pytest 隔离 + 消息构造."""

from __future__ import annotations

import pytest

from src.config.settings import NotifyConfig
from src.notify import Notifier
from src.notify.telegram import send_telegram_message


class TestNotifierEnabled:
    def test_disabled_config(self, monkeypatch):
        monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "t")
        monkeypatch.setenv("TELEGRAM_CHAT_ID", "c")
        n = Notifier(NotifyConfig(enabled=False))
        assert n.enabled is False

    def test_missing_credentials(self, monkeypatch):
        monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
        monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)
        n = Notifier(NotifyConfig(enabled=True))
        assert n.enabled is False

    def test_enabled_with_credentials(self, monkeypatch):
        monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "tok")
        monkeypatch.setenv("TELEGRAM_CHAT_ID", "chat")
        n = Notifier(NotifyConfig(enabled=True))
        assert n.enabled is True


class TestPytestIsolation:
    async def test_notify_async_blocked_in_pytest(self, monkeypatch):
        # PYTEST_CURRENT_TEST 由 pytest 自动设置 → notify_async 必须拒发
        monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "tok")
        monkeypatch.setenv("TELEGRAM_CHAT_ID", "chat")
        n = Notifier(NotifyConfig(enabled=True))
        assert n.enabled is True  # 配置齐全
        # 但真实发送被 pytest 双保险拦截
        result = await n.notify_async("should not send")
        assert result is False

    def test_notify_fire_and_forget_no_loop(self, monkeypatch):
        # 无事件循环时 notify() 不抛异常
        monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "tok")
        monkeypatch.setenv("TELEGRAM_CHAT_ID", "chat")
        n = Notifier(NotifyConfig(enabled=True))
        n.notify("hello")  # 不应抛异常


class TestSendTelegram:
    async def test_empty_token_returns_false(self):
        assert await send_telegram_message("", "chat", "hi") is False

    async def test_empty_chat_returns_false(self):
        assert await send_telegram_message("tok", "", "hi") is False


class TestNotifyConfig:
    def test_defaults(self):
        c = NotifyConfig()
        assert c.enabled is True and c.prefix == "ibkr2"
        assert c.notify_trades and c.notify_risk and c.notify_system

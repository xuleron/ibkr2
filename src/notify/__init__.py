"""通知器 — 交易/风控/系统事件推送到 Telegram.

设计：
- 配置驱动（NotifyConfig），未启用或凭据缺失时静默 no-op
- pytest 双保险：PYTEST_CURRENT_TEST 存在时拒发，防测试数据泄漏到真实 IM
- 提供同步 fire-and-forget（notify）与异步（notify_async）两种入口
"""

from __future__ import annotations

import logging
import os

import httpx

from src.common.aio import safe_create_task
from src.config.settings import NotifyConfig
from src.notify.telegram import send_telegram_message

LOG = logging.getLogger(__name__)


class Notifier:
    """事件通知器，当前支持 Telegram."""

    def __init__(self, config: NotifyConfig) -> None:
        self.config = config
        self.token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
        self.chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
        self._client: httpx.AsyncClient | None = None  # 复用连接池（P2-3）

    @property
    def enabled(self) -> bool:
        """已启用且凭据齐全."""
        return bool(self.config.enabled and self.token and self.chat_id)

    async def notify_async(self, text: str) -> bool:
        """异步发送；未启用/pytest 环境返回 False."""
        # pytest 双保险：拒绝在测试环境真实发送
        if os.environ.get("PYTEST_CURRENT_TEST"):
            LOG.debug("notify: pytest 环境拒发")
            return False
        if not self.enabled:
            return False
        # 惰性初始化连接池（P2-3），复用于后续请求
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=self.config.timeout_sec)
        prefix = f"[{self.config.prefix}] " if self.config.prefix else ""
        ok = await send_telegram_message(self.token, self.chat_id, prefix + text,
                                         self.config.timeout_sec, client=self._client)
        if ok:
            LOG.info("通知已发送: %s", text[:80])
        return ok

    async def close(self) -> None:
        """关闭通知器连接池."""
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    def notify(self, text: str) -> None:
        """fire-and-forget：在运行中的事件循环里投递，无 loop 时跳过."""
        if not self.enabled:
            return
        import asyncio

        try:
            asyncio.get_running_loop()
        except RuntimeError:
            # 无运行中的事件循环 → 不创建协程，避免 "never awaited" 警告
            LOG.debug("notify: 无事件循环，跳过")
            return
        safe_create_task(self.notify_async(text), name="notify")

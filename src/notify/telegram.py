"""Telegram 通知 — Bot API sendMessage.

用 httpx（项目已依赖）而非 aiohttp。Notifier 持长连接复用连接池（P2-3）。
"""

from __future__ import annotations

import logging

import httpx

LOG = logging.getLogger(__name__)

_API = "https://api.telegram.org/bot{token}/sendMessage"


async def send_telegram_message(token: str, chat_id: str, text: str, timeout: float = 10.0,
                                 client: httpx.AsyncClient | None = None) -> bool:
    """发送纯文本消息；成功返回 True，失败/未配置返回 False.

    Args:
        client: 复用连接池。不传时仍创建一次性 client（兼容旧调用方）。
    """
    if not token or not chat_id:
        return False
    url = _API.format(token=token)
    payload = {"chat_id": chat_id, "text": text[:4000]}
    try:
        if client is not None:
            resp = await client.post(url, json=payload)
        else:
            async with httpx.AsyncClient(timeout=timeout) as _cl:
                resp = await _cl.post(url, json=payload)
        if resp.status_code >= 400:
            LOG.warning("telegram 发送失败 status=%s body=%s", resp.status_code, resp.text[:300])
            return False
        return True
    except Exception as e:
        LOG.warning("telegram 发送异常: %s", e)
        return False

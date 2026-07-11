"""Telegram 命令监听器 — long-poll 收命令，控制机器人.

安全：
- 未配置 TELEGRAM_BOT_TOKEN → 禁用（静默）
- 未配置 TELEGRAM_CHAT_ID → 拒绝启动（防任意人发指令）
- 只处理白名单 chat_id 的消息

命令（只读 + 平仓/暂停，不含主动下单）：
  /status /positions  账户+持仓+风控摘要
  /help               命令列表
  /pause /resume      暂停/恢复开新仓（退出与风控照常）
  /flatten            市价平掉所有持仓
  /close SYMBOL       平掉单只持仓
"""

from __future__ import annotations

import asyncio
import logging
import os

import httpx

from src.notify.summary import build_status_summary
from src.notify.telegram import send_telegram_message

LOG = logging.getLogger(__name__)

_POLL_TIMEOUT = 25  # long-poll 秒数
_HELP = (
    "🤖 ibkr2 命令:\n"
    "/status - 账户+持仓+风控摘要\n"
    "/positions - 同 /status\n"
    "/pause - 暂停开新仓（退出/风控照常）\n"
    "/resume - 恢复开新仓\n"
    "/flatten - 市价平掉所有持仓\n"
    "/close SYMBOL - 平掉单只持仓\n"
    "/help - 显示本帮助"
)


class CommandListener:
    """Telegram 命令 long-poll 监听器."""

    def __init__(self, state, risk, executor, notify_config, cache=None, settle_cb=None, persist_cb=None) -> None:
        self.state = state
        self.risk = risk
        self.executor = executor
        self.config = notify_config
        self.cache = cache
        # 手动平仓结算回调（pipeline._settle_closed），用于更新 streak/ED 统计
        self.settle_cb = settle_cb
        # 持久化回调（pipeline.save_positions），手动平仓后立即落盘防崩溃双结算（R3-P0-3）
        self.persist_cb = persist_cb
        self.token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
        self.chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()

    @property
    def can_run(self) -> bool:
        """启用命令 + token + chat_id 白名单齐全."""
        return bool(self.config.commands_enabled and self.token and self.chat_id)

    async def _reply(self, text: str) -> None:
        await send_telegram_message(self.token, self.chat_id, text, self.config.timeout_sec)

    # ── 命令分派（与网络解耦，便于测试）──────────────────────────────

    async def dispatch(self, text: str) -> str:
        """处理一条命令文本，返回给用户的回执文本."""
        cmd = text.strip().split()[0].lower().split("@")[0] if text.strip() else ""

        if cmd in ("/status", "/positions"):
            return await build_status_summary(self.state, self.risk, executor=self.executor, cache=self.cache)
        if cmd == "/help":
            return _HELP
        if cmd == "/pause":
            self.state.paused = True
            LOG.info("命令: 暂停开新仓")
            return "⏸️ 已暂停开新仓（退出/风控照常运行）。/resume 恢复"
        if cmd == "/resume":
            self.state.paused = False
            LOG.info("命令: 恢复开新仓")
            return "▶️ 已恢复开新仓"
        if cmd == "/flatten":
            return await self._flatten_all()
        if cmd == "/close":
            parts = text.split()
            if len(parts) < 2:
                return "用法: /close SYMBOL"
            return await self._close_one(parts[1].upper())
        if cmd.startswith("/"):
            return f"未知命令 {cmd}\n{_HELP}"
        return ""  # 非命令消息忽略

    async def _flatten_all(self) -> str:
        positions = list(self.state.positions.values())
        if not positions:
            return "无持仓可平"
        LOG.warning("命令: /flatten 平掉全部 %d 个持仓", len(positions))
        done, failed = [], []
        for pos in positions:
            ok, fill_price = await self.executor.submit_exit(pos, "手动/flatten", self.state)
            if ok:
                pos.exit_reason = "手动/flatten"
                self._settle(pos, fill_price)
                self.state.positions.pop(pos.symbol, None)
                done.append(pos.symbol)
            else:
                failed.append(pos.symbol)
        if done:
            self._persist()  # 立即落盘，防崩溃后 sync 双结算（R3-P0-3）
        msg = f"🧹 平仓完成: {', '.join(done) or '无'}"
        if failed:
            msg += f"\n⚠️ 未确认成交: {', '.join(failed)}"
        return msg

    async def _close_one(self, symbol: str) -> str:
        pos = self.state.positions.get(symbol)
        if pos is None:
            return f"无持仓: {symbol}"
        ok, fill_price = await self.executor.submit_exit(pos, "手动/close", self.state)
        if ok:
            pos.exit_reason = "手动/close"
            self._settle(pos, fill_price)
            self.state.positions.pop(symbol, None)
            self._persist()  # 立即落盘（R3-P0-3）
            return f"✅ 已平仓 {symbol}"
        return f"⚠️ {symbol} 平仓未确认成交（可能未连接或未成交）"

    def _persist(self) -> None:
        if self.persist_cb is not None:
            try:
                self.persist_cb()
            except Exception:
                LOG.debug("手动平仓持久化回调失败", exc_info=True)

    def _settle(self, pos, fill_price: float) -> None:
        """手动平仓后结算 streak/ED 统计（复用 pipeline._settle_closed）."""
        if self.settle_cb is None:
            return
        try:
            px = fill_price if fill_price > 0 else pos.entry_price
            self.settle_cb(pos, px)
        except Exception:
            LOG.debug("手动平仓结算回调失败", exc_info=True)

    # ── long-poll 主循环 ──────────────────────────────────────────

    async def run(self, stop: asyncio.Event) -> None:
        if not self.config.commands_enabled:
            LOG.info("命令监听: 已在配置中禁用")
            return
        if not self.token:
            LOG.info("命令监听: 未配置 TELEGRAM_BOT_TOKEN，禁用")
            return
        if not self.chat_id:
            LOG.error("命令监听: 未配置 TELEGRAM_CHAT_ID，出于安全拒绝启动")
            return

        LOG.info("命令监听: 已启动 (chat_id 白名单=%s)", self.chat_id)
        offset = 0
        base = f"https://api.telegram.org/bot{self.token}"
        async with httpx.AsyncClient(timeout=_POLL_TIMEOUT + 10) as client:
            while not stop.is_set():
                try:
                    resp = await client.get(
                        f"{base}/getUpdates",
                        params={"offset": offset, "timeout": _POLL_TIMEOUT},
                    )
                    updates = resp.json().get("result", []) if resp.status_code == 200 else []
                except Exception as e:
                    LOG.debug("命令监听 getUpdates 异常: %s", e)
                    updates = []
                    try:
                        await asyncio.wait_for(stop.wait(), timeout=3.0)
                    except asyncio.TimeoutError:
                        pass

                for upd in updates:
                    offset = max(offset, upd.get("update_id", 0) + 1)
                    await self._handle_update(upd)

        LOG.info("命令监听: 已停止")

    async def _handle_update(self, upd: dict) -> None:
        msg = upd.get("message") or upd.get("edited_message") or {}
        chat = str(msg.get("chat", {}).get("id", ""))
        text = msg.get("text", "") or ""
        # 白名单：只认配置的 chat_id
        if chat != self.chat_id:
            LOG.debug("命令监听: 忽略非白名单 chat_id=%s", chat)
            return
        if not text:
            return
        try:
            reply = await self.dispatch(text)
        except Exception:
            LOG.exception("命令处理异常: %s", text)
            reply = "⚠️ 命令处理出错"
        if reply:
            await self._reply(reply)

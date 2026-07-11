"""账户/系统状态摘要 — 供启动通知与 /status 命令复用.

英文文本，与现有 Telegram 通知风格一致。构造过程对每个字段做降级，
任何取值失败都不抛异常（降级为 —）。
"""

from __future__ import annotations

import logging

from src.runtime.clock import is_nyse_trading_day, is_regular_session_open_at, now_et

LOG = logging.getLogger(__name__)

_WD = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


def _money(x) -> str:
    try:
        return f"${float(x):,.2f}"
    except (TypeError, ValueError):
        return "—"


def _calendar_line(et) -> str:
    wd = et.weekday()
    name = _WD[wd]
    if wd >= 5:
        return f"Non-trading day: weekend ({name})"
    if not is_nyse_trading_day(et.date()):
        return f"Non-trading day: holiday ({name})"
    if is_regular_session_open_at(et):
        return f"Trading day ({name}, regular session)"
    return f"Trading day ({name}, outside regular hours)"


async def build_status_summary(state, risk, *, connected: bool | None = None) -> str:
    """构造多行状态摘要文本.

    Args:
        state: RuntimeState
        risk: RiskManager（用于取净值 / PDT）
        connected: 覆盖连接状态显示；None 时用 state.connected
    """
    lines: list[str] = []
    try:
        et = now_et()
        lines.append(f"🕐 US/Eastern: {et.strftime('%Y-%m-%d %H:%M:%S %Z')}")
        lines.append(f"📅 {_calendar_line(et)}")
    except Exception:
        lines.append("🕐 US/Eastern: —")

    is_conn = state.connected if connected is None else connected
    mode = getattr(getattr(state, "settings", None), "connection", None)
    mode_str = getattr(mode, "mode", "?") if mode else "?"
    lines.append("=" * 30)
    lines.append("✅ IBKR connected" if is_conn else "⚠️ IBKR disconnected")

    # ── 账户 ──
    equity = None
    try:
        equity = await risk._get_equity(state)
    except Exception:
        LOG.debug("summary: equity 取值失败", exc_info=True)
    day_pnl = None
    try:
        if state.day_start_equity and equity is not None:
            day_pnl = equity - state.day_start_equity
    except Exception:
        pass

    lines.append(f"📊 Account (mode={mode_str}):")
    lines.append(f"  Net liquidation: {_money(equity)}")
    lines.append(f"  Day start: {_money(state.day_start_equity) if state.day_start_equity else '—'}")
    lines.append(f"  Daily P&L: {_money(day_pnl)}")

    # ── 持仓 ──
    positions = getattr(state, "positions", {}) or {}
    lines.append("")
    lines.append(f"💼 Positions ({len(positions)}):")
    for sym in sorted(positions)[:20]:
        p = positions[sym]
        lines.append(f"  • {sym} [{p.strategy}] x{p.shares} @{p.entry_price:.2f} stop {p.stop_price:.2f}")
    if len(positions) > 20:
        lines.append(f"  … {len(positions) - 20} more")

    # ── 风控/PDT ──
    lines.append("")
    dtr = None
    try:
        dtr = await risk._day_trades_remaining(state)
    except Exception:
        pass
    lines.append("🔄 Risk:")
    if dtr is None:
        dtr_str = "—"
    elif dtr >= 999:
        dtr_str = "unlimited (≥$25k or PDT off)"
    else:
        dtr_str = str(dtr)
    lines.append(f"  PDT day-trades remaining: {dtr_str}")
    lines.append(f"  Streak: {state.streak} (size×{getattr(state, 'r7_size_mult', 1.0):.2f})")
    lines.append(f"  VIX: {state.vix:.1f}" if state.vix else "  VIX: —")
    flags = []
    if getattr(state, "risk_halted", False):
        flags.append("R2-HALTED")
    if getattr(state, "vix_halved", False):
        flags.append("VIX-HALVED")
    if getattr(state, "paused", False):
        flags.append("PAUSED")
    lines.append(f"  Flags: {', '.join(flags) if flags else 'none'}")

    # ── 候选池 / 排队 ──
    pool = getattr(state, "candidate_pool", None)
    pool_n = len(pool.candidates) if pool is not None and hasattr(pool, "candidates") else 0
    lines.append(f"  Candidates: {pool_n} | Pending queue: {len(getattr(state, 'pending_queue', []))}")
    lines.append("=" * 30)
    return "\n".join(lines)

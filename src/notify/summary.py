"""账户/系统状态摘要 — 供启动通知与 /status 命令复用.

中文文本。构造过程对每个字段做降级，任何取值失败都不抛异常（降级为 —）。
"""

from __future__ import annotations

import logging

from src.runtime.clock import is_nyse_trading_day, is_regular_session_open_at, now_et

LOG = logging.getLogger(__name__)

_WD = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")


def _money(x) -> str:
    try:
        return f"${float(x):,.2f}"
    except (TypeError, ValueError):
        return "—"


def _qty(x) -> str:
    """股数格式化：整数不带小数，碎股保留最多 4 位有效小数."""
    try:
        v = float(x)
    except (TypeError, ValueError):
        return str(x)
    if abs(v - round(v)) < 1e-9:
        return str(int(round(v)))
    return f"{v:.4f}".rstrip("0").rstrip(".")


def _calendar_line(et) -> str:
    wd = et.weekday()
    name = _WD[wd]
    if wd >= 5:
        return f"非交易日：周末（美东{name}）"
    if not is_nyse_trading_day(et.date()):
        return f"非交易日：假日（美东{name}）"
    if is_regular_session_open_at(et):
        return f"交易日（美东{name}，常规时段内）"
    return f"交易日（美东{name}，常规时段外）"


async def build_status_summary(state, risk, *, executor=None, cache=None, connected: bool | None = None) -> str:
    """构造多行状态摘要文本（中文）.

    Args:
        state: RuntimeState
        risk: RiskManager（用于取净值 / PDT）
        executor: OrderExecutor（可选，用于查 IBKR 账户实际持仓）
        cache: DailyBarCache（可选，现价取不到时回退最后收盘价）
        connected: 覆盖连接状态显示；None 时用 state.connected
    """
    lines: list[str] = []
    try:
        et = now_et()
        lines.append(f"🕐 美东时间：{et.strftime('%Y-%m-%d %H:%M:%S %Z')}")
        lines.append(f"📅 {_calendar_line(et)}")
    except Exception:
        lines.append("🕐 美东时间：—")

    is_conn = state.connected if connected is None else connected
    mode = getattr(getattr(state, "settings", None), "connection", None)
    mode_str = getattr(mode, "mode", "?") if mode else "?"
    lines.append("=" * 30)
    lines.append("✅ IBKR 已连接" if is_conn else "⚠️ IBKR 未连接")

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

    lines.append(f"📊 账户（模式={mode_str}）：")
    lines.append(f"  净值: {_money(equity)}")
    lines.append(f"  当日起始: {_money(state.day_start_equity) if state.day_start_equity else '—'}")
    lines.append(f"  今日盈亏: {_money(day_pnl)}")

    # ── 持仓（按 IBKR 真实持仓拆分：常规仓由系统管理 / ETF 排除不交易）──
    positions = getattr(state, "positions", {}) or {}
    excluded = getattr(state, "excluded_symbols", frozenset())
    ib_pos = []
    if executor is not None:
        try:
            ib_pos = await executor.fetch_ib_positions(state)
        except Exception:
            ib_pos = []

    regular = [r for r in ib_pos if r["symbol"] not in excluded]
    etf = [r for r in ib_pos if r["symbol"] in excluded]

    # 现价缺失（休市/paper frozen）时，回退缓存最后收盘价
    if cache is not None:
        for r in ib_pos:
            if not r.get("market_price"):
                try:
                    df = await cache.get_bars(r["symbol"], lookback_days=5)
                    if df is not None and not df.empty:
                        r["market_price"] = float(df["close"].iloc[-1])
                except Exception:
                    pass

    def _px_str(r) -> str:
        px = r.get("market_price")
        return f" 现价{px:.2f}" if px else ""

    lines.append("")
    lines.append(f"💼 账户持仓（{len(regular)} 个，系统管理）：")
    for r in sorted(regular, key=lambda x: x["symbol"])[:20]:
        sym = r["symbol"]
        managed = positions.get(sym)
        if managed is not None:
            lines.append(f"  • {sym} {_qty(r['qty'])}股 @成本{r['avg_cost']:.2f}{_px_str(r)} 止损{managed.stop_price:.2f}")
        else:
            lines.append(f"  • {sym} {_qty(r['qty'])}股 @成本{r['avg_cost']:.2f}{_px_str(r)}")
    if not regular:
        lines.append("  （无 / 未连接）")

    lines.append("")
    lines.append(f"📥 ETF 持仓（{len(etf)} 个，不交易）：")
    for r in sorted(etf, key=lambda x: x["symbol"])[:20]:
        lines.append(f"  • {r['symbol']} {_qty(r['qty'])}股 @成本{r['avg_cost']:.2f}{_px_str(r)}")
    if not etf:
        lines.append("  （无）")

    # ── 风控/PDT ──
    lines.append("")
    dtr = None
    try:
        dtr = await risk._day_trades_remaining(state)
    except Exception:
        pass
    lines.append("🔄 风控：")
    if dtr is None:
        dtr_str = "—"
    elif dtr >= 999:
        dtr_str = "无限制（≥$25k 或 PDT 关闭）"
    else:
        dtr_str = str(dtr)
    lines.append(f"  PDT 剩余日内交易: {dtr_str}")
    lines.append(f"  连胜/连亏: {state.streak}（仓位×{getattr(state, 'r7_size_mult', 1.0):.2f}）")
    lines.append(f"  VIX: {state.vix:.1f}" if state.vix else "  VIX: —")
    flags = []
    if getattr(state, "risk_halted", False):
        flags.append("R2熔断")
    if getattr(state, "vix_halved", False):
        flags.append("VIX减半")
    if getattr(state, "paused", False):
        flags.append("已暂停")
    lines.append(f"  状态标志: {'、'.join(flags) if flags else '正常'}")

    # ── 候选池 / 排队 ──
    pool = getattr(state, "candidate_pool", None)
    pool_n = len(pool.candidates) if pool is not None and hasattr(pool, "candidates") else 0
    lines.append(f"  候选池: {pool_n} | 排队信号: {len(getattr(state, 'pending_queue', []))}")
    lines.append("=" * 30)
    return "\n".join(lines)

"""IBKR 订单执行 — 限价单 + 滑点模拟 + 重试撤单 + 持仓同步.

设计文档 §1.3 / §3.2：
- Paper 成交乐观 → 买入限价加 0.2% 滑点
- 限价单尝试 3 次后撤单，标记该标的当日不重试
"""

from __future__ import annotations

import asyncio
import logging

from src.config.settings import RiskConfig
from src.risk.manager import SizedOrder, _parse_day_trades_remaining
from src.runtime.clock import now_et
from src.strategy.base import Position

LOG = logging.getLogger(__name__)

# 每次限价挂单后等待成交的秒数
_FILL_WAIT_SEC = 20
_MAX_ATTEMPTS = 3


class OrderExecutor:
    """IBKR 订单执行器."""

    # P2-21: 平仓后冷却期（秒），防止同股票被反复建仓-平仓-建仓
    REENTRY_COOLDOWN_SEC = 1800  # 30 分钟

    def __init__(self, risk: RiskConfig, account_id: str = "") -> None:
        self.risk = risk
        # IBKR 账号（一个用户可管多账号；下单/持仓同步需指定）。
        # 为空时运行时从 state.account_id（managedAccounts 解析）取。
        self.account_id = account_id
        # 平仓冷却：{symbol: exit_timestamp}
        self._exit_cooldown: dict[str, float] = {}

    def _acct(self, state) -> str:
        """当前生效账户：优先配置，其次 state 解析的账户."""
        return self.account_id or getattr(state, "account_id", "") or ""

    # ── 建仓 ───────────────────────────────────────────────────────

    async def submit_entry(self, order: SizedOrder, state) -> Position | None:
        """提交限价买单，成交后返回 Position；失败返回 None 并标记当日不重试.

        dry-run（未连接 IBKR）时只记录日志，不返回持仓。
        """
        sig = order.signal
        sym = sig.symbol.upper()

        # 冷却检查：刚平仓的标的不立即重建（防幽灵成交→反复建仓-平仓循环）
        import time as _time
        _cooldown_until = self._exit_cooldown.get(sym)
        if _cooldown_until and _time.monotonic() < _cooldown_until:
            LOG.info("冷却期: %s 距上次平仓不足 %ds，跳过建仓", sym, self.REENTRY_COOLDOWN_SEC)
            state.no_retry_today.add(sym)
            return None

        # 交易排除名单：定投 ETF 等绝不建仓（gate 已拦，此处二次兜底）
        if sym in getattr(state, "excluded_symbols", frozenset()):
            LOG.warning("排除名单: 拒绝建仓 %s（定投标的，不参与交易）", sym)
            return None

        if state.ib is None or not state.connected:
            LOG.warning("[dry-run] 未连接 IBKR，跳过下单: %s x%d @~%.2f", sym, order.shares, sig.entry_price)
            return None

        try:
            from ib_async import LimitOrder

            from src.data.ibkr_data import _qualify_contract

            ib = state.ib
            contract = await _qualify_contract(ib, sym)
            if contract is None:
                LOG.warning("下单失败: %s 无法鉴定合约", sym)
                state.no_retry_today.add(sym)
                return None

            for attempt in range(1, _MAX_ATTEMPTS + 1):
                # 买入向上滑点，提高成交概率；对齐 IBKR 最小跳动防 Error 110
                raw_limit = sig.entry_price * (1.0 + self.risk.slippage_pct)
                limit_price = self._round_to_tick(raw_limit)
                lmt = LimitOrder("BUY", order.shares, limit_price,
                                 tif="DAY", outsideRth=False)
                _acct = self._acct(state)
                if _acct:
                    lmt.account = _acct
                trade = ib.placeOrder(contract, lmt)
                LOG.info("下单 %s BUY x%d @%.2f (第 %d/%d 次)", sym, order.shares, limit_price, attempt, _MAX_ATTEMPTS)

                filled = await self._await_fill(trade)
                if filled:
                    fill_price = self._fill_price(trade, limit_price)
                    # P2-21: 验证 IBKR 持仓真实存在（防幽灵成交）
                    if not await self._verify_position(ib, sym):
                        LOG.warning("幽灵成交: %s fill=%.2f 但 IBKR 无持仓，丢弃", sym, fill_price)
                        state.no_retry_today.add(sym)
                        return None
                    pos = Position(
                        symbol=sym,
                        strategy=sig.strategy,
                        shares=order.shares,
                        entry_price=fill_price,
                        stop_price=order.adjusted_stop,
                        entry_date=now_et().strftime("%Y-%m-%d"),
                        high_water_mark=fill_price,
                        r_unit=abs(fill_price - order.adjusted_stop),
                        account=self._acct(state),
                        meta=dict(sig.meta),
                    )
                    LOG.info("✓ 成交 %s x%d @%.2f stop=%.2f", sym, order.shares, fill_price, order.adjusted_stop)
                    return pos

                # 未成交 → 撤单重挂
                try:
                    ib.cancelOrder(lmt)
                except Exception:
                    pass
                LOG.info("%s 第 %d 次未成交，撤单", sym, attempt)

            # 3 次均未成交
            state.no_retry_today.add(sym)
            LOG.warning("✗ %s 尝试 %d 次未成交，当日不再重试", sym, _MAX_ATTEMPTS)
            return None

        except Exception as e:
            LOG.error("下单异常 %s: %s", sym, e)
            state.no_retry_today.add(sym)
            return None

    # ── 成交验证 ───────────────────────────────────────────────────

    async def _verify_position(self, ib, symbol: str, wait_sec: int = 3) -> bool:
        """成交后验证 IBKR 是否真的有该标的持仓（防幽灵成交 R3-P0-5）."""
        await asyncio.sleep(wait_sec)  # 给 IBKR 一点时间更新持仓列表
        try:
            positions = await ib.reqPositionsAsync()
            for p in positions:
                if p.contract.symbol.upper() == symbol.upper():
                    if float(p.position) > 0:
                        return True
            return False
        except Exception as e:
            LOG.debug("持仓验证失败 %s: %s", symbol, e)
            return True  # 无法验证时放行（不断连场景优先）

    # ── 平仓 ───────────────────────────────────────────────────────

    async def submit_exit(self, position: Position, reason: str, state, exit_shares: int | None = None,
                          live_price: float | None = None) -> tuple[bool, float]:
        """市价平仓（或部分减仓）.

        Args:
            live_price: 当前实时价，用于判断同日出场的亏损是否达阈值。
                       不传时同日出场默认放行（手动命令场景）。
        Returns:
            (是否成交, 成交价)。未成交时成交价为 0.0。
        """
        sym = position.symbol.upper()
        qty = exit_shares if exit_shares else position.shares

        # 账户隔离（核心安全防线）：持仓归属账户与当前账户不一致时绝不平仓，
        # 防止 paper 会话去平 live 遗留持仓（反之亦然）
        cur_acct = self._acct(state)
        pos_acct = getattr(position, "account", "") or ""
        if cur_acct and pos_acct != cur_acct:
            # 当前账户已知时：持仓账户不同 或 为空(无法核验的旧仓)→ 一律拒绝（R3-P0-4）
            LOG.error("账户隔离: 拒绝平仓 %s（持仓账户=%r ≠ 当前账户=%s）", sym, pos_acct, cur_acct)
            return False, 0.0

        # 交易排除名单：定投 ETF 等绝不平仓（最终安全防线，保护用户长期持有）
        if sym in getattr(state, "excluded_symbols", frozenset()):
            LOG.warning("排除名单: 拒绝平仓 %s（定投标的，不参与交易）", sym)
            return False, 0.0

        if state.ib is None or not state.connected:
            LOG.warning("[dry-run] 未连接 IBKR，跳过平仓: %s x%s (%s)", sym, qty, reason)
            return False, 0.0

        # 同日退出门控：亏损未达阈值或 DTR=0 时延迟到次日
        if position.entry_date and live_price is not None and live_price > 0:
            today = now_et().strftime("%Y-%m-%d")
            if position.entry_date == today:
                loss_pct = (live_price - position.entry_price) / position.entry_price
                if loss_pct > -self.risk.same_day_exit_loss_pct:
                    LOG.info("同日入场 %s 亏损 %.1f%% < %.0f%% 阈值，延迟到次日退出",
                             sym, loss_pct * 100, self.risk.same_day_exit_loss_pct * 100)
                    return False, 0.0
                # 亏损够但 DTR=0 → 仍延迟，防止烧穿最后配额
                remaining = await self._day_trades_remaining(state)
                if remaining is not None and remaining <= 0:
                    LOG.warning("同日入场 %s 亏损够阈值但 DTR=0，延迟到次日退出", sym)
                    return False, 0.0

        try:
            from ib_async import MarketOrder

            from src.data.ibkr_data import _qualify_contract

            ib = state.ib
            contract = await _qualify_contract(ib, sym)
            if contract is None:
                LOG.warning("平仓失败: %s 无法鉴定合约", sym)
                return False, 0.0

            # 先撤该标的所有在途单（止损/限价等），防止与本次市价平仓
            # 同时成交导致超卖（卖出数量超过实际持仓）
            await self._cancel_open_orders(ib, sym, state)

            order = MarketOrder("SELL", qty)
            if cur_acct:
                order.account = cur_acct
            trade = ib.placeOrder(contract, order)
            LOG.info("平仓 %s SELL x%s (%s)", sym, qty, reason)
            filled = await self._await_fill(trade, wait_sec=_FILL_WAIT_SEC)
            if not filled:
                # 超时未成交：撤单，防止残留市价单后续意外成交导致超卖（R2-P1-3）
                try:
                    ib.cancelOrder(order)
                except Exception:
                    pass
                LOG.warning("平仓未确认成交 %s x%s (%s)，已撤单", sym, qty, reason)
                return False, 0.0
            fill_price = self._fill_price(trade, 0.0)
            # P2-20: 退出滑点模拟——卖出成交价 × (1 - slippage)，与建仓对称
            if fill_price > 0:
                fill_price = fill_price * (1.0 - self.risk.slippage_pct)
            return True, fill_price
        except Exception as e:
            LOG.error("平仓异常 %s: %s", sym, e)
            return False, 0.0

    def record_exit_cooldown(self, symbol: str) -> None:
        """记录平仓冷却时间，防止同股票被立即重建."""
        import time as _time
        self._exit_cooldown[symbol.upper()] = _time.monotonic() + self.REENTRY_COOLDOWN_SEC

    # ── 持仓同步 ──────────────────────────────────────────────────

    async def fetch_ib_positions(self, state) -> list[dict]:
        """查询 IBKR 账户实际持仓（按 account_id 过滤），供展示/对账.

        用 reqPositionsAsync 取仓量/成本，并合并 ib.portfolio() 的现价（若有）。

        Returns:
            [{"symbol", "qty", "avg_cost", "market_price"}]；未连接或失败返回 []。
            market_price 取不到时为 None。
        """
        if state.ib is None or not state.connected:
            return []
        try:
            ib_positions = await state.ib.reqPositionsAsync()
        except Exception as e:
            LOG.debug("fetch_ib_positions 失败: %s", e)
            return []

        # 现价来自 portfolio（IBKR 推送缓存），按 symbol 建映射
        price_map: dict[str, float] = {}
        try:
            for item in state.ib.portfolio():
                px = float(getattr(item, "marketPrice", 0.0) or 0.0)
                if px > 0:
                    price_map[item.contract.symbol.upper()] = px
        except Exception:
            pass

        out: list[dict] = []
        _acct = self._acct(state)
        for p in ib_positions:
            qty = float(p.position)
            if qty == 0:
                continue
            if _acct and getattr(p, "account", "") != _acct:
                continue
            sym = p.contract.symbol.upper()
            out.append({
                "symbol": sym,
                "qty": qty,
                "avg_cost": float(getattr(p, "avgCost", 0.0) or 0.0),
                "market_price": price_map.get(sym),
                "_contract": p.contract,  # 供快照现价用（内部字段）
            })

        # portfolio 无现价（休市/未订阅）时，用行情快照补齐
        missing = [r for r in out if not r.get("market_price")]
        if missing:
            await self._fill_snapshot_prices(state, missing)

        for r in out:
            r.pop("_contract", None)  # 移除内部字段
        return out

    async def _fill_snapshot_prices(self, state, rows: list[dict]) -> None:
        """为缺现价的持仓请求行情快照（frozen），填 market_price."""
        try:
            ib = state.ib
            tickers = {}
            for r in rows:
                contract = r.get("_contract")
                if contract is None:
                    continue
                tickers[r["symbol"]] = ib.reqMktData(contract, "", True, False)  # snapshot=True
            await asyncio.sleep(2)  # 等快照回填
            for r in rows:
                t = tickers.get(r["symbol"])
                if t is None:
                    continue
                px = t.marketPrice()
                # marketPrice 可能 NaN；close 作兜底
                if px and px == px and px > 0:
                    r["market_price"] = float(px)
                else:
                    close = getattr(t, "close", None)
                    if close and close == close and close > 0:
                        r["market_price"] = float(close)
            for r in rows:
                contract = r.get("_contract")
                if contract is not None:
                    try:
                        ib.cancelMktData(contract)
                    except Exception:
                        pass
        except Exception as e:
            LOG.debug("快照现价获取失败: %s", e)

    async def sync_positions(self, state) -> list:
        """从 IBKR 同步实际持仓，校准本地 state.positions 的股数.

        只校准已知持仓的股数（不凭空新增 Position，因为本地维护了
        止损/策略等元数据）；IBKR 有而本地无的持仓仅告警。

        Returns:
            "消失的持仓" 列表（本地有但 IBKR 已无，已从 state.positions 移除）——
            供 pipeline 结算 streak/统计。
        """
        if state.ib is None or not state.connected:
            return []
        vanished: list = []
        try:
            ib = state.ib
            ib_positions = await ib.reqPositionsAsync()
            # 多账号时只保留目标账号的持仓（碎股：用 float）
            _acct = self._acct(state)
            ib_map = {
                p.contract.symbol.upper(): float(p.position)
                for p in ib_positions
                if float(p.position) != 0
                and (not _acct or getattr(p, "account", "") == _acct)
            }

            for sym, pos in list(state.positions.items()):
                ib_qty = ib_map.get(sym, 0.0)
                if ib_qty == 0:
                    LOG.warning("持仓同步: 本地有 %s 但 IBKR 已无，移除本地记录", sym)
                    import time as _time
                    self._exit_cooldown[sym] = _time.monotonic() + self.REENTRY_COOLDOWN_SEC
                    vanished.append(state.positions.pop(sym, None))
                elif abs(ib_qty - pos.shares) > 1e-9:
                    LOG.warning("持仓同步: %s 股数校准 %s → %s", sym, pos.shares, ib_qty)
                    pos.shares = ib_qty

            for sym, qty in ib_map.items():
                if sym not in state.positions:
                    if sym in getattr(state, "excluded_symbols", frozenset()):
                        LOG.debug("持仓同步: %s x%s 在排除名单（定投），忽略不动", sym, qty)
                    else:
                        LOG.warning("持仓同步: IBKR 有 %s x%s 但本地无记录（外部持仓，忽略）", sym, qty)
        except Exception as e:
            LOG.warning("持仓同步失败: %s", e)
        return [p for p in vanished if p is not None]

    # ── 辅助 ───────────────────────────────────────────────────────

    async def _await_fill(self, trade, wait_sec: int = _FILL_WAIT_SEC) -> bool:
        """轮询订单状态，成交返回 True."""
        for _ in range(wait_sec):
            await asyncio.sleep(1)
            status = trade.orderStatus.status
            if status == "Filled":
                return True
            if status in ("Cancelled", "ApiCancelled", "Inactive"):
                return False
        return trade.orderStatus.status == "Filled"

    @staticmethod
    def _fill_price(trade, fallback: float) -> float:
        """取成交均价，无则用限价兜底."""
        avg = getattr(trade.orderStatus, "avgFillPrice", 0) or 0
        return float(avg) if avg > 0 else fallback

    @staticmethod
    def _round_to_tick(price: float) -> float:
        """对齐 IBKR 最小价格跳动，防止 Error 110 (价格不符合最小变动单位).

        美股常规规则：>= $1.00 的股票最小跳动 $0.01；< $1.00 的为 $0.0001。
        """
        if price >= 1.0:
            return round(price, 2)
        return round(price, 4)

    async def _day_trades_remaining(self, state) -> int | None:
        """查询 IBKR 剩余日内交易次数，用于同日退出 DTR 保护."""
        try:
            summary = await state.ib.accountSummaryAsync()
            _acct = self._acct(state)
            raw = None
            for row in summary:
                if row.tag != "DayTradesRemaining":
                    continue
                if _acct and getattr(row, "account", "") not in ("", _acct):
                    continue
                raw = row.value
                break
            return _parse_day_trades_remaining(raw)
        except Exception:
            return None

    async def _cancel_open_orders(self, ib, symbol: str, state=None) -> None:
        """撤销某标的的全部在途单（成交前状态），用于强平前清场防超卖."""
        await asyncio.sleep(0)  # P2-5: 排空 ib_async 回调，避免读到过时 openTrades
        try:
            open_trades = ib.openTrades()
        except Exception as e:
            LOG.debug("获取在途单失败 %s: %s", symbol, e)
            return

        _acct = self._acct(state) if state else ""
        cancelled = 0
        for trade in open_trades:
            try:
                if trade.contract.symbol.upper() != symbol:
                    continue
                # P1-1: 多账号同 Gateway 时只撤销本账户在途单
                if _acct and getattr(trade.order, "account", "") not in ("", _acct):
                    continue
                status = trade.orderStatus.status
                if status in ("Filled", "Cancelled", "ApiCancelled", "Inactive"):
                    continue
                ib.cancelOrder(trade.order)
                cancelled += 1
            except Exception as e:
                LOG.debug("撤单失败 %s: %s", symbol, e)
        if cancelled:
            LOG.info("平仓前撤销 %s 在途单 %d 笔", symbol, cancelled)
            await asyncio.sleep(1)  # 给 IBKR 一点时间处理撤单

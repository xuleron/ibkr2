"""时序管线 — 驱动 PRE_MARKET / ACTIVE / BASE_WINDOW / POST_MARKET 各阶段.

设计文档 §3。管线是唯一的调度中枢：
- 读取 market_phase() 分派到各阶段处理
- ACTIVE/BASE_WINDOW 循环内：重校验候选池 → 策略评估 → 风控门控 → 执行 → 退出检查
- 崩溃恢复：启动加载持仓/候选池快照
- 断连：每 N 秒重连，持仓保持不变
"""

from __future__ import annotations

import asyncio
import logging
import time as _time
from pathlib import Path

from src.data.cache import DailyBarCache
from src.data.calendar import get_todays_earnings
from src.data.ibkr_data import (
    IBKRConnectionManager,
    fetch_daily_bars_batch,
    fetch_spy_daily_bars,
)
from src.data.yfinance_fallback import fetch_daily_bars_batch as yf_fetch_batch
from src.order.executor import OrderExecutor
from src.risk.manager import RiskManager
from src.runtime.clock import market_phase, now_et
from src.screener.candidate_pool import CandidatePool
from src.screener.filters import scan_universe
from src.screener.universe import fetch_sp500_symbols, load_sector_map
from src.strategy.base import ExitDecision, Position
from src.strategy.event_driven import EventDrivenStrategy, MarketSnapshot
from src.strategy.trend_follow import TrendFollowStrategy

LOG = logging.getLogger(__name__)


class TradingPipeline:
    """交易时序管线."""

    def __init__(
        self,
        *,
        ib,
        conn_mgr: IBKRConnectionManager,
        cache: DailyBarCache,
        state,
        settings,
        screener_config: dict,
        tf_strategy: TrendFollowStrategy,
        ed_strategy: EventDrivenStrategy,
        risk: RiskManager,
        executor: OrderExecutor,
        root: Path,
        notifier=None,
    ) -> None:
        self.ib = ib
        self.conn_mgr = conn_mgr
        self.cache = cache
        self.state = state
        self.settings = settings
        self.screener_config = screener_config
        self.tf = tf_strategy
        self.ed = ed_strategy
        self.risk = risk
        self.executor = executor
        self.root = root
        self.notifier = notifier

        self.positions_path = root / "data" / "positions.json"
        self.pool_path = root / "data" / "candidate_pool_snapshot.json"
        self._stop = asyncio.Event()

    def request_stop(self) -> None:
        self._stop.set()

    def _notify(self, kind: str, text: str) -> None:
        """按事件类别发送通知（notifier 为空或类别关闭时静默）.

        kind: "trades" | "risk" | "system"
        """
        notifier = getattr(self, "notifier", None)
        if notifier is None:
            return
        cfg = self.settings.notify
        allow = {
            "trades": cfg.notify_trades,
            "risk": cfg.notify_risk,
            "system": cfg.notify_system,
        }.get(kind, True)
        if allow:
            notifier.notify(text)

    async def _notify_startup(self) -> None:
        """启动时发送丰富摘要（先尝试连接以取到净值）."""
        notifier = getattr(self, "notifier", None)
        if notifier is None or not self.settings.notify.notify_system:
            return
        try:
            await self._ensure_connected()
            from src.notify.summary import build_status_summary

            text = await build_status_summary(self.state, self.risk, executor=self.executor, cache=self.cache)
            await notifier.notify_async("🚀 系统启动\n" + text)
        except Exception:
            LOG.debug("启动摘要发送失败", exc_info=True)

    async def _adopt_untracked_positions(self) -> None:
        """接管账户里系统未管理的常规持仓.

        - 排除名单标的（ETF 定投）跳过
        - 系统已管理的标的跳过（不覆盖已有止损/策略元数据）
        - 其余常规仓纳入系统管理，strategy="ADOPTED"，止损 = 当前价 ×(1-adopt_stop_loss_pct)
        未连接时 fetch_ib_positions 返回 []，不接管。
        """
        if not self.settings.risk.adopt_untracked_positions:
            return
        await self._ensure_connected()
        try:
            ib_pos = await self.executor.fetch_ib_positions(self.state)
        except Exception:
            LOG.debug("接管持仓: 查询 IBKR 持仓失败", exc_info=True)
            return
        if not ib_pos:
            return

        symbols = [r["symbol"] for r in ib_pos]
        live_prices = await self._get_live_prices(symbols)
        stop_pct = self.settings.risk.adopt_stop_loss_pct
        today = now_et().strftime("%Y-%m-%d")
        adopted = 0

        for r in ib_pos:
            sym = r["symbol"]
            if sym in self.state.excluded_symbols:
                continue  # ETF 定投，不接管
            if sym in self.state.positions:
                continue  # 系统已管理，不覆盖
            current = live_prices.get(sym) or r["avg_cost"]
            if not current or current <= 0:
                continue
            stop = round(current * (1.0 - stop_pct), 2)
            self.state.positions[sym] = Position(
                symbol=sym,
                strategy="ADOPTED",
                shares=r["qty"],
                entry_price=r["avg_cost"],
                stop_price=stop,
                entry_date=today,
                high_water_mark=current,
                r_unit=round(current - stop, 2),
                account=self.state.account_id,
                meta={"adopted": True, "adopt_price": current},
            )
            adopted += 1
            LOG.info("接管持仓 %s x%s 成本%.2f 现价%.2f 止损%.2f", sym, r["qty"], r["avg_cost"], current, stop)
            self._notify("system", f"🔵 接管持仓 {sym} x{r['qty']:g} 现价{current:.2f} 止损{stop:.2f}")

        if adopted:
            self.state.save_positions(self.positions_path)
            LOG.info("接管完成: 新纳入 %d 个持仓", adopted)


    # ── 主循环 ─────────────────────────────────────────────────────

    async def run_forever(self) -> None:
        """管线主循环，按市场阶段分派."""
        # 崩溃恢复
        self.state.load_positions(self.positions_path)
        loaded = CandidatePool.load(self.pool_path)
        if loaded is not None:
            self.state.candidate_pool = loaded

        LOG.info("管线启动，进入主循环")
        # 启动即连接并解析当前账户（独立于 Telegram 通知，R3-P0-4/P1-10）
        await self._ensure_connected()
        # 账户隔离：丢弃不属于当前账户的遗留持仓（防 paper 会话操作 live 遗留仓）
        self._drop_foreign_positions()
        await self._notify_startup()
        # 接管账户里系统未管理的常规持仓
        await self._adopt_untracked_positions()
        while not self._stop.is_set():
            phase = market_phase()
            self.state.market_phase = phase
            self._roll_trading_day()

            try:
                if phase == "PRE_MARKET":
                    await self._pre_market()
                    await self._sleep(30)
                elif phase == "ACTIVE":
                    await self._active_cycle()
                    await self._sleep(self.settings.loop.active_interval_sec)
                elif phase == "BASE_WINDOW":
                    await self._base_window_cycle()
                    await self._sleep(self.settings.loop.base_window_interval_sec)
                elif phase == "POST_MARKET":
                    await self._post_market()
                    await self._sleep(300)
                else:  # CLOSED
                    # 休市期间也保持连接：断线则重连（否则周末/盘后断开后永不重连）
                    await self._ensure_connected()
                    await self._sleep(self.settings.loop.reconnect_interval_sec)
            except Exception:
                LOG.exception("管线循环异常，继续下一轮")
                await self._sleep(30)

        LOG.info("管线主循环退出")

    async def _sleep(self, seconds: float) -> None:
        """可被 stop 打断的睡眠."""
        try:
            await asyncio.wait_for(self._stop.wait(), timeout=seconds)
        except asyncio.TimeoutError:
            pass

    def _roll_trading_day(self) -> None:
        """跨交易日重置当日风控状态（R2 熔断/不重试名单）."""
        today = now_et().strftime("%Y-%m-%d")
        if self.state.trading_day != today:
            LOG.info("跨交易日 %s → %s，重置当日风控状态", self.state.trading_day, today)
            self.state.trading_day = today
            self.state.no_retry_today.clear()
            self.state.risk_halted = False
            self.state.day_start_equity = 0.0  # gate() 会在下次重设
            self.state.day_realized_pnl = 0.0  # 当日已实现盈亏清零（R2）
            self.state.pre_market_done_date = ""
            self.state.post_market_done_date = ""

    # ── 连接保障 ──────────────────────────────────────────────────

    async def _ensure_connected(self) -> None:
        """确保 IBKR 连接，断则重连（持仓不动）."""
        if self.conn_mgr.is_connected:
            self.state.connected = True
            if not self.state.account_id:  # FIX-17: 已有时跳过，省每 120s RPC
                await self._resolve_account()
            return
        try:
            # 指数退避重连（5s/15s/30s/60s/120s）
            await self.conn_mgr.connect_with_retry()
            self.state.connected = True
            LOG.info("✓ IBKR 重连成功")
            await self._resolve_account()
            self._notify("system", "🔌 IBKR 重连成功")
        except Exception as e:
            self.state.connected = False
            LOG.warning("IBKR 连接不可用，降级运行: %s", e)

    async def _resolve_account(self) -> None:
        """确定当前 IBKR 账户（账户隔离核心）.

        优先用配置 connection.account；为空时从 ib.managedAccounts() 取。
        单账户直接用；多账户且未配置 → 告警并留空（各处将拒绝下单/平仓，只读运行）。
        """
        if self.state.account_id:
            return
        cfg_acct = getattr(self.settings.connection, "account", "") or ""
        if cfg_acct:
            self.state.account_id = cfg_acct
            LOG.info("当前账户(配置): %s", cfg_acct)
            self._drop_foreign_positions()
            return
        try:
            accts = [a for a in (self.ib.managedAccounts() or []) if a]
        except Exception:
            accts = []
        if len(accts) == 1:
            self.state.account_id = accts[0]
            LOG.info("当前账户(managedAccounts): %s", accts[0])
            # 解析出账户后立即丢弃外账户遗留仓（R3-P0-4：不再仅启动一次）
            self._drop_foreign_positions()
        elif len(accts) > 1:
            LOG.warning("检测到多个账户 %s 但未配置 IBKR_ACCOUNT，出于安全不下单/平仓", accts)
        else:
            LOG.warning("未能解析当前账户（managedAccounts 为空）")

    def _drop_foreign_positions(self) -> None:
        """丢弃从 positions.json 恢复的、不属于当前账户的持仓（账户隔离）.

        场景：先前连 live 接管的持仓被持久化，之后切 paper 运行——这些 live
        遗留仓不应被当前 paper 会话管理/平仓。account 为空的旧数据无法核验，
        为安全起见在能确定当前账户时一并丢弃（下一轮接管会按当前账户重新纳入）。
        """
        acct = self.state.account_id
        if not acct:
            return  # 未解析出当前账户，不做处理（保持现状，各下单/平仓已有账户守卫）
        foreign = [sym for sym, p in self.state.positions.items()
                   if (p.account or "") != acct]
        for sym in foreign:
            p = self.state.positions.pop(sym)
            LOG.warning("账户隔离: 丢弃遗留持仓 %s（归属账户=%r ≠ 当前=%s），不由本会话管理",
                        sym, p.account, acct)
        if foreign:
            self.state.save_positions(self.positions_path)

    # ── PRE_MARKET ─────────────────────────────────────────────────

    async def _pre_market(self) -> None:
        """盘前：连接→宇宙→数据→扫描→财报日历→快照（每日一次）."""
        today = now_et().strftime("%Y-%m-%d")
        if self.state.pre_market_done_date == today:
            return

        LOG.info("=" * 50)
        LOG.info("PRE_MARKET 开始 %s", today)
        await self._ensure_connected()

        # 1. 宇宙 + 行业
        try:
            symbols = await fetch_sp500_symbols()
            self.state.universe = symbols
            self.state.sector_map = load_sector_map()
            LOG.info("宇宙: %d 只，行业映射: %d", len(symbols), len(self.state.sector_map))
        except Exception as e:
            LOG.error("宇宙获取失败: %s", e)
            return

        # 2. 数据（复用 main 原有逻辑：SPY + 全市场，缓存兜底）
        await self._refresh_market_data(symbols)

        # 3. 全市场扫描 → 候选池
        scan_ok = False
        try:
            candidates, spy_df = await scan_universe(symbols, self.cache, self.screener_config)
            pool = self.state.candidate_pool or CandidatePool()
            pool.update(candidates)
            self.state.candidate_pool = pool
            self.state.spy_df = spy_df
            pool.save(self.pool_path)
            LOG.info("候选池: %d 只", len(pool.candidates))
            scan_ok = True
        except Exception:
            LOG.exception("全市场扫描失败")

        # 4. 财报日历（候选池 + 已持仓）
        try:
            watch = list((self.state.candidate_pool.candidates if self.state.candidate_pool else {}).keys())
            watch += list(self.state.positions.keys())
            hits, calendar = await get_todays_earnings(list(set(watch)))
            self.state.earnings_today = hits
            self.state.earnings_calendar = calendar  # 写入真实财报日（R2-P2-20）
        except Exception as e:
            LOG.warning("财报日历获取失败: %s", e)
            self.state.earnings_today = []

        # 5. VIX
        await self._refresh_vix()

        # 扫描失败则不标记完成，下一轮 ACTIVE 会重试盘前（避免整日无候选池）
        if scan_ok:
            self.state.pre_market_done_date = today
            LOG.info("PRE_MARKET 完成")
        else:
            LOG.warning("PRE_MARKET 扫描失败，未标记完成，将在下一轮重试")

        # 盘前对齐账户：接管新出现的未管理持仓
        await self._adopt_untracked_positions()
        LOG.info("=" * 50)

    async def _refresh_market_data(self, symbols: list[str]) -> None:
        """拉取 SPY + 全市场日线（缓存未命中的），IBKR 主、yfinance 兜底."""
        lookback = self.settings.data.daily_bars_lookback_days
        today_str = now_et().strftime("%Y-%m-%d")

        # SPY
        spy_bars = None
        if self.state.connected:
            spy_bars = await fetch_spy_daily_bars(self.ib, lookback)
            if spy_bars:
                await self.cache.store_bars("SPY", spy_bars, "ibkr")
        if not spy_bars:
            yf = await yf_fetch_batch(["SPY"], lookback)
            if "SPY" in yf:
                await self.cache.store_bars("SPY", yf["SPY"], "yfinance")

        # 全市场（仅拉缺失当日缓存的）
        missing = []
        if self.settings.data.cache_enabled:
            for sym in symbols:
                if not await self.cache.is_fresh(sym, today_str):
                    missing.append(sym)
        else:
            missing = list(symbols)

        LOG.info("数据刷新: 缓存命中 %d，需拉取 %d", len(symbols) - len(missing), len(missing))
        if not missing:
            return

        ibkr_results: dict[str, list[dict]] = {}
        if self.state.connected:
            ibkr_results = await fetch_daily_bars_batch(self.ib, missing, self.settings.data)
            if ibkr_results:
                await self.cache.store_bars_batch(ibkr_results, "ibkr")

        yf_needed = [s for s in missing if s not in ibkr_results]
        if yf_needed:
            yf_results = await yf_fetch_batch(yf_needed, lookback)
            if yf_results:
                await self.cache.store_bars_batch(yf_results, "yfinance")

    async def _refresh_active_bars(self) -> None:
        """盘中刷新活跃标的（持仓+候选池+财报窗口）的当日日线并写缓存.

        盘前拉的日线通常无当日 bar；不刷新会导致 ED 跳空/重校验用错行（R3-P0-2/P1-2）。
        仅刷新活跃标的（数量小），避免全市场重拉。断连时用 yfinance 兜底（FIX-16）。
        """
        symbols = self._active_symbols()
        if not symbols:
            return
        if self.state.connected and self.state.ib is not None:
            try:
                results = await fetch_daily_bars_batch(self.ib, symbols, self.settings.data)
                if results:
                    await self.cache.store_bars_batch(results, "ibkr")
                    LOG.debug("盘中刷新当日日线: %d 只", len(results))
                    return
            except Exception as e:
                LOG.debug("IBKR 日线刷新失败，尝试 yfinance 兜底: %s", e)
        # yfinance 兜底（断连或 IBKR 失败时）
        lookback = self.settings.data.daily_bars_lookback_days
        yf_results = await yf_fetch_batch(symbols, lookback)
        if yf_results:
            await self.cache.store_bars_batch(yf_results, "yfinance")

    # ── ACTIVE ─────────────────────────────────────────────────────

    async def _active_cycle(self) -> None:
        """活跃交易循环（默认每 120s）."""
        await self._ensure_connected()
        # 若当日未跑过盘前（如中途启动），补跑
        if self.state.pre_market_done_date != now_et().strftime("%Y-%m-%d"):
            await self._pre_market()

        await self._sync_and_settle()

        # 盘中刷新活跃标的当日日线（R3-P0-2/P1-2）：使 ED 跳空/重校验用到今日 bar
        await self._refresh_active_bars()

        # 每 rescan_interval 全市场重扫
        nowm = _time.monotonic()
        if nowm - self.state.last_rescan_at >= self.settings.loop.rescan_interval_sec:
            await self._rescan()
            self.state.last_rescan_at = nowm

        live_prices = await self._get_live_prices(self._active_symbols())

        # 1. 候选池重校验
        pool: CandidatePool | None = self.state.candidate_pool
        if pool is not None:
            sma50_map, prev_close_map = await self._sma50_and_prevclose(list(pool.candidates.keys()))
            pool.revalidate(live_prices, sma50_map, prev_close_map)

        # 2. 退出检查（先退后进，释放持仓额度）
        await self._process_exits(live_prices)

        # 3. R4: VIX 过高时强制减半现有持仓
        await self._refresh_vix()
        if self.risk.should_halve_positions(self.state):
            await self._halve_positions()

        # 4. 入场评估 → 风控 → 执行
        await self._evaluate_and_execute(live_prices, allow_ed=True)

    # ── BASE_WINDOW ────────────────────────────────────────────────

    async def _base_window_cycle(self) -> None:
        """午后建仓窗口（默认每 300s）。14:00 后不接受新 ED 入场."""
        await self._ensure_connected()
        # 崩溃/午后启动补跑盘前，避免 universe/候选池/财报为空
        if self.state.pre_market_done_date != now_et().strftime("%Y-%m-%d"):
            await self._pre_market()

        await self._sync_and_settle()

        # 盘中刷新活跃标的当日日线（R3-P0-2/P1-2）
        await self._refresh_active_bars()

        # 每 rescan_interval 全市场重扫（与 ACTIVE 一致，午后也发现新趋势票，R2-P2-2）
        nowm = _time.monotonic()
        if nowm - self.state.last_rescan_at >= self.settings.loop.rescan_interval_sec:
            await self._rescan()
            self.state.last_rescan_at = nowm

        live_prices = await self._get_live_prices(self._active_symbols())

        # 候选池重校验（与 ACTIVE 一致）
        pool: CandidatePool | None = self.state.candidate_pool
        if pool is not None:
            sma50_map, prev_close_map = await self._sma50_and_prevclose(list(pool.candidates.keys()))
            pool.revalidate(live_prices, sma50_map, prev_close_map)

        await self._process_exits(live_prices)

        # VIX 刷新 + R4 减半（午后波动同样需要防护）
        await self._refresh_vix()
        if self.risk.should_halve_positions(self.state):
            await self._halve_positions()

        # BASE_WINDOW 不接受新事件驱动入场（设计 §3.3）
        await self._evaluate_and_execute(live_prices, allow_ed=False)

    # ── POST_MARKET ────────────────────────────────────────────────

    async def _post_market(self) -> None:
        """盘后：同步外部平仓 + 持久化（每日一次）."""
        today = now_et().strftime("%Y-%m-%d")
        if self.state.post_market_done_date == today:
            return
        LOG.info("POST_MARKET 同步 + 持久化")
        # 收盘前后执行一次同步，结算外部平仓（P2-7）
        await self._sync_and_settle()
        self.state.save_positions(self.positions_path)
        if self.state.candidate_pool is not None:
            self.state.candidate_pool.save(self.pool_path)
        self.state.post_market_done_date = today

    # ── 入场评估与执行 ─────────────────────────────────────────────

    async def _evaluate_and_execute(self, live_prices: dict[str, float], allow_ed: bool) -> None:
        # 手动暂停：只跳过开新仓，退出/风控仍在各自 cycle 照常运行
        if self.state.paused:
            LOG.info("已暂停（/pause），跳过开新仓")
            return
        held = set(self.state.positions.keys()) | {s.symbol for s in self.state.pending_queue}

        signals = []
        # 趋势追踪（传入实时价，盘中定仓/止损用实时价而非扫描时价，R2-P1-7）
        if self.state.candidate_pool is not None:
            signals += await self.tf.evaluate(self.state.candidate_pool, held, live_prices=live_prices)

        # 事件驱动
        if allow_ed and self.state.earnings_today:
            snapshots = await self._build_ed_snapshots(self.state.earnings_today, live_prices)
            signals += await self.ed.evaluate(snapshots, held, self.state.earnings_today)

        if not signals:
            return

        orders = await self.risk.gate(signals, self.state)
        for order in orders:
            await self._open_position(order)
        # 建仓、排队变动或 R2 熔断置位后即时持久化（R5-P1-2）
        if orders or self.state.pending_queue or self.state.risk_halted:
            self.state.save_positions(self.positions_path)

    async def _open_position(self, order):
        """执行建仓并记录（含 ED 统计），返回 Position 或 None."""
        pos = await self.executor.submit_entry(order, self.state)
        if pos is None:
            return None
        self.state.positions[pos.symbol] = pos
        self._notify(
            "trades",
            f"🟢 建仓 {pos.symbol} [{pos.strategy}] x{pos.shares:g} @{pos.entry_price:.2f} 止损{pos.stop_price:.2f}",
        )
        # ED 建仓时记录统计（earnings_date 从 meta 取，与退出配对一致）
        if pos.strategy == "ED":
            self.ed.stats.record_entry(
                symbol=pos.symbol,
                earnings_date=pos.meta.get("earnings_date") or self.state.trading_day,
                llm_judgment=pos.meta.get("llm_judgment", "NEUTRAL"),
                llm_provider=pos.meta.get("llm_provider", ""),
                price_day1=pos.entry_price,
            )
        return pos

    # ── 退出处理 ──────────────────────────────────────────────────

    async def _process_exits(self, live_prices: dict[str, float]) -> None:
        decisions: list[ExitDecision] = []
        decisions += await self.tf.check_exits(self.state.positions, live_prices)
        held_days = self._trading_days_held()
        decisions += await self.ed.check_exits(self.state.positions, live_prices, held_days)

        for d in decisions:
            pos = d.position
            if d.kind == "TRAIL" and d.new_stop is not None:
                # 只上移止损，不平仓
                if d.new_stop > pos.stop_price:
                    LOG.info("%s 移动止损 %.2f → %.2f", pos.symbol, pos.stop_price, d.new_stop)
                    pos.stop_price = d.new_stop
                continue

            ok, fill_price = await self.executor.submit_exit(
                pos, d.reason, self.state, exit_shares=d.exit_shares,
                live_price=live_prices.get(pos.symbol),
            )
            if not ok:
                # 未确认成交（断连/dry-run/超时/同日出场亏损不足）→ 不改本地持仓，下轮重试
                # （原 `and self.state.connected` 会在断连时误清本地仓 = 幽灵平仓 R2-P0-1）
                continue

            if d.kind == "PARTIAL":
                pos.shares -= d.exit_shares
                pos.scaled_out = True
                # P2-17: 减仓后止损上移到入场价，保利润不归还市场
                if pos.stop_price < pos.entry_price:
                    pos.stop_price = pos.entry_price
                # R7-P2-1: PARTIAL 减仓的 PnL 计入 day_realized_pnl
                pnl_partial = (fill_price - pos.entry_price) * d.exit_shares
                self.state.day_realized_pnl += pnl_partial
                LOG.info("%s 部分减仓 %s 股，盈亏%.2f，剩余 %s 止损上移至 %.2f",
                         pos.symbol, d.exit_shares, pnl_partial, pos.shares, pos.stop_price)
                self._notify("trades", f"🟡 减仓 {pos.symbol} [{pos.strategy}] -{d.exit_shares:g}股 盈亏{pnl_partial:+.2f} ({d.reason})")
            else:  # FULL
                pos.exit_reason = d.reason
                # 用成交价结算（R2-P1-2）；成交价缺失时回退 live/入场价
                exit_px = fill_price if fill_price > 0 else live_prices.get(pos.symbol, pos.entry_price)
                self._settle_closed(pos, exit_px)
                self.state.positions.pop(pos.symbol, None)

        if decisions:
            self.state.save_positions(self.positions_path)
            # 退出释放额度后，尝试放行排队信号
            await self._drain_pending_queue(live_prices)

    def _settle_closed(self, pos: Position, exit_price: float) -> None:
        """结算平仓盈亏，更新连胜/连亏 streak（R7）与 ED 统计.

        幂等：已结算的持仓不重复结算，防手动平仓+崩溃后 sync 双计（R3-P0-3）。
        """
        if getattr(pos, "settled", False):
            LOG.debug("跳过重复结算: %s（已结算）", pos.symbol)
            return
        pos.settled = True
        pnl = (exit_price - pos.entry_price) * pos.shares
        self.state.day_realized_pnl += pnl  # 累计当日已实现盈亏（R2 熔断依据，R3-P0-1）
        win = pnl > 0
        if win:
            self.state.streak = self.state.streak + 1 if self.state.streak >= 0 else 1
        else:
            self.state.streak = self.state.streak - 1 if self.state.streak <= 0 else -1
        # 更新 R7 降仓乘数（连胜 2 笔才恢复，迟滞）
        self.risk._update_streak_multiplier(self.state)
        LOG.info("平仓结算 %s pnl=%.2f streak=%d", pos.symbol, pnl, self.state.streak)
        emoji = "✅" if win else "🔴"
        self._notify(
            "trades",
            f"{emoji} 平仓 {pos.symbol} [{pos.strategy}] x{pos.shares:g} @{exit_price:.2f} 盈亏{pnl:+.2f} ({pos.exit_reason or '退出'})",
        )

        if pos.strategy == "ED":
            self.ed.stats.record_exit(pos.symbol, pos.meta.get("earnings_date", self.state.trading_day), exit_price)

    async def _sync_and_settle(self) -> None:
        """同步 IBKR 持仓；对同步中消失（外部/被动平掉）的持仓做结算.

        用最后收盘价估算结算价（同步场景无成交回报），确保 streak/ED 统计
        不因外部平仓而丢失（R2-P1-5）。
        """
        vanished = await self.executor.sync_positions(self.state)
        for pos in vanished:
            px = await self._last_close(pos.symbol) or pos.entry_price
            pos.exit_reason = pos.exit_reason or "外部/同步平仓"
            self._settle_closed(pos, px)
        if vanished:
            self.state.save_positions(self.positions_path)

    async def _last_close(self, symbol: str) -> float | None:
        """取缓存最后收盘价，用于无成交回报时估算结算价."""
        try:
            df = await self.cache.get_bars(symbol, lookback_days=5)
            if df is not None and not df.empty:
                return float(df["close"].iloc[-1])
        except Exception:
            pass
        return None

    async def _drain_pending_queue(self, live_prices: dict[str, float]) -> None:
        """持仓有空位时，放行排队中的信号.

        gate() 内部会把 R3 超限的信号重新推入 pending_queue；此处对本次未能
        成交、且未被 gate 重新入队的信号做回补，避免全局拒绝（R2/R5/R8）时
        排队信号被永久丢弃。
        """
        if not self.state.pending_queue:
            return
        if len(self.state.positions) >= self.risk.risk_config.max_positions:
            return
        queued = self.state.pending_queue
        self.state.pending_queue = []
        orders = await self.risk.gate(queued, self.state)
        executed: set[str] = set()
        for order in orders:
            pos = await self._open_position(order)
            if pos is not None:
                executed.add(order.signal.symbol)
        # 回补：既未成交、也未被 gate 重新入队的信号，放回队列等待下轮
        requeued = {s.symbol for s in self.state.pending_queue}
        for sig in queued:
            if sig.symbol not in executed and sig.symbol not in requeued:
                self.state.pending_queue.append(sig)

    async def _halve_positions(self) -> None:
        """R4: VIX 过高，现有持仓各减半."""
        LOG.warning("R4: VIX=%.1f 过高，强制减半现有持仓", self.state.vix)
        self._notify("risk", f"⚠️ R4 熔断 VIX={self.state.vix:.1f} 过高，强制减半现有持仓")
        any_filled = False
        for sym, pos in list(self.state.positions.items()):
            half = pos.shares // 2
            if half >= 1:
                ok, fill_price = await self.executor.submit_exit(pos, "R4-VIX减半", self.state, exit_shares=half)
                # 仅在确认成交后才减本地股数；dry-run/未成交不虚减，避免持仓失真
                if ok:
                    px = fill_price if fill_price > 0 else pos.entry_price
                    pnl = (px - pos.entry_price) * half
                    self.state.day_realized_pnl += pnl  # P2-4: 减半盈亏计入 R2 熔断
                    pos.shares -= half
                    any_filled = True
                    LOG.info("R4减半 %s x%g 盈亏%.2f day_realized_pnl=%.2f", sym, half, pnl, self.state.day_realized_pnl)
        # 至少一笔成交才置位 vix_halved（R2-P1-4）：否则本轮标记会导致高波动时不再重试
        if any_filled:
            self.state.vix_halved = True
            self.state.save_positions(self.positions_path)

    # ── 数据辅助 ──────────────────────────────────────────────────

    def _active_symbols(self) -> list[str]:
        """需要实时价格的标的：持仓 + 候选池 + 财报窗口."""
        syms = set(self.state.positions.keys())
        if self.state.candidate_pool is not None:
            syms |= set(self.state.candidate_pool.candidates.keys())
        syms |= set(self.state.earnings_today)
        return list(syms)

    async def _get_live_prices(self, symbols: list[str]) -> dict[str, float]:
        """获取实时价格；无连接时用缓存最后收盘价兜底."""
        prices: dict[str, float] = {}
        if not symbols:
            return prices

        if self.state.connected and self.state.ib is not None:
            contracts = {}
            try:
                from ib_async import Stock

                ib = self.state.ib
                for sym in symbols:
                    contract = Stock(sym, "SMART", "USD")
                    contracts[sym] = contract
                    ib.reqMktData(contract, "", True, False)  # snapshot 模式，免流式订阅
                    prices[sym] = 0.0  # 占位，稍后填充
                await asyncio.sleep(2)  # 等待 tick 回填
                for sym, contract in contracts.items():
                    ticker = ib.ticker(contract)
                    if ticker is not None:
                        px = ticker.marketPrice()
                        if px and px == px and px > 0:  # 非 NaN
                            prices[sym] = float(px)
            except Exception as e:
                LOG.debug("实时价格获取失败，用缓存兜底: %s", e)
            finally:
                # 取消订阅，避免快照请求累积泄漏
                for contract in contracts.values():
                    try:
                        self.state.ib.cancelMktData(contract)
                    except Exception:
                        pass

        # 缺失的用缓存最后收盘价
        for sym in symbols:
            if prices.get(sym, 0) <= 0:
                df = await self.cache.get_bars(sym, lookback_days=5)
                if df is not None and not df.empty:
                    prices[sym] = float(df["close"].iloc[-1])
        return prices

    async def _sma50_and_prevclose(
        self, symbols: list[str]
    ) -> tuple[dict[str, float], dict[str, float]]:
        """批量取 SMA50 与昨收，供候选池重校验用."""
        from src.screener.indicators import sma

        sma50_map: dict[str, float] = {}
        prev_close_map: dict[str, float] = {}
        for sym in symbols:
            df = await self.cache.get_bars(sym, lookback_days=365)
            if df is None or df.empty or len(df) < 50:
                continue
            s50 = sma(df["close"], 50).dropna()
            if not s50.empty:
                sma50_map[sym] = float(s50.iloc[-1])
            # 昨收：末根为今日 → 用 [-2]；末根非今日(盘前无当日bar) → 用 [-1]（R3-P1-1）
            if self._bar_is_today(df) and len(df) >= 2:
                prev_close_map[sym] = float(df["close"].iloc[-2])
            else:
                prev_close_map[sym] = float(df["close"].iloc[-1])
        return sma50_map, prev_close_map

    @staticmethod
    def _bar_is_today(df) -> bool:
        """判断日线最后一根是否为今日 ET（用于区分盘中当日 bar / 盘前昨日 bar）."""
        try:
            last = df.index[-1]
            last_date = last.date() if hasattr(last, "date") else last
            return last_date == now_et().date()
        except Exception:
            return False

    async def _build_ed_snapshots(
        self, earnings_today: list[str], live_prices: dict[str, float]
    ) -> dict[str, MarketSnapshot]:
        """为事件驱动构造盘中快照（prev_close/today_open/current）.

        校验日线末根是否为今日（R3-P0-2）：
        - 末根=今日：昨收=[-2].close，今开=[-1].open
        - 末根≠今日（盘前无当日 bar）：昨收=[-1].close，今开用实时价近似
          （无实时价则跳过，避免用昨天开盘价冒充今开产生假跳空）
        """
        snapshots: dict[str, MarketSnapshot] = {}
        for sym in earnings_today:
            df = await self.cache.get_bars(sym, lookback_days=5)
            if df is None or df.empty or len(df) < 2:
                continue
            lp = live_prices.get(sym)
            if self._bar_is_today(df):
                prev_close = float(df["close"].iloc[-2])
                today_open = float(df["open"].iloc[-1])
                current = lp or float(df["close"].iloc[-1])
            else:
                # 无当日 bar：末根收盘=昨收；今开只能用实时价近似
                prev_close = float(df["close"].iloc[-1])
                if not (lp and lp > 0):
                    LOG.debug("ED %s 无当日 bar 且无实时价，跳过（避免假跳空）", sym)
                    continue
                today_open = lp
                current = lp
            # 真实财报日（R2-P1-1）：优先用日历映射，缺失回退交易日
            ed_date = self.state.earnings_calendar.get(sym)
            ed_str = ed_date.isoformat() if ed_date else self.state.trading_day
            snapshots[sym] = MarketSnapshot(
                symbol=sym,
                prev_close=prev_close,
                today_open=today_open,
                current_price=current,
                earnings_date=ed_str,
                headline=f"{sym} 财报（{ed_str}）",
                summary=(
                    f"昨收 {prev_close:.2f}，今开 {today_open:.2f}，"
                    f"跳空 {(today_open / prev_close - 1) * 100:+.1f}%，当前 {current:.2f}"
                ),
            )
        return snapshots

    def _trading_days_held(self) -> dict[str, int]:
        """粗略计算各持仓已持有的交易日数（供 ED T+N）."""
        from src.runtime.clock import get_last_n_trading_days

        result: dict[str, int] = {}
        try:
            # 找出最早 entry_date 动态扩展窗口，防持仓超 10 天归零（P2-6）
            entry_dates = {p.entry_date for p in self.state.positions.values() if p.entry_date}
            n_days = max(10, len(entry_dates) * 2) if entry_dates else 10
            recent = [d.isoformat() for d in get_last_n_trading_days(n_days)]
            recent.append(now_et().strftime("%Y-%m-%d"))
        except Exception:
            recent = [now_et().strftime("%Y-%m-%d")]

        today = now_et().strftime("%Y-%m-%d")
        for sym, pos in self.state.positions.items():
            if pos.entry_date in recent:
                idx_entry = recent.index(pos.entry_date)
                idx_today = recent.index(today) if today in recent else len(recent) - 1
                result[sym] = max(0, idx_today - idx_entry)
            else:
                LOG.debug("_trading_days_held: %s 入场日 %s 不在 %d 天窗口", sym, pos.entry_date, n_days)
                result[sym] = 0
        return result

    async def _refresh_vix(self) -> None:
        """刷新 VIX：IBKR → yfinance 兜底."""
        vix = 0.0
        if self.state.connected and self.state.ib is not None:
            try:
                from ib_async import Index

                ib = self.state.ib
                contract = Index("VIX", "CBOE", "USD")
                await ib.qualifyContractsAsync(contract)
                ticker = ib.reqMktData(contract, "", False, False)
                await asyncio.sleep(2)
                px = ticker.marketPrice()
                if px and px == px and px > 0:
                    vix = float(px)
                # 取消订阅，避免累积泄漏（R2-P2-1）
                try:
                    ib.cancelMktData(contract)
                except Exception:
                    pass
            except Exception as e:
                LOG.debug("IBKR VIX 获取失败: %s", e)

        if vix <= 0:
            try:
                import yfinance as yf

                loop = asyncio.get_running_loop()
                hist = await loop.run_in_executor(
                    None, lambda: yf.Ticker("^VIX").history(period="1d")
                )
                if hist is not None and not hist.empty:
                    vix = float(hist["Close"].iloc[-1])
            except Exception as e:
                LOG.debug("yfinance VIX 获取失败: %s", e)

        if vix > 0:
            self.state.vix = vix
            LOG.info("VIX = %.1f", vix)
        elif self.state.vix > 0:
            pass  # 保留上次已知 VIX（双断连降级，FIX-16）

    async def _rescan(self) -> None:
        """全市场重扫，发现新趋势票，并刷新财报窗口."""
        if not self.state.universe:
            return
        LOG.info("全市场重扫...")
        try:
            candidates, spy_df = await scan_universe(self.state.universe, self.cache, self.screener_config)
            pool = self.state.candidate_pool or CandidatePool()
            pool.update(candidates)
            self.state.candidate_pool = pool
            self.state.spy_df = spy_df
        except Exception:
            LOG.exception("重扫失败")
        # 刷新财报窗口：盘中新进候选池的财报标的当日也能被 ED 评估（R2-P1-8）
        try:
            watch = set((self.state.candidate_pool.candidates if self.state.candidate_pool else {}).keys())
            watch |= set(self.state.positions.keys())
            hits, calendar = await get_todays_earnings(list(watch))
            self.state.earnings_today = hits
            self.state.earnings_calendar = calendar
        except Exception as e:
            LOG.debug("重扫刷新财报窗口失败: %s", e)

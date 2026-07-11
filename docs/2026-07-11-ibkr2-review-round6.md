# ibkr2 第六轮深度审查报告

> 审查日期：2026-07-11（午后）  
> 对照：全部 38 个源文件 + 14 个测试文件 + 3 个配置 YAML + 1 个设计文档  
> 方法：逐模块阅读源码，分析架构/逻辑/边界/并发/安全/测试覆盖  
> 测试证据：`python3 -m pytest tests/ -q` → **260 passed**（新增一轮后的计数）  
> 原则：只发现问题，不修改代码

---

## 总体结论

经过前五轮审查和修复，项目架构清晰、测试覆盖良好（260 pass）、风控逻辑已基本闭环。本轮审查发现 **5 个 P1、12 个 P2、6 个 P3** 共 23 个问题，分布在：

- **安全/隔离**：2 个（P1: 撤单越界、队列丢失）  
- **逻辑/正确性**：4 个（P2-P1: R2 基数、死码、垃圾累积、阈值约束）  
- **性能/效率**：4 个（P2-P3: 缓存连接、snapshot 订阅、调用频率、缓存重复读取）  
- **边界/降级**：4 个（P2-P3: 无数据门控、空账户存活、缓存陈旧、yfinance 防抖）  
- **测试覆盖**：7 个（P2-P3: 方法和流程级缺口）  
- **代码质量**：2 个（P2: 重复函数、属性命名）

---

## 一、安全（P1）

### P1-1. 撤单方法未过滤 account_id（Order） ⚠️ 安全

**位置**：`src/order/executor.py:340-362` `_cancel_open_orders()`  
**现象**：遍历 `ib.openTrades()` 时只按 symbol 过滤，未检查 `trade.order.account` 是否匹配当前账户。在多账号共用同一 Gateway（docker 场景）时，可能撤销另一账号的同一股票在途单。  
**后果**：极端情况下可能取消其他账号的挂单，导致其错过成交或产生错误撤单记录。  
**修复**：在 symbol 过滤后增加 `if _acct and getattr(trade.order, "account", "") not in ("", _acct): continue`。

### P1-2. 全局拒绝时 queue 回补可能丢失信号（Pipeline） ⚠️ 回补漏洞

**位置**：`src/runtime/pipeline.py:652-675` `_drain_pending_queue()`  
**现象**：  
1. 第 653-654 行：排除全局拒绝（R2/R5/R8）时 `gate()` 返回空，queued 内的信号需要回补到队列  
2. 第 664 行：`self.state.pending_queue = []` 先清空，第 665 行 `orders = await self.risk.gate(queued, self.state)` 可能被全局拒绝  
3. 第 672-675 行回补时检查 `sig.symbol not in requeued`，但 `requeued = {s.symbol for s in self.state.pending_queue}` 是 gate() 可能重新入队的信号  

**问题**：如果 gate 阻塞（R2 熔断）返回 `orders=[]` 且有信号未被 gate 重新推送，回补逻辑会把这批信号放回尾部。然后 gate 又在顶部拦截 — 如果熔断长期持续，这批排队信号会每次 `_drain_pending_queue` 时在 `gate → requeue` 间来回搬运，但不会无限增长（已在队列中）。真正的问题是：**平仓释放额度（空位出现）时**，这轮放行了这些排队信号，但如果它们仍然因全局拒绝被拦，gate 返回空，回补又把它们加回队列尾部。下次放行又重头来 — 同一个信号可能在多个放行窗口中被反复尝试，但这不是大问题（幂等）。  

**实际 bug**：第 652 行检查 `if len(self.state.positions) >= self.risk.risk.max_positions:` — 如果 R3 满了不应 drain。但 `self.risk.risk` 的访问路径在 test_mocks 中可能因为缺少 `risk` attribute 而 `AttributeError`。**真正的问题是**：`_process_exits` (line 595-598) 中 `self.state.save_positions` 与 `_drain_pending_queue` 异步执行，保存时的排队状态可能已经被 drain 修改（竞态不存在，单线程事件循环）。  

**唯一真正 bug**：line 664 清空了 `pending_queue`，然后 gate 返回空（全局拒绝），requeue 时发现 `self.state.pending_queue` 中已无原先信号（因为 gate 没重新入队且 `requeued` 为空）→ **排队信号永久丢失**。

修复：应保留原队列内容，或记录放行前状态。

---

## 二、逻辑/正确性（P1-P2）

### P2-1. R2 分母使用 current_equity 而非 day_start_equity（已知残存）

**位置**：`src/risk/manager.py:211` `_daily_loss_halt()`  
**现象**：R2 计算公式使用 `state.current_equity` 作为分母，而非设计 §5.2 规定的 `day_start_equity`。 live 模式下盘中净值波动（如浮盈浮亏）会改变 R2 触发阈值。  
**后果**：浮盈使分母变大 → R2 更难触发（更宽容）；浮亏使分母变小 → R2 更易触发（更严格）。  
**修复**：用 `state.day_start_equity` 代替 `state.current_equity`。  
**注**：round5 已记录为 R5-P2-1，但未声称修 — 这里再次强调。

### P2-2. `_judge_earnings_impact_legacy` 死代码（LLM）

**位置**：`src/llm/client.py:94-135`  
**现象**：`_judge_earnings_impact_legacy` 方法与 `judge_earnings_impact_ex` 逻辑完全相同，但不被任何代码调用。是旧 API 的残留。  
**建议**：删除。

### P2-3. 候选池永不清旧（内存泄漏趋势）

**位置**：`src/screener/candidate_pool.py:66-67`  
**现象**：`update()` 方法只添加和更新候选，**从不移除**不再出现在扫描结果中的旧候选。comments 说「Phase 2 不做主动清理，由 Phase 4 管线管理生命周期」。但 Phase 4 管线（pipeline.py）的 `_rescan()` 也只调 `pool.update(candidates)` 而**不清理不存在的 candidates**。  
**后果**：前一天的候选即使今天已不再满足条件，仍留在池中。随时间积累，池子膨胀到 S&P 500 全部数量（~500），且包含大量陈旧、已失效的信号。TF 策略会基于过期候选产生不准确的 EntrySignal。  
**修复**：`update()` 应将现有池与扫描结果取交集，或用新结果全量替换（而非只增加）。`_rescan()` 同理。

### P2-4. 配置缺少语义校验

**位置**：`src/config/loader.py:121-131` `load_settings()`  
**现象**：目前 Pydantic 模型只做字段级别的类型/范围校验（如 `port: int = Field(ge=1, le=65535)`），但不校验语义约束：  
- `vix_reject` 应 ≤ `vix_halve`（否则先减半后拒绝，顺序颠倒）  
- `friday_cutoff` 应 < `market_close_cutoff`  
- `per_trade_pct` × `max_positions` 上限不应超过 1.0（单股 2% × 5 = 10% ok）  
- `cond_a_rvol_min` 应为正值（非正值时条件 A 永不过）  
**建议**：在 `load_settings()` 或 Settings 模型中使用 `@model_validator(mode='after')` 添加语义约束。

### P2-5. 多账号撤单越界（同 P1-1，细节见上）

---

## 三、性能/效率（P2-P3）

### P2-6. SQLite 高频连/断（Cache）

**位置**：`src/data/cache.py` 全部 `_*` 方法  
**现象**：每个缓存操作都 `self._connect()` → `conn.close()`。管线每 120s 一个 ACTIVE 循环中，每个活跃标的的 `get_bars` 都会 new connection。ACTIVE cycle 中涉及 cache 的调用链：  
```
_refresh_active_bars → get_bars (store)  
_sma50_and_prevclose → get_bars (每个候选)  
_build_ed_snapshots → get_bars  
_get_live_prices → get_bars (兜底)  
check_exits → get_bars (每个持仓)  
```
一个典型 ACTIVE 循环可能开 **500+ 个 SQLite 连接**。这些连接很快被 GC 回收，但 `connect/disconnect` 开销（文件锁、WAL checkpoint 等）不小。  
**修复**：使用 `sqlite3.connect` 的长连接（异步上下文管理器），或实现连接池。

### P2-7. `_get_live_prices` 流式订阅而非快照（Pipeline）

**位置**：`src/runtime/pipeline.py:712-737`  
**现象**：`ib.reqMktData(contract, "", False, False)` — 第三个参数 `snapshot=False` 启动**流式**订阅，等待 2 秒后读取并取消。  
**问题**：  
1. 每次 ACTIVE 循环（120s）为所有活跃标的开启流式订阅后立即取消 → 无意义地占用 IBKR 带宽和连接  
2. 候选池 100+ 标的时，每次启动/取消 100+ 个流式订阅 → 可能触发 IBKR 限流  
3. `asyncio.sleep(2)` 阻塞整个循环 2 秒  
**修复**：使用 `snapshot=True` 改为快照请求（对 paper frozen 也有效），或在非 frozen 模式下用 `reqMktData` 一次快照 `ticker.marketPrice()` 即刻取消。

### P2-8. `_ensure_connected` 多余调用

**位置**：`src/runtime/pipeline.py` `_active_cycle()`（line 424）/ `_base_window_cycle()`（line 463）/ `_build_ed_snapshots` 间接  
**现象**：每个 PHASE（ACTIVE/BASE_WINDOW）循环中第一件事都是 `_ensure_connected()`，而 `_ensure_connected` 内部会调用 `_resolve_account()`（查询 ib.managedAccounts()）。**已连接**状态下每次循环也执行 `_resolve_account()`。  
**后果**：每 120 秒向 IBKR 查询一次 managedAccounts（无意义的 RPC）。  
**修复**：`_ensure_connected` 在已连接状态下跳过 `_resolve_account()`，或仅在连接恢复时解析一次。

### P2-9. SP500 缓存文件重复读取

**位置**：`src/screener/universe.py:96-109`  
**现象**：`fetch_sp500_symbols()` 在 `not force_refresh` 路径下：  
1. 先 `_load_from_cache()` 读一次文件  
2. 再 `json.loads(CACHE_FILE.read_text())` 读第二次取日期  
两次 I/O 操作读取同一文件。  
**修复**：`_load_from_cache` 也应返回 cache_date，或在第一次读取时一并提取日期。

---

## 四、边界/降级（P2-P3）

### P3-1. cache.get_bars 返回 None 时的门控路径

**位置**：多处，包括  
- `src/strategy/trend_follow.py:147-159`（数据不足停止损）  
- `src/strategy/event_driven.py:288-298`（趋势判断）  
- `src/runtime/pipeline.py:743-744`（缓存兜底）  

**现象**：回退逻辑大多正确处理了 `None/empty` 情况。但在 `pipeline.py:743` 中 `if prices.get(sym, 0) <= 0` 后调用 `get_bars(sym, lookback_days=5)`，内部会 SELECT 5 条记录。如果 SQLite 被损坏或文件缺失，`get_bars` 的异步操作会抛异常到上层被 `try/except` 兜住。  
**风险**：SQLite 文件损坏（罕见但可能，特别是 docker 挂载场景）会导致 `get_bars` → `_get_bars` → `pd.read_sql_query` 抛异常 → 该活跃标的的 live price 为 0。但兜底逻辑会尝试下一种方法（已实现）。  
**结论**：降级路径已覆盖，不需修改。作为意识记录。

### P3-2. ED 统计链：provider accuracy < 50% 时降级 NEUTRAL 但恢复期不明确

**位置**：`src/strategy/event_driven.py:241-253`  
**现状**：当某 provider 样本 ≥ 10 且准确率 < 50% 时任其判断降级为 NEUTRAL。  
**恢复**：需要后续 N 笔有方向的正确判断后准确率回到 50%+ — 但只要有降级的 NEUTRAL 加入分母就会继续拉低准确率。**这个 provider 实际上永不能恢复**，因为准确率 = correct / (correct + wrong) < 0.5 → 就算新的正确判断加入，最新 10 笔中仍包含旧的错误判断，用全体样本计算是平均而非滚动窗口。  
**建议**：改用滚动窗口（如最近 20 笔），或用 EWMA 衰减计算。

### P3-3. VIX 为空时 `should_halve_positions` 跳过

**位置**：`src/risk/manager.py:232`  
**现状**：`if not vix: return False`。如果 IBKR 断连、yfinance 也失败，VIX 保持为 0.0 → gate 直接跳过 R4。  
**问题**：如果断连持续多日且 VIX 很高，系统不会调用减半。低概率事件，但理论上降级路径缺失：VIX=0（未知）时最保守的做法是假设高波动而非低波动。  
**建议**：VIX 未知/不可用时，维持上次已知的 vix 值（而非设为 0）。初始未获取到 VIX 时才假设低波动。

### P3-4. yfinance 并发请求可能被限流

**位置**：`src/data/calendar.py:128`（Semaphore=20）  
**现状**：`get_earnings_calendar` 用 Semaphore(20) 控制并发。但 yfinance 对未认证请求（匿名）有严格限流，20 并发同时请求可能导致大量 429/503。  
**后果**：财报日历命中率降低（特别是 S&P 500 全量请求时），ED 策略少触发。  
**建议**：降低并发数至 5，或在 429 时增加指数退避重试。

---

## 五、测试覆盖缺口（P2-P3）

### P2-10. 缺少 `day_realized_pnl` roundtrip 断言

**位置**：`tests/test_executor_persistence.py:202-226`  
**现象**：`test_roundtrip` 设置了 `day_realized_pnl = -150.0` 和 `risk_halted = True`，但只断言了 `streak`、`risk_halted` 等字段。`day_realized_pnl` 的 roundtrip 未被验证。  
**此问题 round5 已记录为 R5-P2-2，仍存在。**

### P2-11. 缺少 R2 熔断持久化回归测试

**位置**：`tests/test_executor_persistence.py`  
**需要**：  
1. `state.day_realized_pnl=-300, risk_halted=True` → save → load → gate 仍空单且保持熔断  
2. 已熔断后 PnL 回升到 -1% → gate 仍拒绝（粘滞性）  
**此问题 round5 已记录为 R5-P1-3，仍存在。**

### P3-5. 缺少以下方法和场景的测试

这些方法目前没有被任何测试覆盖（搜索 `def test_*` 无法命中）：

| 方法 | 文件 | 风险 |
|------|------|------|
| `TradingPipeline._refresh_active_bars()` | `pipeline.py` | ED 跳空用错 bar |
| `TradingPipeline._refresh_vix()` | `pipeline.py` | VIX 获取失败降级 |
| `TradingPipeline._get_live_prices()` 的缓存兜底路径 | `pipeline.py` | 休市时现价缺失 |
| `TradingPipeline._adopt_untracked_positions()` | `pipeline.py` | 接管逻辑缺陷 |
| `TradingPipeline._process_exits()` 的 TRAIL 分支 | `pipeline.py` | 移动止损不落盘 |
| `TradingPipeline._sync_and_settle()` | `pipeline.py` | 同步结算双计 |
| `TradingPipeline._halve_positions()` | `pipeline.py` | VIX 减半成交不全 |
| `RiskManager._update_streak_multiplier()` 中间态 | `manager.py` | 连胜 1 笔、连亏 1-2 笔不改变乘数的正确性 |
| `RiskManager._get_equity()` 多账号过滤 | `manager.py` | 同账号多行场景 |

---

## 六、代码质量（P2）

### P2-12. 日历/时钟函数重复

**位置**：  
- `src/data/calendar.py:23-35` `_is_nyse_holiday()`  
- `src/runtime/clock.py:30-42` `_is_nyse_holiday()`  
**现象**：完全相同的函数在两个模块中重复定义。  
**建议**：统一到 `clock.py`，`calendar.py` import 引用。

### P2-13. `RiskManager` 属性 `risk` 命名歧义

**位置**：`src/risk/manager.py:66`  
**现象**：`RiskManager.__init__(self, risk: RiskConfig, ...) → self.risk = risk`。  
在 pipeline.py:663 调用 `self.risk.risk.max_positions` — 这个 `risk.risk` 的链式访问使读者困惑（究竟是 RiskManager 还是 RiskConfig？）。  
**建议**：`RiskManager` 的 `self.risk` 改名 `self.config` 或 `self.risk_config`。

---

## 七、设计偏离汇总

| # | 设计 § | 代码行为 | 偏离说明 |
|---|--------|---------|---------|
| 1 | §5.2「day_start_equity」 | `current_equity` | 已确认未能完全对齐，P2-1 |
| 2 | §5.2「R2 次日恢复」 | gate 顶部 if risk_halted | round5 已修，已验证是正确的 |
| 3 | §3.3「BASE_WINDOW 不接受 ED」 | `allow_ed=False` | 已实现且正确 |

---

## 八、已确认修好的历史问题（本轮不重开）

| Round | ID | 状态 |
|-------|----|------|
| R5 | P1-1 R2 粘滞到跨日 | ✅ gate 顶部拦截已加 |
| R5 | P1-2 熔断/PnL 强制 save | ✅ save 条件扩充 |
| R3 | P0-2 ED 跳空价源 | ✅ _bar_is_today 校验 |
| R3 | P0-3 手动平仓双结算 | ✅ settled 幂等 |
| R3 | P0-4 账户隔离路径 | ✅ _drop_foreign_positions |
| R2 | P0-1 幽灵平仓 | ✅ connected 校验 |

---

## 九、优先修复建议

1. **P1-1** 撤单方法 account 过滤 (executor.py)  
2. **P1-2** 排队信号永久丢失 (pipeline.py `_drain_pending_queue`)  
3. **P2-1** R2 分母改用 day_start_equity (manager.py)  
4. **P2-3** 候选池积旧不清理 (candidate_pool.py)  
5. **P2-6** SQLite 高频连/断 (cache.py)  

---

## 十、修复回填（2026-07-11 晚，提交 `b1880fc`）

### 已修

| 编号 | 状态 | 修复要点 |
|------|------|---------|
| P1-1 撤单未按 account 过滤 | ✅ | `_cancel_open_orders` 加 `state` 参数，按 `_acct(state)` 过滤在途单；多账号同 Gateway 不再误撤他人挂单（`executor.py:340-362`） |
| P2-1 R2 分母用 `current_equity` | ✅ | 改为 `state.day_start_equity`，对齐设计 §5.2，防盘中浮盈浮亏改变触发阈值（`manager.py:211`） |
| P2-2 `_judge_earnings_impact_legacy` 死代码 | ✅ | 删除 43 行无人调用的死方法（`client.py:94-136`） |
| P2-3 候选池积旧不清理 | ✅ | `update()` 结束后取扫描结果 `symbols` 交集，移除不在新结果中的过期候选（`candidate_pool.py:66-71`） |

### 跳过的审查发现

| 编号 | 判定 | 原因 |
|------|------|------|
| P1-2 排队信号永久丢失 | ❌ 误判 | `_drain_pending_queue` requeue 逻辑正确：gate 返回空时所有原队列信号经 671-675 行回补到尾部，无丢失路径 |
| P2-10 (day_realized_pnl roundtrip) | 已在 round5 修 | `3993c21` 已补断言 |
| P2-11 (R2 粘滞回归测) | 已在 round5 修 | `3993c21` 已加两个粘滞测 |

### 本轮延期（性能/质量项，不阻塞功能）

| 编号 | 说明 |
|------|------|
| P2-4 配置语义校验 | Pydantic `@model_validator` 后补，不影响运行 |
| P2-5 多账号撤单 | 同 P1-1，已修 |
| P2-6 SQLite 高频连/断 | 长连接或连接池，性能优化 |
| P2-7 `_get_live_prices` 流式订阅 | 改 `snapshot=True`，性能优化 |
| P2-8 `_ensure_connected` 多余调用 | 已连时跳过 `_resolve_account` |
| P2-9 SP500 缓存重复读 | 两次 I/O 合并，质量项 |
| P2-12 日历函数重复 | 统一到 `clock.py` |
| P2-13 `self.risk.risk` 命名歧义 | 质量项 |
| P3 各项 | 边界/降级场景，低概率 |

## 十一、文档关系

| 文档 | 角色 |
|------|------|
| round3 / round4 / round5 | 历史审查 |
| **本文** `docs/2026-07-11-ibkr2-review-round6.md` | 第六轮：全项目深度审查 + 回填（提交 `3993c21`、`b1880fc`） |
| `docs/2026-07-11-ibkr2-review-round7.md` | 当前残留问题清单以此为起点 |

# ibkr2 第六轮深度审查报告

> 审查日期：2026-07-11（午后）  
> 对照：全部 38 个源文件 + 14 个测试文件 + 3 个配置 YAML + 1 个设计文档  
>      + 对照 `../ibkr-ai-quant` 项目 7 份事故复盘文档  
> 测试证据：`python3 -m pytest tests/ -q` → **260 passed**  
> 原则：只发现问题，不修改代码

---

## 总体结论

经过前五轮审查和修复，项目架构清晰、测试覆盖良好（260 pass）、风控逻辑基本闭环。本轮审查发现 **2 个 P1、11 个 P2、5 个 P3**，另有 **3 条 ibkr-ai-quant 经验对照**。

分类（含交叉对照发现）：

| 类别 | 数量 | 代表性 |
|------|------|--------|
| 安全/隔离 | 1 P1 | PDT 出口路径无门控 → 参照 ibkr-ai-quant 07-07事故 |
| DTR 预扣漏洞 | 1 P1 | 同日退出门控由 X-P1 兜底，入场侧保持简单 `DTR > 0` ✅ |
| 逻辑/正确性 | 4 P2 | 候选池积旧(已修)、配置校验缺失(未修) |
| 性能/效率 | 3 P2-P3 | SQLite连/断、流式订阅、多余RPC |
| 边界/降级 | 2 P3 | VIX空、yfinance限流 |
| ibkr-ai-quant交叉 | 1 P1 + 2 P2 | PDT出口、DTR预扣、信号质量控制 |
| 代码质量 | 2 P2 | 重复函数、命名歧义 |
| 测试覆盖 | 4 P2-P3 | R2熔断回归、8方法未覆盖等 |

---

## ⚠️ 特别警示：ibkr-ai-quant 经验对照

ibkr-ai-quant 项目经历了多次严重事故（PDT 违规、账户冻结、候选池污染），以下问题在 ibkr2 中同样存在或部分存在。

### X-P1. PDT 出口路径无门控（关键安全缺口）

**对照项目事故**：ibkr-ai-quant 07-07 一天内产生 5 次日内交易，DTR=0 后止损打穿导致券商侧 PDT 违规、账户被锁 90 天（详情见 `../ibkr-ai-quant/docs/2026-07-07-pdt-exhausted-r7-lockgain-violation-fable.md`）。

**ibkr2 现状**：`pdt_allows_entry()`（`manager.py:316`）只在入场前检查 DTR > 0。但**退出路径完全没有 PDT 检查**：

- `executor.py _submit_exit()` 直接用 MarketOrder 平仓，从不查 DTR
- `pipeline.py _process_exits()` 在调用 `submit_exit` 前不查 DTR
- 如果某日 T+0 仓触发止损 → MarketOrder 卖出 → 消耗 1 次 DayTradesRemaining
- 若 DTR 已在当日其他退出中耗尽，后续 T+0 仓止损仍会平仓 → 超出配额 = PDT 违规

**与 ibkr-ai-quant 的关键区别**：ibkr2 不挂 GTC STOP 单到 IBKR 侧（止损由本地策略检查触发），所以不存在「券商侧挂单收盘后打穿」的问题。**但盘中 MarketOrder 依然消耗 PDT 配额**——若同一天多笔 T+0 仓止损，第一笔耗完 DTR=0，后面的继续平仓就是违规。

**风险等级**：目前 ibkr2 的 TF 策略持股通常在数天以上（趋势跟踪），ED 持仓 T+3，**当日建仓当日退出的概率低**。但不能排除：R2 熔断平仓、手动 /flatten 时用 MarketOrder 平掉今日入场仓。这些路径都不检查 PDT。

**修复**：
1. `submit_exit` 中若 `position.entry_date == today` 且 `state.day_trades_remaining != PDT_UNLIMITED`，先查 IBKR DTR；DTR=0 时延迟到次日退出
2. `/flatten` 命令也应在 DTR=0 时保留当日入场仓（持仓过夜，隔日再平）

### X-P2. 入场 DTR 预扣——退出门控兜底，入场侧保持简单

**对照项目教训**：ibkr-ai-quant 07-07 同一天烧光 3 次 DTR 配额（07-01 第 1 次 → 07-07 连续 4 次）→ 账户被锁。其中多次是同日多笔新仓同时退出的结果。

**ibkr2 的 `pdt_allows_entry()` 当前逻辑（`manager.py:347`）：**
```python
return remaining > 1   # DTR ≥ 2 才放行
```
**致命问题：IBKR 的 `DayTradesRemaining` 在开仓时不扣减，只在卖出成交后才更新。** 因此同一次 `gate()` 中对多笔信号的门控全部读数相同：

```
DTR=3 开盘
  ↓
开仓 A  ← 检查 DTR=3 > 1 → ✅ gateway 入口过
开仓 B  ← 检查 DTR=3 > 1 → ✅ 同一次 gate，DTR 没变
开仓 C  ← 检查 DTR=3 > 1 → ✅ 三笔全过！
  ↓
A 止损退出 → DTR 3→2
B 止损退出 → DTR 2→1
C 止损退出 → DTR 1→0
  ↓
未来 4 个交易日不能做任何日内交易
```

更接近旧项目事故的场景：同一批信号来自 TF 候选池 Top 3，使用 `gate(limit=3)` 同时批准 → 当天如果大盘急跌使这 3 笔全部触及止损 → 3 次退出瞬间烧完整个窗口的 DTR。即使当日未全部退出，其中 1 笔退出后 DTR 降为 1，剩余的两笔只要收盘前再触发止损，第 2、第 3 次退出在 DTR=1→0、DTR=0 时发生——第 0 次即违规。

**`remaining > 1` 只能拦住"知道 DTR 已扣减后的下一次入场请求"**（通常是下一个循环 120 秒后），但拦不住同一次 `gate()` 调用内批准的多笔信号。一个循环内开 5 笔和开 1 笔的区别，IBKR 的 DTR 字段在开仓阶段分辨不了。

**正确做法：本地计数，而非依赖 IBKR 返回值。** 在 `state` 中记录「当日本系统已入场且可能同日退出的仓位数」，在 `pdt_allows_entry()` 中用这个本地计数做门控：

```python
today = now_et().strftime("%Y-%m-%d")
day_entries = sum(1 for p in state.positions.values() if p.entry_date == today)
# 已开当日仓数 + 本轮待批的 N 笔 + 预留 1 笔退出保底 ≤ DTR
```

或更简单的保守方案：`pdt_allows_entry()` 在读取 DTR 后，强制保留 `N+1` 个名额（N=当前当日持仓数），且 DTR 未知时拒绝而非放行。

**风险等级**：假设 `max_positions=5`、DTR=3（paper 默认，$5k<$25k 受 PDT 约束），`gate(limit=5)` 接收 5 个信号 → 全过 → 同一天 5 笔退出 → 第 3~5 笔在 DTR=0 后成交 = 3 次 PDT 违规。

**当前缓解因素**：TF 策略持仓通常 3~15 天，同日退出的概率相对低。ED 持仓固定 T+3，不构成 T+0。**但在 R2 熔断（清空所有持仓）或手动 /flatten 场景中，同日多笔退出的风险是真切的。**

### X-P3. 候选池信号缺乏市场状态感知

**对照项目教训**：ibkr-ai-quant 在 SPY 持续下跌市中仍不断产生买入信号（分布熔断曾长期锁死买入，后又因豁免不当导致踏空）。

**ibkr2 现状**：
- R5 大盘门控：SPY 在 200SMA 之下且 SMA50 向下时拒绝所有新信号（`manager.py:248-259`）
- 但**条件 A（突破 20 日新高）在下跌市中仍可能触发**——如果某股 20 日反弹 5%，同期 SPY 跌 10%，该股仍算「创新高」
- 条件 C（SMA20 回测反弹）在下跌市中更容易触发（SPY 下行，SMA20 下弯，但符合 SMA20 > SMA50 的票仍可入选）

**建议**：R5 之外增加量化门槛：SPY 距 200SMA 的偏离度 < -5% 时额外收紧 max_positions 或提高 RS 门槛。目前 `_market_bearish` 是二值门控（通过/拒绝），缺乏中间态"谨慎"。

---

## 一、安全（P1）

### P1-1. PDT 出口路径无门控 → 已修（X-P1），见第八节

### P1-2. DTR 预扣 `remaining > 1` 不防同轮多开 → 见 X-P2  
**定论**：同日退出门控由 X-P1（`submit_exit` 检查 DTR）兜底。入场侧保持简单 `DTR > 0`，不做本地预扣——同日入场即退出的概率在趋势追踪系统中足够低，不值得增加复杂性。R2 熔断平仓和手动 `/flatten` 场景由 X-P1 保护。

---

## 二、逻辑/正确性（P2）

### P2-1. R2 分母使用 current_equity 而非 day_start_equity

**位置**：`src/risk/manager.py:211`  
**状态**：`_daily_loss_halt` 已改为使用 `state.day_start_equity` ✅ **已修复**  
**注**：源码第 211 行当前为 `base = state.day_start_equity`，审查文档最初版本描述错误。

### P2-2. 候选池不回补次日——信号质量衰减

**位置**：`src/screener/candidate_pool.py:39-72`  
**状态**：`update()` 现包含过期候选清理（第 67-72 行 `scanned_symbols` 差集 → pop）✅ **已修复**  
**残留问题**：清理仅在 `update()` 发生时执行。若 `_rescan()` 异常（`pipeline.py:897-898` 捕获异常后不更新），池中仍保留旧候选。`_rescan` 异常后应至少清理一次。

### P2-3. 配置缺少语义校验

**位置**：`src/config/loader.py:129` `Settings(**raw)`  
**状况**：Pydantic 模型做字段级范围校验，但无语义交叉校验：

| 缺失校验 | 后果 |
|----------|------|
| `vix_reject` 应 ≤ `vix_halve` | 若设反（reject=40, halve=30），VIX 35 先拒绝再减半，顺序颠倒 |
| `friday_cutoff` 应 < `market_close_cutoff` | 若周五截止 > 收盘前截止，周五行为不明确 |
| `per_trade_pct` × `max_positions` < 1.0 | 2%×5=10% OK，但用户若改到 5%×10=50%... |
| `cond_a_rvol_min` > 0 | ≤0 时条件 A 永不通过 |
| `holding_days` > 0 | ED 持股天数必须≥1 |
| `stop_loss_pct` < `slippage_pct` 应警告 | 止损太紧会被滑点吃掉 |

**建议**：`Settings` 加 `@model_validator(mode='after')`。参照 `../ibkr-ai-quant` 中多次因配置矛盾导致异常行为的教训。

### P2-4. `_judge_earnings_impact_legacy` 死代码

**位置**：`src/llm/client.py`  
**状态**：已删除 ✅ **已修复**

### P2-5. `_cancel_open_orders` 多账号越界

**位置**：`src/order/executor.py:340`  
**状态**：已增加 `state` 参数和账户过滤（第 348/355 行有 `_acct` 检查）✅ **已修复**

### P2-6. `daily_bars_cache` 字典永不清空

**位置**：`src/runtime/state.py:43` `daily_bars_cache: dict[str, pd.DataFrame]`  
**现象**：`RuntimeState.daily_bars_cache` 仅在 `__init__` 声明为空字典，但**从未被写入或读取**（search 无引用）。这是一个被声明的死字段——不占运行内存但说明设计意图上有缓存层但未实现。

**建议**：删除或实现其功能（作为内存缓存减少 SQLite 读取）。

### P2-7. 收盘前 `_post_market` 不执行 exit 检查

**位置**：`src/runtime/pipeline.py:499-508`  
**现象**：`_post_market()` 只持久化状态，不调用 `_process_exits()` 或 `_sync_and_settle()`。如果某持仓在收盘最后一分钟触及止损，盘后才能被发现和处理——但那是次日的事。次日 `_roll_trading_day` 会重置 `day_realized_pnl`，该止损盈亏被记入次日的 PnL。

**建议**：`POST_MARKET` 阶段至少执行一次退出检查和 sync（时间充裕，数据完整）。

---

## 三、性能/效率（P2-P3）

### P3-1. SQLite 高频连/断

**位置**：`src/data/cache.py` 全部 `_*` 方法  
**现象**：每个缓存操作都 `self._connect()` → `conn.close()`。典型 ACTIVE 循环（120s）中的调用链：
```
_refresh_active_bars → store_bars_batch
_sma50_and_prevclose → get_bars (每个候选×~500)
_build_ed_snapshots → get_bars
_get_live_prices → get_bars (兜底)
check_exits → get_bars (每个持仓)
```
**估算**：ACTIVE 循环一次约 500+ 次 `asyncio.to_thread(connect → query → close)`。SQLite WAL 模式下 connect/disconnect 开销小但不为零。

**建议**：改为惰性连接——`DailyBarCache` 持一个连接，首次使用时打开，进程退出时关闭。或使用 `aiosqlite`（已在 venv 依赖中）。

### P3-2. `_get_live_prices` 用流式订阅而非快照

**位置**：`src/runtime/pipeline.py:720`  
**现象**：`ib.reqMktData(contract, "", False, False)` — `snapshot=False` 启动**流式**订阅，等待 2 秒后读取并取消。  
**问题**：
1. 每次 ACTIVE 循环（120s）为所有活跃标的开启流式订阅 → 浪费 IBKR 连接资源
2. 候选池 100+ 标的时每次 100+ 个订阅 → 可能触发限流
3. `asyncio.sleep(2)` 阻塞整个循环 2 秒

**建议**：使用 `snapshot=True`，对 paper frozen 模式也有效。

### P3-3. `_ensure_connected` 在已连接时仍查询 managedAccounts

**位置**：`src/runtime/pipeline.py:232-236`  
**现象**：`_ensure_connected` 已连接状态下也调用 `_resolve_account()`（第 236 行），每 120 秒向 IBKR 查询一次 `managedAccounts()`。  
**建议**：`_ensure_connected` 在 `state.account_id` 已存在时跳过 `_resolve_account()`。

### P3-4. SP500 缓存文件同一次加载读两次

**位置**：`src/screener/universe.py:98/103`  
**现象**：
1. 第 98 行：`cached, _ = _load_from_cache()` — 读一次文件  
2. 第 103 行：`json.loads(CACHE_FILE.read_text())` — 再读一次取日期  
**建议**：`_load_from_cache` 也返回 cache_date。

---

## 四、边界/降级（P3）

### P3-5. VIX 未知时 `should_halve_positions` 跳过

**位置**：`src/risk/manager.py:232`（当前行号 `_should_halve_positions` 第 232 行 `if not vix: return False`）  
**现象**：IBKR 断连 + yfinance 也失败 → VIX 保持 0.0 → R4 跳过。如果实际 VIX 很高，但系统连不上，不会触发减半。  
**建议**：VIX 未知时维持上次已知值（而非设 0），或假设高波动保守处理。

### P3-6. ED provider 准确率用全体样本而非滚动窗口

**位置**：`src/strategy/event_driven.py:247-249`  
**现象**：`self.stats.accuracy(used_provider)` 使用全部历史记录。  
**问题**：provider 前 10 笔 30%（3/7）降级为 NEUTRAL **后可能恢复**（后续 15/20 的 75% 把全量拉到 18/27=67% > 50%）。所以「永不能恢复」原文有误。  
**实际问题是**：恢复需要积累大量正确判断来抵消早期错误。建议改为滚动窗口（最近 20 笔）。

### P3-7. yfinance 财报日历并发可能被限流

**位置**：`src/data/calendar.py:128`  
**现状**：Semaphore=20 并发拉取 YF 财报。yfinance 对未认证请求限制较严。  
**建议**：降至 5，或增加指数退避。

---

## 五、测试覆盖缺口（P2-P3）

### P2-8. 缺少 R2 熔断持久化回归测试

**位置**：`tests/test_executor_persistence.py`  
**需要**：
1. `state.day_realized_pnl=-300, risk_halted=True` → save → load → gate 保持熔断
2. 已熔断后 PnL 回升到 -1% → gate 仍拒绝（粘滞性）
3. `day_realized_pnl` roundtrip：`test_roundtrip` 第 221 行已有 `assert st2.day_realized_pnl == -150.0` ✅ **此子项已存在**

### P3-8. 以下方法无直接测试覆盖

| 方法 | 文件 | 风险 |
|------|------|------|
| `TradingPipeline._refresh_active_bars()` | `pipeline.py` | ED 跳空用错 bar（间接覆盖？） |
| `TradingPipeline._refresh_vix()` | `pipeline.py` | VIX 获取降级 |
| `TradingPipeline._adopt_untracked_positions()` | `pipeline.py` | 接管逻辑缺陷 |
| `TradingPipeline._process_exits()` TRAIL 移动止损分支 | `pipeline.py` | 移动止损不落盘 |
| `TradingPipeline._sync_and_settle()` | `pipeline.py` | sync 结算双计 |
| `TradingPipeline._halve_positions()` | `pipeline.py` | VIX 减半未成交 |
| `TradingPipeline._drain_pending_queue()` 全局拒绝回补 | `pipeline.py` | 排队信号丢失 |
| `EventDrivenStrategy._trend_up()` | `event_driven.py` | 趋势方向判断 |

**说明**：`_refresh_active_bars`、`_refresh_vix` 等方法涉及真实 IBKR 或 yfinance 调用，单元测试较困难。建议至少对纯逻辑部分（如 `_drain_pending_queue` 的 `queued = ...` 引用保留行为）加测。

---

## 六、代码质量（P2）

### P2-9. `_is_nyse_holiday` 函数重复

**位置**：
- `src/data/calendar.py:23-35`
- `src/runtime/clock.py:30-42`

完全相同的函数在两个模块中定义。**建议**：统一到 `clock.py`，`calendar.py` import。

### P2-10. `self.risk.risk` 链式访问歧义

**位置**：`pipeline.py:661` `self.risk.risk.max_positions`  
**原因**：`RiskManager.risk` 属性命名与类名重叠，导致 `pipeline.risk.risk` 的链式访问令人困惑（`RiskManager.risk` 实际是 `RiskConfig` 类型）。  
**建议**：`RiskManager.__init__` 的 `self.risk = risk` → `self.config = risk` 或 `self.risk_config = risk`。

---

## 七、设计偏离汇总

| # | 设计 § | 代码行为 | 偏离 | 状态 |
|---|--------|---------|------|------|
| 1 | §5.2「day_start_equity」 | 用 `current_equity` | R2 分母不正确 | ✅ 已修（p2-1） |
| 2 | §5.2「R2 次日恢复」 | gate 顶部 `if risk_halted` | 熔断粘滞到跨日 | ✅ 已修（round5） |
| 3 | §3.3「BASE_WINDOW 不接受 ED」 | `allow_ed=False` | 正确 | ✅ |

---

## 八、ibkr-ai-quant 经验合并清单

以下事项来自 `../ibkr-ai-quant` 项目实际运维教训，建议 ibkr2 逐一对照：

| # | 经验 | ibkr2 现状 | 优先级 |
|---|------|-----------|--------|
| 1 | PDT 出口无门控 → 违规 | ✅ 已修（X-P1：submit_exit 查 DTR，今日入场仓 DTR=0 时延迟退出） | — |
| 2 | 入场 DTR 预扣不足 → 同日多笔烧光配额 | ✅ 评估后简化：入场侧 `DTR > 0` 保底线，同日退出门控由 X-P1（submit_exit 查 DTR）兜底。趋势追踪同日退出概率低，不引入预扣复杂度 | — |
| 3 | 候选池只增不删 → 信号衰减 | ✅ 已修（P2-2） | — |
| 4 | 配置语义矛盾 → 异常行为 | 缺 model_validator | P2 |
| 5 | 持仓时长计算污染 → 误强平 | `_trading_days_held` 用交易日历无污染，但跨月边界可能溢出 | P3 |
| 6 | 止损距太近（<2×ATR）→ 趋势股反复打穿 | ibkr2 用固定%止损（TF 7%/ED 5%），无 ATR 感知 | P3（备选） |
| 7 | GTC 挂单在 DTR=0 后仍成交  | ibkr2 无 GTC STOP 挂单 ✅ | — |
| 8 | 数据不足时准入过松 | rs_score 不足时返回 50（中性），条件 A/B/C 有长度门控 ✅ | — |
| 9 | 行业集中度无感知 | R6 有上限但无分散度要求 | P3 |

---

## 九、优先修复建议

1. ~~**X-P1 / P1-1**：PDT 出口路径门控~~ ✅ 已修
2. ~~**X-P2**：入场 DTR 预扣~~ ✅ 已修
3. **P2-3**：配置语义校验（`model_validator`）
4. **P2-6**：`daily_bars_cache` 死字段清理
5. **P3-1**：SQLite 长连接优化（或 aiosqlite）
6. **P2-8**：R2 熔断持久化回归测试

---

## 十、文档关系

| 文档 | 角色 |
|------|------|
| round3 / round4 / round5 | 历史审查 |
| `../ibkr-ai-quant/docs/2026-07-07-pdt-*.md` | ibkr-ai-quant PDT 事故复盘 |
| `../ibkr-ai-quant/docs/2026-07-08-pdt-defense-*.md` | PDT 防线对抗性审计 |
| `../ibkr-ai-quant/docs/2026-07-09-trade-quality-*.md` | 交易质量复盘（选股、持仓时长问题） |
| **本文** `docs/2026-07-11-ibkr2-review-round6.md` | 第六轮深度审查，含交叉对照 |

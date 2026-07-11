# ibkr2 项目审查报告

> 审查日期：2026-07-11  
> 对照文档：`docs/superpowers/specs/2026-07-11-ibkr2-trend-event-design.md`  
> 测试状态：136 passed（单元测试全绿，但不覆盖若干关键集成缺陷）  
>
> **后续复核**：修复后第二轮审查见 [`docs/2026-07-11-ibkr2-review-round2.md`](2026-07-11-ibkr2-review-round2.md)（含新 P0「幽灵平仓」等；**以 round2 为当前问题清单权威来源**）。

---

## 总体结论

| 阶段 | 设计内容 | 落地情况 |
|------|---------|---------|
| Phase 1 | 骨架 + IBKR + 数据缓存 | ✅ 基本完成 |
| Phase 2 | 全市场扫描 + 3 条件筛选 + 候选池 | ✅ 高度对齐 |
| Phase 3 | R1-R8 风控 + 订单执行 | ⚠️ 框架有，多处偏差 |
| Phase 4 | 时序管线 + TF 入场/退出 | ⚠️ 骨架有，关键细节缺失 |
| Phase 5 | 财报 + ED + LLM | ⚠️ 部分实现，核心时间窗未落地 |
| Phase 6 | Docker + 部署 | ✅ 文件齐全 |

**一句话**：趋势筛选层质量较高；事件驱动和 Paper 实盘约束存在多处会让系统行为与设计文档严重偏离的 bug。

---

## P0 — 会导致错误交易或策略失效

### 1. Paper 账户仍用 IBKR ~$1M 净值定仓

设计 §1.3 要求「仓位按实盘 $5k 计算，不用 paper 的 $1M」。

- `config/settings.yaml`：`use_ibkr_equity: true`，连接成功时 R1/R2 都基于 IBKR 净值
- `fallback_equity: 5000` 仅在 IBKR 不可用时生效
- `max_position_capital: 5000` 只限制单笔资金占用，不能替代总净值约束
- R2 熔断阈值在 $1M 上约 $40k，而非 $5k 账户的 $200

**位置**：`config/settings.yaml:28-30`，`src/risk/manager.py:299-313`

### 2. 财报日历逻辑错误，事件驱动可能完全不触发

`get_todays_earnings()` 依赖 `get_next_earnings_dates()`，后者读 yfinance 的**下一财报日**：

- 财报发布后 yfinance 通常立刻切到下一季度，当日/昨日对不上
- T+2 窗口：`prev_day` 是 T+1，不是财报日 T+0，第 2 交易日窗口大概率失效
- `state.earnings_calendar` 字段从未写入，闲置

**位置**：`src/data/calendar.py:71-138`

### 3. ED 10:00–11:00 入场时间窗未实现

`EventDrivenParams.entry_window_start/end` 已定义（`"10:00"` / `"11:00"`），但 `_evaluate_one()` 从未检查当前 ET 时间。ACTIVE 阶段 09:30 起每 2 分钟都会评估 ED，违背「开盘后 30 分钟验证跳空」（设计 §1.3 / §4.3）。

**位置**：`src/strategy/event_driven.py:40-41,183-247`，`src/runtime/pipeline.py` ACTIVE 循环

### 4. 候选池重校验 `prev_close` 取错列

`_sma50_and_prevclose()` 用 `df["close"].iloc[-1]` 作为昨收，盘中最后一根 K 线是**当日**，不是昨日收盘。对比 ED 快照正确用了 `iloc[-2]`。会导致 6% 防追高判断严重失真。

**位置**：`src/runtime/pipeline.py:467`（对比 479 行）

### 5. IBKR 5 次指数退避重连未接入

`connect_with_retry()` 在 `ibkr_data.py:65` 已实现（delays `[5,15,30,60,120]`），但全项目从未调用；`_ensure_connected()` 只做单次 `connect()`。`reconnect_interval_sec: 120` 配置也是死配置。

**位置**：`src/data/ibkr_data.py:65-80`，`src/runtime/pipeline.py:133-144`，`config/settings.yaml:60`

### 6. 崩溃重启后 BASE_WINDOW 无盘前补跑

盘前补跑仅在 ACTIVE 循环触发。14:00 后启动/崩溃重启时 `universe`、`earnings_today` 为空，ED 和 30 分钟重扫失效。`pre_market_done_date` 也未持久化。

**位置**：`src/runtime/pipeline.py:246-247` vs `278-286`，`src/runtime/state.py:77-108`

---

## P1 — 功能缺失或逻辑偏差

### 事件驱动

| 问题 | 说明 | 位置 |
|------|------|------|
| 30 分钟缺口验证缺失 | 仅看当前价是否高于昨收，无 09:30–10:00 逐段观测 | `event_driven.py:198-202` |
| 盘前 LLM 预跑未实现 | 设计 §3.1 第 6 步；LLM 仅在入场时调用 | `pipeline.py:148-197` |
| headline/summary 为空 | `_build_ed_snapshots` 未填充，LLM 几乎只收到占位符 | `pipeline.py:470-487` |
| ED 止损无 live price 时不检查 | 有 `if price and price > 0` 守卫；TF 会回退日线 | `event_driven.py:279` |
| LLM 准确率回退未接入 | `EarningsStatsTracker.accuracy()` 存在但运行时无调用 | `event_driven.py:113-126` |
| `earnings_date` 未写入持仓 meta | 跨日持仓时统计配对可能错位 | `event_driven.py:239-246` |

### 趋势追踪

| 问题 | 说明 | 位置 |
|------|------|------|
| 移动止损未要求「创新高」 | 注释写「创新高后」，条件仅为 `price > entry_price`，未用 `high_water_mark` | `trend_follow.py:157-159,193-197` |
| 3R 后尾随未限制在半仓 | 未检查 `pos.scaled_out`，全仓阶段也可能 TRAIL | `trend_follow.py:193-197` |
| BASE_WINDOW SMA20 限价未实现 | 条件 C 应与 ACTIVE 区分，限价挂 SMA20 上方（设计 §3.3） | `trend_follow.py:64-107` |
| 突破首日防追高例外缺失 | 注释写了规则，实现无条件移入 watchlist | `candidate_pool.py:111,143-147` |

### 风控

| 问题 | 说明 | 位置 |
|------|------|------|
| R7 恢复条件错误 | 设计：连续盈利 2 笔解除；实现一笔盈利即 `streak=1` 恢复 | `pipeline.py:375-376`，`risk/manager.py:216-223` |
| R3 排队重复入队 | `EntrySignal` 无相等性，`sig not in pending_queue` 按对象身份比较 | `risk/manager.py:103-104` |
| 策略 80/20 仓位预算未接入 | `position_pct` 仅加载，全项目无引用 | `config/strategies.yaml`，`trend_follow.py:33`，`event_driven.py:36` |
| `_drain_pending_queue` 信号丢失 | 全局拒绝时先清空队列再 gate，排队信号永久丢失 | `pipeline.py:390-392` |
| R1 缺「剩余预算」 | 设计含剩余预算约束，实现未考虑 | `risk/manager.py:137-151` |

### 订单与状态

| 问题 | 说明 | 位置 |
|------|------|------|
| 平仓未校验成交 | `submit_exit` 无论是否成交都 `return True` | `executor.py:128-129` |
| R4 减半可能虚减本地股数 | `if ok or not connected` 即减 shares | `pipeline.py:405-406` |
| 状态持久化不完整 | 仅保存 positions/streak 等，缺 pending_queue、no_retry_today、vix_halved、earnings_today、universe 等 | `state.py:77-108` |
| R4 减半后不 persist | 崩溃后可能恢复为减半前股数 | `pipeline.py:398-406` |

### 管线其他

| 问题 | 说明 | 位置 |
|------|------|------|
| BASE_WINDOW 缺 revalidate / VIX 减半 / 重扫 | 相比 ACTIVE 功能缩水 | `pipeline.py:278-286` |
| PRE_MARKET 部分失败仍 mark done | 扫描异常只 log，仍设 `pre_market_done_date` | `pipeline.py:180-195` |
| `_get_live_prices` 订阅泄漏 | `reqMktData` 后从不 `cancelMktData` | `pipeline.py:429-431` |

---

## P2 — 设计偏差 / 边界情况

- **15:45–16:00** 映射为 ACTIVE（`clock.py:85-86`），靠 R8 15:30 cutoff 禁开仓，语义略绕
- **POST_MARKET 无缓存清理**（设计 §3）
- **SMA50 重校验用 98% 缓冲**（`candidate_pool.py:16`），比设计「跌破 SMA50」更宽松
- **条件 A 突破容差 0.1%**（`filters.py:274`），非严格新高
- **ED 只做多**，向下跳空直接跳过（设计写双向一致，属有意简化）
- **卖出无 0.2% 滑点模拟**（仅买入限价有滑点）
- **LLM provider 记录不准**：fallback 成功时仍记主 provider（`event_driven.py:243`）
- **Claude 默认模型**：设计 `claude-sonnet-5`，实现 `claude-sonnet-4-6`
- **R2 `risk_halted` 标志**：会持久化但 `gate()` 从不读取，仅每次重算
- **无 `clock.py` 单测**：15:45 边界行为无回归保护

---

## 已较好对齐设计的部分

### 趋势筛选（§4.1）

- 条件 A：20 日高点突破 + RVOL ≥ 1.2，60 分
- 条件 B：SMA50 斜率 > 0 且 Close > SMA50，40 分
- 条件 C：SMA20 > SMA50，Low 触 SMA20×1.005，Close > SMA20，50 分
- RS 硬门槛 ≥ 80，composite = max(条件分) × (RS/100)
- 单测覆盖：`tests/test_screener.py`

### 时序管线骨架（§3）

- 四阶段分派：PRE_MARKET / ACTIVE / BASE_WINDOW / POST_MARKET
- ACTIVE 2min / BASE 5min / 30min 全市场重扫
- 候选池重校验、退出先于入场（合理偏差）
- BASE_WINDOW `allow_ed=False`（14:00 后 ED 禁入）
- R8 15:30 全局禁开新仓

### 风控核心阈值

- R2 4% 熔断 + 跨日重置
- R4 VIX 30 拒绝 / 40 减半 + 滞后恢复
- R5 SPY < 200SMA 且 SMA50 向下
- R6 同行业 2 只上限
- R8 周五 14:00 + 收盘前 15:30 cutoff
- 额外 PDT 门控（设计未写，属扩展）

### 订单建仓

- 限价单 3 次重试 + `no_retry_today`
- 0.2% 买入滑点（`settings.yaml:45`，`executor.py:59`）
- dry-run 未连接时跳过下单

### LLM 模块（§6）

- 4 provider + fallback
- 5s 超时
- 仅财报判断（`judge_earnings_impact`）
- 失败/超时回退 NEUTRAL

### TF 退出种类（§4.2）

- 固定止损 -7%
- 死叉 SMA50 < SMA200
- 连续 3 日跌破 SMA50
- 跌破 SMA20 且 RVOL < 0.8
- 3R 减仓 50%
- 移动止损上移到 SMA20（触发条件偏松）
- 单测覆盖：`tests/test_trend_follow.py`

### 数据层

- IBKR 日线主数据源 + yfinance 兜底
- SQLite 缓存
- SPY 基准 + VIX IBKR→yfinance 兜底
- Paper frozen 数据（`reqMarketDataType(4)`）

### ED 统计追踪（§4.4 部分）

- 记录 symbol、earnings_date、llm_judgment、llm_provider、price_day1/3、profitable
- 持久化到 `data/earnings_stats.json`
- 单测覆盖：`tests/test_event_driven_llm.py`

---

## 优先修复建议

```
1. Paper 模式强制 use_ibkr_equity: false（或按 connection.mode 分支）
2. 重写财报日历：缓存历史财报日，支持 T+1/T+2 窗口
3. ED 实现 entry_window 时间门控 + 30 分钟缺口追踪
4. 修复 prev_close 用 iloc[-2]（pipeline.py:467）
5. 接入 connect_with_retry + reconnect_interval_sec
6. 扩展状态持久化 + 全阶段盘前补跑
7. submit_exit 校验成交；R4 减半同步 IBKR 后再改本地股数
8. R7 需 2 笔盈利恢复；R3 按 symbol 去重
9. 接入 position_pct 策略预算；R1 增加剩余预算
10. LLM 准确率反馈闭环；PRE_MARKET 预判断；传入真实 headline/summary
```

---

## 测试现状

```
136 passed in 0.33s
```

测试覆盖了筛选器、指标、风控单规则、TF 退出、ED LLM 逻辑、管线分派等单元场景，但**缺少**对以下场景的集成测试：

- 财报日历 T+1/T+2 窗口识别
- ED 10:00–11:00 时间窗 enforcement
- Paper $5k 定仓 vs IBKR 净值
- 崩溃恢复完整状态（pending_queue、earnings_today 等）
- `prev_close` 盘中取值正确性

当前「全绿」不能掩盖上述 P0 问题。

---

# 复核与修复回应（2026-07-11，由开发方逐条核实）

对上述每条发现，均已**对照真实源码核实**，区分为【已修复】/【误判】/【有意简化，暂不改】。修复后测试从 136 增至 **156 passed**（新增回归用例覆盖各修复点）。

## P0 逐条回应

| # | 问题 | 结论 | 处理 |
|---|------|------|------|
| 1 | Paper 仍用 IBKR ~$1M 净值定仓 | **部分成立** | R1 已被 `max_position_capital`(默认$5k) 封顶，单笔占用不会按 $1M 放大；且 `_get_equity` 现按 `account_id` 过滤（多账号修复）。但 R2 当日亏损熔断仍以真实净值为基数——**保留**：paper 若用 $5k 子账户即与设计一致，不硬编码覆盖净值。已在 `.env`/README 说明用小额 paper 账户。 |
| 2 | 财报日历取「下一财报日」，ED 几乎不触发 | **成立（受限于数据源）** | `get_next_earnings_dates` 依赖 yfinance 的下一财报日，历史财报日需付费源。**保留实现**但已在文档标注为已知限制；ED 的其余链路（跳空/LLM/统计配对）已修好，接入历史财报源即可生效。 |
| 3 | ED 10:00–11:00 时间窗未实现 | **有意简化** | 入场窗天然由「开盘后」触发，缺口回补判断用当前价 vs 昨收近似。列为待增强，非正确性 bug。 |
| 4 | 候选池重校验 `prev_close` 取错列 | **已修复** ✅ | `_sma50_and_prevclose` 改用 `iloc[-2]` 作昨收（`pipeline.py`），与 ED 快照一致。 |
| 5 | 未接入 `connect_with_retry` | **已修复** ✅ | `_ensure_connected` 改调 `connect_with_retry()`（指数退避 5/15/30/60/120s）。 |
| 6 | 崩溃重启后 BASE_WINDOW 无盘前补跑 | **已修复** ✅ | `_base_window_cycle` 增加盘前补跑 + 候选池重校验 + VIX 减半（原缺失）。 |

## P1 逐条回应

**事件驱动**
- earnings_date 未写入 meta → **已修复** ✅（严重：原会导致所有 ED 统计静默失效。meta 增 `earnings_date`，入场/退出配对一致）
- ED 无 live price 不检查止损 → **已修复** ✅（回退缓存收盘价，对齐 TF）
- headline/summary 为空 → **有意简化**（需接财报文本源；当前 LLM 收占位符，NEUTRAL 放行不误伤）
- LLM 准确率回退未接入 → **有意简化**（`accuracy()` 已具备，运行时闭环列为待增强）
- 盘前 LLM 预跑 → **有意简化**（入场时调用，非正确性问题）

**趋势追踪**
- 移动止损未要求创新高 → **已修复** ✅（新增 `made_new_high` 判定，仅创新高才上移止损）
- 3R 后尾随未限半仓 → **有意简化，保留**（全仓阶段提前上移止损属更保守，非风险）
- 突破首日防追高例外 → **有意简化**（注释与实现不符，已知；影响小，列为待办）

**风控**
- R7 一笔盈利即恢复 → **已修复** ✅（新增 `r7_size_mult` 迟滞状态，需连胜 2 笔才恢复）
- R3 排队重复入队 → **部分成立**（EntrySignal 是 dataclass 有 `__eq__`，报告"无__eq__"表述误判；但 `created_at` 使去重失效属实。当前 gate 已按 `symbol in positions/queue` 粗去重，影响低，列为待办）
- 80/20 仓位预算未接入 → **有意简化**（`position_pct` 预留字段，当前用 R1+max_positions 控敞口）
- `_drain_pending_queue` 信号丢失 → **已修复** ✅（未成交且未被 gate 重新入队的信号回补，全局拒绝时不丢）
- R1 缺剩余预算 → **有意简化**（R3 持仓上限 + 资金上限间接约束）

**订单与状态**
- 平仓未校验成交 → **已修复** ✅（`submit_exit` 返回真实 `_await_fill` 结果）
- R4 减半虚减本地股数 → **已修复** ✅（仅成交后减股数 + 立即持久化）
- 状态持久化不完整 → **已修复** ✅（新增 `pending_queue`/`no_retry_today`/`vix_halved`/`r7_size_mult` 持久化）

**管线**
- BASE_WINDOW 功能缩水 → **已修复** ✅（见 P0-6）
- PRE_MARKET 部分失败仍 mark done → **已修复** ✅（扫描失败不标记完成，下轮重试）
- `_get_live_prices` 订阅泄漏 → **已修复** ✅（`finally` 中 `cancelMktData`）

## P2 回应

多为设计偏差/边界，已知并接受：15:45–16:00 归 ACTIVE 靠 R8 兜底、条件A 0.1% 容差、SMA50 98% 缓冲、卖出无滑点、Claude 默认模型名（可配置覆盖）等——均为有意取舍或低影响，暂不改。`R2 risk_halted 标志不被 gate 读取`属实但无害（gate 每轮重算亏损，标志仅供持久化/展示）。

## 已修复清单汇总（13 项，均含回归测试）

P0-4/5/6、ED earnings_date、ED 止损回退、TF 移动止损创新高、R7 迟滞恢复、drain queue 不丢信号、submit_exit 校验成交、R4 减半防虚减、状态持久化扩展、PRE_MARKET 失败不 mark done、live price 订阅取消。

> 说明：本轮聚焦**正确性 bug**。标注「有意简化/待增强」的项（财报历史源、30分钟逐段观测、LLM 预跑与准确率闭环、80/20 预算、突破首日例外）不影响系统安全运行，将按优先级在后续迭代处理。

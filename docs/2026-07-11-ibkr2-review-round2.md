# ibkr2 第二轮审查报告

> 审查日期：2026-07-11（下午）  
> 对照文档：  
> - `docs/superpowers/specs/2026-07-11-ibkr2-trend-event-design.md`  
> - `docs/2026-07-11-ibkr2-review-cursor.md`（第一轮 + 开发方修复回应）  
> 范围：`src/runtime/`、`src/risk/`、`src/order/`、`src/strategy/`、`src/screener/`、`src/data/`、`src/llm/`、`src/notify/`、`config/`  
> 方法：对照设计逐行复核源码；验证「已修复」声称；挖掘第一轮未覆盖问题

---

## 总体结论

第一轮修复的 **13 项正确性 bug** 经复核大多属实（prev_close、重连、R7 迟滞、queue 回补、submit_exit 成交校验、R4 虚减本地股数、PRE_MARKET 失败不 mark done、live price 取消订阅等）。

但本轮发现：

1. **新 P0：dry-run / 断连时「幽灵平仓」**——本地持仓被清掉，IBKR 侧仍在
2. **旧 P0 中 3 项仍未解决**（财报日历、ED 时间窗、Paper R2 基数）
3. **若干「已修复」表述偏乐观**（状态持久化、earnings_date 注入）
4. **十余项新 P1/P2**（TF 入场价滞后、/flatten 不结算、R4 标记提前置位等）

**一句话**：筛选层与已修正确性路径可用；**退出状态机与事件驱动数据源仍是最大风险面**，上 paper 前至少应修掉幽灵平仓 + 财报日历。

---

## 一、第一轮问题复核状态

| # | 问题 | 第一轮回应 | 本轮复核 |
|---|------|-----------|---------|
| P0-1 | Paper 用 ~$1M 定仓 | 部分成立/保留 | **仍在**：R1 有 `max_position_capital` 封顶；**R2 熔断仍按 IBKR 净值** |
| P0-2 | 财报日历取「下一财报日」 | 已知限制/保留 | **仍在**；且 T+2 窗口代码也未覆盖 |
| P0-3 | ED 10:00–11:00 未实现 | 有意简化 | **仍在**（参数死配置） |
| P0-4 | `prev_close` 取错列 | 已修复 | ✅ `pipeline.py:568` 用 `iloc[-2]` |
| P0-5 | `connect_with_retry` 未接入 | 已修复 | ✅ `_ensure_connected` 已调用 |
| P0-6 | BASE_WINDOW 无盘前补跑 | 已修复 | ✅ `_base_window_cycle` 已补跑 + revalidate + VIX |
| P1 | ED `earnings_date` meta | 已修复 | ⚠️ 字段有，但 pipeline **注入 `trading_day` 而非真实财报日** |
| P1 | 状态持久化扩展 | 已修复 | ⚠️ 子集已修；`universe`/`earnings_today`/`pre_market_done_date` **仍未持久化** |
| P1 | 平仓成交校验 | 已修复 | ✅ `submit_exit` 返回 `_await_fill`；但上层 PnL 仍用 live 价 |
| P1 | R7 连胜 2 笔恢复 | 已修复 | ✅ |
| P1 | drain queue 不丢信号 | 已修复 | ✅ |
| P1 | R4 减半防虚减 | 已修复 | ✅ 仅成交后减股数；但 **`vix_halved` 在减半前就置位**（新问题） |
| P1 | live price 订阅取消 | 已修复 | ⚠️ `_get_live_prices` 已修；**VIX 订阅仍泄漏** |

---

## 二、P0 — 会导致错误交易或状态严重错乱

### R2-P0-1. dry-run / 断连时「幽灵平仓」（新发现）

> **状态：✅ 已修复（2026-07-11）**。`_process_exits` 改为 `if not ok: continue`——
> 无论连接与否，`submit_exit` 未确认成交就不本地减仓/删仓/结算。新增回归
> 测试 `tests/test_adoption.py::TestGhostLiquidation`（断连触发止损→持仓保留、streak 不变）。

**严重度**：P0  
**位置**：`src/runtime/pipeline.py:421-433`，`src/order/executor.py:120-122`

```python
# executor: 未连接时返回 False
if state.ib is None or not state.connected:
    LOG.warning("[dry-run] 未连接 IBKR，跳过平仓: ...")
    return False

# pipeline: 仅在 connected 时才因失败跳过
ok = await self.executor.submit_exit(...)
if not ok and self.state.connected:
    continue  # 断连时不会 continue！

# 随后仍执行本地减仓 / 删仓 / 结算 PnL
pos.shares -= d.exit_shares   # 或
self._settle_closed(...); self.state.positions.pop(...)
```

**现象**：断连或 dry-run 时，`submit_exit` 返回 `False`，但条件写成 `if not ok and connected: continue`。未连接时**仍会**本地清仓并结算 streak/ED 统计，与 IBKR 实际持仓脱节。从 `positions.json` 恢复的持仓可在断连期间被「幽灵清掉」。

**设计期望**：断连时持仓不变；dry-run 只 log 不改状态。  
**修复建议**：改为 `if not ok: continue`（无论 connected）；或 dry-run 单独分支且禁止改 `positions`。

---

### R2-P0-2. 财报日历仍取「下一财报日」，ED 几乎不触发（旧 P0-2，仍在）

**位置**：`src/data/calendar.py:71-138`

- `get_next_earnings_dates` 读 yfinance `calendar["Earnings Date"][0]`（下一财报日）
- 财报发布后 yfinance 通常立刻切到下一季度 → 当日匹配失败
- `get_todays_earnings` 只匹配 `ed == 今日` 或 `ed == 上一交易日`，**设计要求的 T+2（第 2 个交易日）完全缺失**

**影响**：事件驱动策略在真实财报日大概率零触发；即便偶发命中，T+2 窗口永远失效。

---

### R2-P0-3. ED 入场时间窗未实现（旧 P0-3，仍在）

**位置**：`src/strategy/event_driven.py:40-41,184-249`；`config/strategies.yaml`

`entry_window_start/end`（`"10:00"`/`"11:00"`）已加载，`_evaluate_one` 从未检查当前 ET 时间。ACTIVE 从 09:30 起每 2 分钟评估 ED，违背「开盘后 30 分钟验证跳空」（设计 §1.3 / §4.3）。

开发方标为「有意简化」——若接受简化，应同步改设计文档；否则属未完成需求。

---

### R2-P0-4. Paper R2 熔断基数仍可能按 ~$1M（旧 P0-1，部分仍在）

**位置**：`config/settings.yaml`（`use_ibkr_equity: true`）；`src/risk/manager.py:_daily_loss_halt` / `_get_equity`

- R1 单笔有 `max_position_capital`（默认 $5k）封顶 → 单笔不会按 $1M 放大
- R2 日亏 4% 仍以 IBKR 真实净值为基数 → $1M paper 账户阈值约 $40k，而非 $5k 账户的 $200

**修复建议**：`mode=paper` 时强制 `use_ibkr_equity=false`，或 R2 也用 `fallback_equity` / 独立 `risk_equity_cap`。

---

## 三、P1 — 功能缺失或逻辑偏差

### R2-P1-1. `_build_ed_snapshots` 把 `earnings_date` 写成交易日（新强调）

**位置**：`src/runtime/pipeline.py:583-589`

```python
earnings_date=self.state.trading_day,  # T+1 窗口时这是「今天」而非真实财报日
```

meta 字段虽已传递，但生产路径注入错误日期 → ED 统计/分析失真。应传入 calendar 映射中的真实 `ed`。

---

### R2-P1-2. 平仓 PnL 用快照价而非成交价（新发现）

**位置**：`pipeline.py:432` → `_settle_closed(pos, live_prices.get(...))`

`submit_exit` 已确认成交，但未返回 `avgFillPrice`；R7 streak 与 ED 盈亏用 live 价结算，可能与真实成交价偏差。

**修复建议**：`submit_exit` 返回 `(bool, fill_price)`，结算一律用成交价。

---

### R2-P1-3. 平仓超时可能重复卖出（新发现）

**位置**：`executor.py:_await_fill`；`pipeline.py:421-423`

超时返回 `False` 时本地不减仓（connected 时），下轮会再发市价卖单。若首单实际已部分/全部成交，可能超卖。

**修复建议**：超时先撤单 + `reqPositions` 校准，再决定是否重试及数量。

---

### R2-P1-4. R4 `vix_halved` 在减半成交前就置位（新发现）

**位置**：`src/risk/manager.py:220-222`

```python
if vix > self.risk.vix_halve:
    state.vix_halved = True  # 在 _halve_positions 执行前就置位
    return True
```

若减半下单全部失败，标记已 True → 本轮不再重试，直到 VIX 回落到恢复阈值。高波动时可能错过强制减仓。

**修复建议**：仅在至少一笔减半成交后置位；或失败时回滚标记。

---

### R2-P1-5. `sync_positions` 静默删仓不结算（新发现）

**位置**：`src/order/executor.py:200-204`

本地有、IBKR 已无时直接 `pop`，不调用 `_settle_closed` → R7 streak / ED 统计丢失；也无法区分「止损成交」与「外部平仓」。

---

### R2-P1-6. `/flatten`、`/close` 不更新 R7 / ED 统计（新发现）

**位置**：`src/notify/commands.py:90-116`

手动平仓成功后只 `pop`，不走 `_settle_closed` → streak、earnings_stats 与真实交易脱节。

---

### R2-P1-7. TF 入场价用扫描时 `last_price`，未用实时价（新发现）

**位置**：`src/strategy/trend_follow.py:87-96`

`TF.evaluate` 用 `cand.last_price`（盘前/重扫时收盘价）定 `entry_price`/止损；`revalidate` 不刷新 `last_price`；pipeline 不把 `live_prices` 传给 TF。

ACTIVE 盘中可能仍用过时价格做 R1 定仓与止损计算。

---

### R2-P1-8. 全市场重扫不刷新 `earnings_today`（新发现）

**位置**：`src/runtime/pipeline.py:649-661`

`_rescan` 只更新候选池，不重拉财报日历。盘中新进候选池的财报标的当日不会被 ED 评估。

---

### R2-P1-9. 30 分钟缺口验证仍为单点快照（旧，仍在）

**位置**：`event_driven.py:199-203`

仅看评估时刻 `current_price <= prev_close`；无 09:30–10:00 观察期状态机。与时间窗未实现叠加，早盘可能在缺口尚未确认时入场。

---

### R2-P1-10. 状态持久化仍不完整（旧「已修复」偏乐观）

**已持久化**：positions、pending_queue、no_retry_today、vix_halved、r7_size_mult、streak 等。  
**仍未持久化**：`universe`、`earnings_today`、`pre_market_done_date`、`earnings_calendar`。

盘中崩溃后，在 PRE_MARKET 重跑完成前 ED 窗口为空；若扫描失败，整日无 ED。

---

### R2-P1-11. `screener.yaml` 的 `sma50_slope_days` 未接入（新发现）

**位置**：`filters.py:112` 加载；`indicators.py:147` 硬编码 `slope(..., 3)`

改 YAML 无效。

---

### R2-P1-12. Paper 模式无 `use_ibkr_equity` 自动联动（旧延伸）

`connection.mode=paper` 时不会自动关闭 `use_ibkr_equity`，依赖人工配置，易踩 R2 失真。

---

## 四、P2 — 设计偏差 / 死参数 / 边界

| ID | 问题 | 位置 | 备注 |
|----|------|------|------|
| R2-P2-1 | VIX `reqMktData` 无 `cancelMktData` | `pipeline.py:614-630` | live prices 已修，VIX 未修 |
| R2-P2-2 | BASE_WINDOW 无 30min 全市场重扫 | `pipeline.py:_base_window_cycle` | ACTIVE 有，午后无 |
| R2-P2-3 | `reconnect_interval_sec` 死参数 | `settings.yaml` | 实际用 `reconnect_delays` |
| R2-P2-4 | `position_pct` 80/20 未引用 | `strategies.yaml` | 有意简化 |
| R2-P2-5 | `universe.cache_daily` 未读取 | `settings.yaml` | universe 自建日期逻辑 |
| R2-P2-6 | `.env` 的 `LLM_MODEL` 未接线 | `loader.py` | 仅 YAML/provider 默认 |
| R2-P2-7 | LLM fallback 成功仍记主 provider | `event_driven.py:244` | 统计失真 |
| R2-P2-8 | headline/summary 空占位符 | `_build_ed_snapshots` | LLM 几乎只收占位符 |
| R2-P2-9 | 盘前 LLM 预跑未实现 | PRE_MARKET | 设计 §3.1 第 6 步 |
| R2-P2-10 | LLM `accuracy()` 无运行时闭环 | `event_driven.py` | 有方法未调用 |
| R2-P2-11 | 突破首日防追高例外缺失 | `candidate_pool.py` | 注释与实现不符 |
| R2-P2-12 | watchlist 只进不出 | `candidate_pool.py` | 无回迁机制 |
| R2-P2-13 | TF 死叉用状态非下穿事件 | `trend_follow.py` | SMA50\<SMA200 即退 |
| R2-P2-14 | yfinance `auto_adjust=True` | `yfinance_fallback.py` | 可能扭曲跳空 OHLC |
| R2-P2-15 | 财报日期类型处理不全 | `calendar.py:91-94` | 非 str 的 datetime 可能静默失败 |
| R2-P2-16 | R3 去重因 `created_at` 弱化 | `risk/manager.py` | 靠 symbol 粗去重兜底 |
| R2-P2-17 | POST_MARKET 无缓存清理 | `pipeline.py` | 设计 §3 |
| R2-P2-18 | BASE_WINDOW SMA20 限价未实现 | `trend_follow.py` | 与 ACTIVE 同逻辑 |
| R2-P2-19 | TF 退出数据不足时静默持有 | `trend_follow.py:142` | 无 live 价且 bar\<55 不触发止损 |
| R2-P2-20 | `earnings_calendar` 字段从未写入 | `state.py` | 闲置 |
| R2-P2-21 | drain_queue ED 建仓可能漏记 stats | `pipeline.py` | 主路径有 record_entry，drain 需核对 |
| R2-P2-22 | gate 后 pending_queue 非即时 persist | `state.py` / pipeline | 崩溃窗口丢排队 |

---

## 五、已确认对齐良好的部分（本轮复验）

- 趋势筛选三条件 + RS≥80 + composite 评分（`filters.py`，单测充分）
- SMA / ATR / RVOL 计算正确（`indicators.py`）
- 四阶段管线骨架 + ACTIVE 2min / BASE 5min
- BASE_WINDOW `allow_ed=False`
- R2/R5/R6/R8 核心阈值逻辑
- R7 连胜 2 笔迟滞恢复
- 买入限价 3 次重试 + 0.2% 滑点 + `no_retry_today`
- LLM 仅财报判断 + 超时 NEUTRAL + 多 provider fallback
- `prev_close` 盘中取 `iloc[-2]`
- `connect_with_retry` 指数退避已接入
- `_get_live_prices` 的 `cancelMktData`（VIX 除外）

---

## 六、优先修复清单

### 立即（P0）

1. ~~**修复幽灵平仓**：`_process_exits` 改为 `if not ok: continue`~~ ✅ **已修复（2026-07-11）**
2. **财报日历**：缓存历史财报日，支持 T+0/T+1/T+2；或换数据源
3. **ED 时间窗**：实现 `entry_window` 门控，或改设计文档接受简化
4. **Paper R2**：paper 模式强制风险净值 = `fallback_equity` / cap

> 附：同批新增**持仓接管**功能——启动/盘前把账户里系统未管理的常规持仓
> 接管为 `strategy="ADOPTED"`（当前价 -7% 止损，用 TF 技术退出规则管理），
> 排除名单 ETF 不接管。见 `pipeline._adopt_untracked_positions` 与
> `config: risk.adopt_untracked_positions`。

### 本周（P1）

5. `_build_ed_snapshots` 传入真实 `earnings_date`
6. `submit_exit` 返回成交价；结算用成交价
7. 平仓超时：撤单 + 持仓校准后再重试
8. R4：`vix_halved` 仅在减半成交后置位
9. `sync_positions` / `/flatten` / `/close` 复用 `_settle_closed`
10. TF 入场改用 `live_prices`（或 revalidate 刷新 `last_price`）
11. `_rescan` 同步刷新 `earnings_today`
12. 持久化 `earnings_today` + `pre_market_done_date`（至少）
13. `sma50_slope_days` 接入 `compute_all_indicators`

### 迭代（P2）

14. VIX `cancelMktData`；清理死参数；缺口状态机；LLM 预跑/准确率闭环；watchlist 回迁等

---

## 七、测试覆盖缺口

第一轮称约 156 passed。本轮环境未跑通 pytest 收集，但确认**仍缺**以下回归：

| 场景 | 对应缺陷 |
|------|---------|
| dry-run / 断连退出不改本地持仓 | R2-P0-1 |
| Paper R2 熔断基数 = fallback_equity | R2-P0-4 |
| 财报 T+0/T+1/T+2 窗口识别 | R2-P0-2 |
| ED 10:00–11:00 时间窗 enforcement | R2-P0-3 |
| `_build_ed_snapshots` 真实 earnings_date | R2-P1-1 |
| 平仓 PnL 用成交价 | R2-P1-2 |
| R4 减半失败不置位 vix_halved | R2-P1-4 |
| `/flatten` 触发 streak 结算 | R2-P1-6 |
| TF 用 live 价入场 | R2-P1-7 |
| `prev_close` iloc[-2] pipeline 级单测 | 已修无测 |

当前「单元测试全绿」**不能**覆盖上述集成缺陷。

---

## 八、与第一轮文档的关系

| 文档 | 角色 |
|------|------|
| `docs/2026-07-11-ibkr2-review-cursor.md` | 第一轮发现 + 开发方修复回应（历史记录保留） |
| **本文** `docs/2026-07-11-ibkr2-review-round2.md` | 修复后复核 + 新发现 + 第九节回填（历史） |
| `docs/2026-07-11-ibkr2-review-round3.md` | Round2 修复后第三轮复核；**当前问题清单以 round3 为准** |

> 更新（2026-07-11 晚）：第三轮审查已完成，见 `docs/2026-07-11-ibkr2-review-round3.md`。本文第九节回填仍作历史记录；新缺陷与优先清单以 round3 为准。

---

## 九、修复回填（2026-07-11，分 6 批 + 账户隔离）

全部 34 项已处理，另修复一个新发现的 P0（账户隔离）。测试 136 → **237 passed**。

### P0
| 编号 | 状态 | 说明 |
|------|------|------|
| R2-P0-1 幽灵平仓 | ✅ 已修 | `_process_exits` 改 `if not ok: continue`（批1前置） |
| R2-P0-2 财报日历 | ✅ 已修 | `get_earnings_calendar` 用 `get_earnings_dates()` 取最近已过财报日，支持 T+0/1/2（批2） |
| R2-P0-3 ED 时间窗 | ✅ 已修 | `evaluate` 增 entry_window 门控（批3） |
| R2-P0-4 Paper R2 基数 | ✅ 已修 | paper 自动关 use_ibkr_equity，风控用 fallback_equity（批4） |
| **新 P0 账户隔离** | ✅ 已修 | paper 会话不再平 live 遗留仓：Position.account + submit_exit 守卫 + 启动丢弃外账户仓 |

### P1
| 编号 | 状态 |
|------|------|
| P1-1 真实 earnings_date 注入 | ✅ 已修（批2） |
| P1-2 成交价结算 | ✅ 已修（批1，submit_exit 返回成交价） |
| P1-3 平仓超时撤单 | ✅ 已修（批1，超时 cancelOrder） |
| P1-4 vix_halved 成交后置位 | ✅ 已修（批1） |
| P1-5 sync 删仓结算 | ✅ 已修（批1，_sync_and_settle） |
| P1-6 /flatten /close 结算 | ✅ 已修（批1，settle_cb） |
| P1-7 TF 实时价入场 | ✅ 已修（批6） |
| P1-8 _rescan 刷新 earnings | ✅ 已修（批5） |
| P1-9 缺口验证 | ✅ 已修（批3，时间窗+当前价判断） |
| P1-10 状态持久化扩展 | ✅ 已修（批5） |
| P1-11 sma50_slope_days 接入 | ✅ 已修（批6） |
| P1-12 paper use_ibkr_equity 联动 | ✅ 已修（批4） |

### P2
| 编号 | 状态 | 备注 |
|------|------|------|
| P2-1 VIX cancelMktData | ✅ 已修（批5） | |
| P2-2 BASE 30min 重扫 | ✅ 已修（批5） | |
| P2-3 reconnect_interval_sec | ✅ 已用 | CLOSED 阶段循环间隔 |
| P2-4 position_pct 预算 | ✅ 已修（批4） | R1 按 TF80/ED20 分配资金上限 |
| P2-5 cache_daily 死参数 | ✅ 已删（批4） | |
| P2-6 LLM_MODEL 接线 | ✅ 已修（批4） | env 覆盖 llm.model |
| P2-7 LLM provider 记录 | ✅ 已修（批6） | 返回实际使用 provider |
| P2-8 headline/summary | ✅ 已修（批3） | 填充跳空摘要（无新闻源，尽力而为） |
| P2-9 盘前 LLM 预跑 | ⏸️ 有意接受 | 优化项非正确性；LLM 仍在入场时调用。成本高收益低，暂不做 |
| P2-10 accuracy 闭环 | ✅ 已修（批6） | provider 样本≥10且准确率<50% 降级 NEUTRAL |
| P2-11 突破首日例外 | ✅ 已修（批6） | 条件A 不移观察列表 |
| P2-12 watchlist 回迁 | ✅ 已修（批6） | 涨幅回落回迁候选池 |
| P2-13 死叉用下穿事件 | ✅ 已修（批6） | |
| P2-14 yfinance auto_adjust | ✅ 已修（批3，改 False） | |
| P2-15 财报日期类型 | ✅ 已修（批2，_to_date 兼容） | |
| P2-16 R3 去重 | ✅ 已修（批6，按 symbol） | |
| P2-17 POST_MARKET 缓存清理 | ⏸️ 有意接受 | SQLite 缓存按日期天然覆盖，无堆积问题；无需额外清理 |
| P2-18 BASE SMA20 限价 | ⏸️ 有意接受 | 当前 BASE 用市价入场；SMA20 限价挂单收益有限、实现复杂，暂不做 |
| P2-19 数据不足仍止损 | ✅ 已修（批6） | |
| P2-20 earnings_calendar 写入 | ✅ 已修（批2） | |
| P2-21 drain_queue ED 记 stats | ✅ 已修（批1，_open_position 统一） | |
| P2-22 pending_queue 即时 persist | ✅ 已修（批5） | |

**结论**：34 项中 31 项已修复，3 项（P2-9 盘前 LLM 预跑、P2-17 POST_MARKET 清理、P2-18 BASE SMA20 限价）经评估为低收益/高成本或本就无需，标记「有意接受」暂不实现。

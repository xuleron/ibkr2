# ibkr2 第四轮验证报告（Round3 修复复核）

> 审查日期：2026-07-11（晚间，Claude 回填后）  
> 对照：`docs/2026-07-11-ibkr2-review-round3.md` 第九节回填  
> 提交：`4739f7d` … `e633f39`（相对 `86ae0cd`）  
> 方法：逐条对照源码行号；不信任回填文字；跑全量/关键回归测  
> 测试证据：`python3 -m pytest tests/ -q` → **258 passed**（exit 0）

---

## 总体结论

Round3 回填的 **4 个 P0 + 7 个关键 P1 大体属实**；P0-2/3/4 与关键 P1 到位且有对应单测。

但 **R3-P0-1 仍是半吊子**：

1. 已实现盈亏路径可在 paper 触发 R2（属实）  
2. **`day_realized_pnl` 未持久化** → 同日崩溃重启后熔断依据归零，且 `gate()` 成功路径会把已持久化的 `risk_halted` 清回 `False`  
3. 仅计已实现、不计浮亏（相对原建议的盯市/NetLiq，属有意收窄，需知情）

**一句话**：主路径 / ED 价源 / 手动平仓 / 账户隔离可上 paper 冒烟；**不要把「当日回撤→R2 熔断」当成已闭环验证**，先补 `day_realized_pnl` 持久化（或熔断后同日保持 `risk_halted`）。

---

## 一、逐条核验（对照回填）

### P0

| 编号 | 回填声称 | 本轮判定 | 证据 |
|------|---------|---------|------|
| R3-P0-1 Paper R2 | 已实现盈亏相对净值熔断 | ⚠️ **半吊子** | `_daily_loss_halt` 用 `-day_realized_pnl/base`（`manager.py:200-214`）；结算累加（`pipeline.py:610`）；跨日清零（`pipeline.py:226`）；单测 `test_risk_manager.py:81-110`。**缺口**：`save_positions`/`load_positions` **未写入** `day_realized_pnl`（`state.py:85-101`）；`gate` 通过时强制 `risk_halted=False`（`manager.py:174`）→ 同日重启可解开熔断 |
| R3-P0-2 ED 价源 | `_bar_is_today` + 盘中刷新 | ✅ **属实** | `pipeline.py:767-804`；`_refresh_active_bars` 在 ACTIVE/BASE（`401-432`）；单测三分支 `test_pipeline_logic.py:183-221` |
| R3-P0-3 双结算 | `settled` + `persist_cb` | ✅ **属实** | `pipeline.py:605-608`；`commands.py:110-135`；`main.py` 注入 `persist_cb`；`test_settlement.py:84-92` |
| R3-P0-4 账户时序 | 独立 connect+drop；空 account 拒平 | ✅ **属实** | `pipeline.py:175-178,249-271`；`executor.py:128-133`；`test_account_isolation.py` |

### 关键 P1

| 编号 | 判定 | 证据 |
|------|------|------|
| R3-P1-1 revalidate 昨收 | ✅ | `pipeline.py:760-764` |
| R3-P1-2 盘中刷新日线 | ✅ | 同 P0-2 |
| R3-P1-3 T+0/T+1 | ✅ | `calendar.py:175-197`；`test_earnings_calendar.py:64+` |
| R3-P1-4 reference 交易日 | ✅ | `_prev_trading_days`（`calendar.py:200-213`） |
| R3-P1-8 财报失败日志 | ✅ | 失败计数 + 汇总日志 |
| R3-P1-9 accuracy 排除 NEUTRAL | ✅ | `event_driven.py:121-141`；门控样本过滤对齐（`243-246`）；`test_event_driven_llm.py:227-237` |
| R3-P1-10 启动先连再隔离 | ✅ | 同 P0-4 |

延期项（P1-5/6/7、P2）与文档一致，未声称已修。

---

## 二、本轮新发现 / 残留

### R4-P1-1. `day_realized_pnl` 不持久化 → 同日重启 R2 失效（P0-1 残留）

**位置**：`src/runtime/state.py:82-117`；`src/risk/manager.py:97-100,174`

**现象**：熔断后 `risk_halted=True` 会落盘，但 `day_realized_pnl` 不会。重启后已实现=0 → `_daily_loss_halt` 为 False → `gate` 走通并执行 `state.risk_halted = False`。

**影响**：paper 验证「亏够熔断」若中途重启，会得到假阴性；实盘同日崩溃也会重新开仓。

**修复建议**（二选一或同时）：

1. `save`/`load` 写入 `day_realized_pnl`  
2. 同日若加载时 `risk_halted` 已为真，则保持熔断直至跨日（`gate` 开头尊重持久化标记，勿无空已实现盈亏清掉）

---

### R4-P1-2. R2 只认已实现、不认浮亏（有意收窄，需知情）

**位置**：`manager.py:200-214`

持仓大浮亏但不平仓时 R2 不触发。相对 Round3 原建议（盯市或 NetLiq）偏窄。可接受为简化，但文档第九节「阻塞项全部清除」对 R2 **表述偏乐观**。

---

### R4-P2-1. PARTIAL 减仓不计入 `day_realized_pnl`

**位置**：`pipeline.py:583-587` vs `600-610`

部分止盈/减仓只改股数，不累计已实现 → 多次减仓亏损可能达不到熔断阈值。边界项。

---

### R4-P2-2. 无今日 bar 时用 live≈今开

依赖 `_refresh_active_bars`；刷新失败时跳空用现价近似开盘价，可能失真。属兜底局限，非回归。

---

## 三、回填表述修正建议

| Round3 §九 原表述 | 应改为 |
|-------------------|--------|
| 「4 个 P0 … 全部清除」 | P0-2/3/4 清除；**P0-1 主路径修好，崩溃持久化未闭环** |
| 「验证 R2 熔断 … ✅ 已修」 | ⚠️ 仅验证「已实现亏损累计」；补持久化后再宣称闭环 |
| 「测试 250 → 245」 | 本轮实测 **258 passed**（数字以 pytest 为准） |

---

## 四、优先后续

1. **立即**：持久化 `day_realized_pnl`，或同日保持已持久化的 `risk_halted`（R4-P1-1）  
2. **知情接受或补强**：浮亏是否进 R2（R4-P1-2）  
3. **迭代**：PARTIAL 计入已实现；flatten `persist_cb` 调用断言单测  

---

## 五、上 paper 建议（复核后）

| 场景 | 建议 |
|------|------|
| 连单 / 筛选 / 退出 / ED 价源冒烟 | ✅ 可上 |
| Telegram 手动平仓、账户隔离 | ✅ 可上 |
| 验证「当日亏损→R2」 | ⚠️ 已实现路径 + 持久化已补（f9d0dd2）；**同日粘滞见 round5 R5-P1-1** |
| 多账户同 Gateway 撤单 | ⏸️ 仍延期（R3-P1-7） |

---

## 六、与前几轮文档关系

| 文档 | 角色 |
|------|------|
| round1 / round2 | 历史 |
| round3 | 问题发现 + Claude 回填（历史；回填需以本文校正） |
| **本文** `docs/2026-07-11-ibkr2-review-round4.md` | Round3 修复独立验证（历史） |
| `docs/2026-07-11-ibkr2-review-round5.md` | f9d0dd2 复核 + 残留；**当前问题清单以 round5 为准** |

> 更新：`f9d0dd2` 已补 `day_realized_pnl` 持久化（R4-P1-1 主路径 ✅）；同日解熔断等问题见 round5。

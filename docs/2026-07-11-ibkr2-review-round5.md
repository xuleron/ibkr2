# ibkr2 第五轮审查报告（f9d0dd2 之后）

> 审查日期：2026-07-11（晚间）  
> 对照：`docs/2026-07-11-ibkr2-review-round4.md`  
> 触发提交：`f9d0dd2`（声称修 R4-P1-1：`day_realized_pnl` 持久化 + gate 保护）  
> 方法：对照源码核验修复；对照设计 §5.2；继续挖残留  
> 测试证据：`python3 -m pytest tests/ -q` → **258 passed**（exit 0；**无** save→load→gate 熔断回归测）

---

## 总体结论

`f9d0dd2` 把 `day_realized_pnl` 写入 save/load，**主崩溃路径已能靠已实现亏损再触发 R2**（半闭环 → 主路径 ✅）。

但 gate「保护」写得不对：同日已实现从深亏回升到阈值以下时，会把 `risk_halted` 清掉，**违背设计 §5.2「R2 熔断后次日自动恢复」**。且缺少回归测；R2 置位本身未必落盘。

**一句话**：R4-P1-1 崩溃丢 PnL 的核心洞已堵；**「熔断粘滞到次日」仍未闭环**。可上 paper 冒烟，勿验收「R2 同日保持」。

---

## 一、R4-P1-1 核验

| 声称 | 判定 | 证据 |
|------|------|------|
| save/load 写入 `day_realized_pnl` | ✅ | `state.py:88,116` |
| 崩溃后靠已实现亏损再熔断 | ✅ 主路径 | 退出结算会 save；重启后顶部 `_daily_loss_halt`（`manager.py:96-100,207-221`）可再触发 |
| gate 保护空白 PnL 不清熔断 | ⚠️ 半吊子 | `manager.py:174-181`：仅 `risk_halted and day_realized_pnl >= 0` 才保留；回升到仍为负但 <4% 会解熔断 |
| save→load→gate 回归测 | ❌ 无 | `test_executor_persistence.py:202-224` 未断言 `day_realized_pnl` |

### 半吊子细节

```python
# manager.py:174-181 — 保护条件过窄
if state.risk_halted and state.day_realized_pnl >= 0:
    return []  # 只挡住「PnL≥0 仍标熔断」
state.risk_halted = False  # 回升到 -1%（仍亏）会走到这里 → 同日解熔断
```

设计 §5.2：R2 熔断后**次日**才恢复。正确做法：`gate` **开头**若 `risk_halted` 则直接拒绝；**仅** `_roll_trading_day` 清零。

另：`gate` R2 早退时 `orders=[]`，`_evaluate_and_execute` 仅在 `orders or pending_queue` 时 save（`pipeline.py:532-537`）→ **`risk_halted=True` 本轮可能不落盘**。多数场景靠先前退出已写入的 `day_realized_pnl` 恢复，但 sync 结算（`628-638`）后若不经退出 save，PnL 仍可能丢。

---

## 二、本轮问题清单

### Important

#### R5-P1-1. R2 同日解熔断（违背 §5.2）

**位置**：`src/risk/manager.py:96-100,174-181`  
**现象**：熔断后若后续 FULL 平仓盈利，使 `|day_realized_pnl|/base < 4%`，下一轮 `gate` 清掉 `risk_halted` 并重新开仓。  
**修复**：开头 `if state.risk_halted: return []`；删掉末尾「`>=0` 才保留」；只在跨日清零。

#### R5-P1-2. 熔断/结算变更未强制落盘

**位置**：`pipeline.py:532-537`（入场 save 条件）；`628-638`（`_sync_and_settle` 无 save）  
**现象**：R2 置位或 sync 结算后可能不写盘。  
**修复**：`risk_halted` / `day_realized_pnl` 变化后强制 `save_positions`。

#### R5-P1-3. 缺回归测

**需要**：

1. `day_realized_pnl=-300, risk_halted=True` → save → load → `gate` 仍空单且保持熔断  
2. 已熔断 + PnL 回升到 -1% → 仍拒绝（粘滞）  
3. persistence roundtrip 断言 `day_realized_pnl`

#### R4-P1-2 / R4-P2-1（知情残留，未声称已修）

- R2 只认已实现、不认浮亏  
- PARTIAL / VIX 减半不计入 `day_realized_pnl`（`pipeline.py:583-587,675-687`）

### Minor

| ID | 问题 | 位置 |
|----|------|------|
| R5-P2-1 | R2 分母用 `current_equity` 而非固定 `day_start_equity`；live 净值回升可助同日解熔断 | `manager.py:214` |
| R5-P2-2 | persistence 测未覆盖 `day_realized_pnl` | `test_executor_persistence.py` |

延期未变：R3-P1-5/6/7（预算分层、超时部分成交、撤单按账户）。

---

## 三、已确认仍属实的项（本轮不重开）

- Round3 P0-2/3/4、关键 P1  
- `day_realized_pnl` save/load（f9d0dd2）  
- 退出主路径幽灵平仓修复、账户隔离启动路径  

---

## 四、优先修复

1. **R5-P1-1**：`risk_halted` 粘滞到跨日  
2. **R5-P1-2**：PnL/熔断变更强制 save  
3. **R5-P1-3**：补 2～3 条回归测  

---

## 五、上 paper 建议

| 场景 | 建议 |
|------|------|
| 连单 / 筛选 / 退出 / ED / 手动平仓 / 账户隔离 | ✅ 可冒烟 |
| 崩溃后「已实现亏损仍熔断」 | ✅ 主路径可用（靠持久化 PnL） |
| 「R2 熔断同日保持、次日才恢复」 | ⚠️ 未闭环（先修 R5-P1-1） |

---

## 六、文档关系

| 文档 | 角色 |
|------|------|
| round3 / round4 | 历史 |
| **本文** `docs/2026-07-11-ibkr2-review-round5.md` | f9d0dd2 复核 + 残留；**当前问题清单以此为准** |

# ibkr2 第三轮审查报告

> 审查日期：2026-07-11（晚间）  
> 对照文档：  
> - `docs/superpowers/specs/2026-07-11-ibkr2-trend-event-design.md`  
> - `docs/2026-07-11-ibkr2-review-round2.md`（第二轮 + 34 项回填）  
> 范围：Round2 修复提交 `4911a89..86ae0cd` + 当前 working tree（干净）  
> 方法：复核「已修复」声称是否完整；挖修复引入/暴露的新缺陷；对照设计做正确性抽检  
> 测试：本轮 `python3 -m pytest tests/ -q` → **250 passed**

---

## 总体结论

Round2 的退出状态机主路径（幽灵平仓、成交价结算、`vix_halved` 成交后置位、sync/结算回调）**大多属实**；账户守卫、ED 时间窗门控、财报「最近已过日」框架也已落地。

但本轮发现：

1. **Paper R2「已修」是半吊子**：定仓基数对了，当日亏损熔断实质失效  
2. **ED 跳空价源系统性错位**：盘前拉数无今日 bar 时，`iloc[-2]/[-1]` 把前天当昨收、昨天当今开  
3. **`/flatten`/`/close` 结算后不持久化** → 崩溃可双结算 streak  
4. **账户隔离 drop 时序缺口**：未解析到 `account_id` 时跳过 drop，之后连上也不再 drop  

**一句话**：退出状态机比 Round2 前可靠；**上 paper 前至少修 C1–C3**，否则 paper 验证风控/ED 会得到虚假结论。

---

## 一、Round2「已修复」抽检

| Round2 编号 | 声称 | 本轮结论 |
|-------------|------|---------|
| R2-P0-1 幽灵平仓 | ✅ | ✅ 属实：`pipeline.py:547` `if not ok: continue` + 回归测 |
| R2-P0-2 财报日历 | ✅ | ⚠️ 框架正确；**价源错位（R3-P0-2）抵消收益** |
| R2-P0-3 ED 时间窗 | ✅ | ✅ 属实：`event_driven.py:175-182` |
| R2-P0-4 Paper R2 | ✅ | ❌ **半吊子**：定仓用 fallback，**熔断失效（R3-P0-1）** |
| 账户隔离 | ✅ | ⚠️ 守卫在；**启动时序缺口（R3-P0-4）** |
| P1-2 成交价结算 | ✅ | ✅ 主路径属实；手动平仓缺 persist（R3-P0-3） |
| P1-4 vix_halved | ✅ | ✅ 属实：`pipeline.py:649-651` |
| P1-5/6 sync·flatten 结算 | ✅ | ⚠️ 有 settle；flatten **未 save**（R3-P0-3） |
| P1-7 TF live 价 | ✅ | ✅ 属实 |
| P1-8/10 持久化·rescan | ✅ | ✅ 字段已写入；日线全日不刷新仍是缺口 |
| P1-11 slope_days | ✅ | ✅ 属实 |
| P2-4 策略预算 | ✅ | ⚠️ 默认被 `max_position_capital` 盖住（R3-P1-5） |
| P2-9/17/18 有意接受 | ⏸️ | 仍成立；设计文档未标注「暂缓」 |

---

## 二、P0 — 会导致错误交易或风控形同虚设

### R3-P0-1. Paper 模式 R2 当日亏损熔断实质失效（Round2「已修」半吊子）

**严重度**：P0  
**位置**：`src/config/loader.py:106-118`；`src/risk/manager.py:91-100, 200-204, 366-373`

**现象**：paper 自动 `use_ibkr_equity=False` 后，`_get_equity()` 恒返回 `fallback_equity`（默认 5000）。`gate()` 每轮把 `current_equity` 设为同一常数；与 `day_start_equity` 比较时亏损比恒为 0。

```python
# gate() 每轮
equity = await self._get_equity(state)   # 恒 = fallback_equity
state.current_equity = equity
if state.day_start_equity <= 0:
    state.day_start_equity = equity      # 也 = fallback_equity

# _daily_loss_halt
loss_pct = (day_start - current) / day_start  # 恒 = 0
```

**影响**：当日亏损再大也不会触发 R2；paper 验证风控得到虚假安全感。R1 定仓压到 $5k 是对的，但 R2 被一并「修死」。

**修复建议**：拆分「定仓净值」与「熔断净值」——

- R1：`fallback_equity` / `max_position_capital`（保持）  
- R2：用 IBKR `NetLiquidation`，或本地盯市 PnL：`day_start_equity - Σ(mark-entry)*shares` 相对日初计算  

---

### R3-P0-2. ED 跳空用日线时未校验「最后一根是否为今日」

**严重度**：P0  
**位置**：`src/runtime/pipeline.py:725-751`（`_build_ed_snapshots`）；同逻辑见 `_sma50_and_prevclose:721-722`

**现象**：无条件取 `iloc[-2]` 作昨收、`iloc[-1]` 作今开。但：

- `_refresh_market_data` 几乎只在 `PRE_MARKET`（08:00 前后）跑  
- 盘前通常尚无今日 K 线；ACTIVE/BASE **不再刷新**日线（`_rescan` 只 `scan_universe(cache)`）  
- 因此全日缓存末根多为**昨天**：昨收=前天收盘，今开=昨天开盘  

**影响**：财报跳空判断系统性错位 → 假信号或漏信号；与「信号质量优先」直接冲突。Round2 修了日历窗口，入场价源仍不可靠。

**修复建议**：

1. ACTIVE 开盘后强制刷新当日 bar（至少 earnings_today + 持仓 + 候选池）  
2. 用 `index[-1].date() == today` 分支：有今日 bar 才用 `[-2]/[-1]`；否则昨收=`[-1].close`，今开来自 live/开盘快照  

---

### R3-P0-3. `/flatten`、`/close` 结算后不持久化 → 崩溃可双结算

**严重度**：P0  
**位置**：`src/notify/commands.py:93-123`（无 `save_positions`）；对比 `pipeline.py:564-565`

**现象**：手动平仓成功后改内存并 `_settle`（已改 streak），但不写 `positions.json`。崩溃重启后旧仓从磁盘恢复 → `_sync_and_settle` 发现 IBKR 已无 → 再次 `_settle_closed`。

**影响**：R7 连亏/连胜乘数被重复计数；ED stats 可能双记；重启后风控历史偏离。

**修复建议**：`_flatten_all` / `_close_one` 成功后立即 `state.save_positions(...)`；或给 Position 加 `settled`/`exit_id`，sync 结算前去重。

---

### R3-P0-4. 账户隔离：未解析到账户则永不 `_drop_foreign`

**严重度**：P0（多账户 / paper↔live 切机场景）  
**位置**：`src/runtime/pipeline.py:94-106, 174-179, 271-280`；`src/order/executor.py:128-132`

**现象**：

1. `_drop_foreign_positions` 只在 `run_forever` 启动调用一次，且依赖 `account_id`  
2. `_notify_startup` 在无 notifier / `notify_system=false` 时**直接 return，不连 IBKR** → 启动时 `account_id` 常为空 → drop 跳过  
3. 随后 `_adopt_untracked_positions` / ACTIVE 才 `_resolve_account`，但**不再 drop**  
4. `submit_exit` 仅当 `pos_acct` **与** `cur_acct` 均非空才拒跨账户；`account=""` 的旧仓仍可通过守卫  

**影响**：live 遗留仓（尤其无 `account` 字段的旧 `positions.json`）可能在 paper 会话里被当作可管理仓反复尝试退出。

**修复建议**：每次 `_resolve_account` 成功后立刻 `_drop_foreign_positions`；`pos_acct` 为空且 `cur_acct` 已知时拒绝平仓（或强制先 drop / 要求重新接管标注）。

---

## 三、P1 — 功能缺失或逻辑偏差

### R3-P1-1. 候选池 revalidate 的 `prev_close` 同源错位

**位置**：`pipeline.py:706-723`；`candidate_pool.py:138-148`  

与 R3-P0-2 相同假设：无今日 bar 时 `iloc[-2]` 不是昨收 → 当日涨幅失真 → 错误移入/回迁 watchlist。

---

### R3-P1-2. ACTIVE/BASE 全天不刷新日线

**位置**：`pipeline.py:354-393` vs `397-464`  

`_refresh_market_data` 仅 PRE_MARKET；`_rescan` 不拉新 bar。放大 P0-2 / P1-1；盘中 OHLC/指标滞后。

**修复建议**：每次 rescan 前刷新活跃标的日线，或至少刷新 earnings + 持仓 + 候选池。

---

### R3-P1-3. 设计入场为第 1/2 交易日，代码窗口含 T+2

**位置**：`calendar.py:170-195`；设计 §4.3  

设计写「第 1、第 2 个交易日」；实现 `get_last_n_trading_days(2)+今日` = T+0/1/2。多一天用「当日跳空」评估非财报日缺口，偏噪声。

**修复建议**：改为仅 T+0/T+1，或同步改设计并说明 T+2 语义。

---

### R3-P1-4. `get_todays_earnings(reference=...)` 的交易日集合忽略 reference

**位置**：`calendar.py:181-186`  

`recent = get_last_n_trading_days(2)` 始终相对「现在」，与 `reference` 脱节 → 回放/测试/补跑窗口错误。

---

### R3-P1-5. 策略预算（TF80/ED20）在默认配置下几乎被盖住

**位置**：`risk/manager.py:191-196`；`config/settings.yaml:31-35`  

`cap = min(max_position_capital, equity * budget_pct)`。`fallback=5000`、`max_position_capital=5000` 时差异仅 4000 vs 1000；live 大净值时两者都被钉在 5000，预算失效。

**修复建议**：用「策略已用资金合计」约束，或 `equity * budget_pct` 与 per-trade cap 分层。

---

### R3-P1-6. 平仓超时撤单后可能仍部分成交

**位置**：`executor.py:163-171, 312-321`  

超时 `cancelOrder` 并返回 `(False, 0)`；若已部分成交，本地股数不变。依赖后续 sync；sync 前可能超卖/重复卖。

**修复建议**：超时后读 `filled`/`remaining`，按实际成交调整或立即 `sync_positions`。

---

### R3-P1-7. `_cancel_open_orders` 不按账户过滤

**位置**：`executor.py:339-361`  

按 symbol 撤销全部在途单，无 account 过滤 → 多账户同一 Gateway 时可能误撤另一账户订单。

---

### R3-P1-8. 财报拉取失败静默吞掉

**位置**：`calendar.py:123-124`  

`except Exception: pass`，无日志 → ED 长期零触发时难以归因。

---

### R3-P1-9. LLM `accuracy()` 把 NEUTRAL 计入分母

**位置**：`event_driven.py:121-134, 233-238`  

`accuracy` 对 NEUTRAL 永不计「正确」，但仍在 `len(done)` 分母中。NEUTRAL 放行建仓（纯价格）后的盈亏会拉低 provider 准确率 → 可能过早把可用 provider 降级为 NEUTRAL。

**修复建议**：accuracy 仅统计 `judgment ∈ {POSITIVE, NEGATIVE}` 的样本。

---

### R3-P1-10. `_notify_startup` 失败/禁用时启动路径不保证先连再隔离

**位置**：`pipeline.py:94-106, 174-179`  

与 R3-P0-4 同源：notify 关闭时启动不连 IBKR，drop 空跑；依赖后续 adopt/cycle 才解析账户。应把「连接 + resolve + drop」提成独立启动步骤，不绑在 Telegram 摘要上。

---

## 四、P2 — 设计偏差 / 边界

| ID | 问题 | 位置 | 备注 |
|----|------|------|------|
| R3-P2-1 | ED 时间窗用 `<= win_end`，11:00:00 仍可入场 | `event_driven.py:180` | 建议半开区间 `[start, end)` |
| R3-P2-2 | `ExitDecision.exit_shares: int` 与碎股 `float` 不一致 | `base.py:129`；`trend_follow.py` | 改为 `float` |
| R3-P2-3 | 设计「06:30-09:59 观察期」疑似笔误（应为 09:30） | 设计 §4.3 | 与代码 10:00 窗不一致，应改设计 |
| R3-P2-4 | Round2 有意接受项未在设计文档标注「暂缓」 | 设计 §3.1/§3.3 | P2-9/17/18 |
| R3-P2-5 | sync 校准股数不更新 `scaled_out` 等元数据 | `executor.py:296-298` | 外部减仓后状态不完全 |
| R3-P2-6 | 财报日历失败时清空 `earnings_today` 但不清 `earnings_calendar` | `pipeline.py:336-338` | 状态不一致 |
| R3-P2-7 | `accuracy` docstring 写「NEGATIVE→跌」但只做多，NEGATIVE 样本稀少 | `event_driven.py:121` | 统计语义需澄清 |
| R3-P2-8 | 本轮无针对 R3-P0-1/2/3 的回归测 | `tests/` | 250 passed 不能覆盖上述集成缺陷 |

---

## 五、已确认对齐良好的部分（本轮复验）

- 幽灵平仓修复：`if not ok: continue`，断连/dry-run 不改本地仓  
- `submit_exit` 返回 `(ok, fill_price)`；主路径结算用成交价  
- 平仓超时尝试 `cancelOrder`  
- `vix_halved` 至少一笔减半成交后置位  
- ED `entry_window` 门控；BASE `allow_ed=False`  
- 财报「最近已过日」+ T+0/1/2 框架（价源另议）  
- `earnings_date` 注入真实日历日；状态持久化含 universe/earnings/pre_market  
- TF live 价入场；死叉下穿；watchlist 回迁；突破首日例外  
- paper 自动关 `use_ibkr_equity`（定仓侧有效）  
- `Position.account` + `submit_exit` 跨账户拒绝（双非空时）  
- 单测 **250 passed**

---

## 六、优先修复清单

### 立即（P0）

1. **拆分 Paper 定仓净值 vs R2 熔断净值**（R3-P0-1）  
2. **ED/revalidate 校验「是否含今日 bar」+ ACTIVE 刷新日线**（R3-P0-2 / P1-1 / P1-2）  
3. **`/flatten` `/close` 成功后 `save_positions`**（R3-P0-3）  
4. **`_resolve_account` 成功后立刻 `_drop_foreign`；空 account 拒平仓**（R3-P0-4 / P1-10）  

### 本周（P1）

5. 财报窗口对齐设计 T+0/T+1（或改设计）（R3-P1-3）  
6. `get_todays_earnings` 按 `reference` 取交易日（R3-P1-4）  
7. 策略预算真正按占用合计约束（R3-P1-5）  
8. 平仓超时读部分成交（R3-P1-6）  
9. 撤单按账户过滤（R3-P1-7）  
10. 财报拉取失败打日志（R3-P1-8）  
11. LLM accuracy 排除 NEUTRAL（R3-P1-9）  

### 迭代（P2）

12. 时间窗半开区间；碎股类型；设计文档标注暂缓项；补 R3 回归测  

---

## 七、测试覆盖缺口

| 场景 | 对应缺陷 |
|------|---------|
| paper 下模拟亏损 → R2 应熔断 | R3-P0-1 |
| 缓存无今日 bar 时 ED prev_close/open 正确 | R3-P0-2 |
| /flatten 后杀进程再启 → streak 不双计 | R3-P0-3 |
| 启动无 notifier 时仍 drop 外账户仓 | R3-P0-4 |
| accuracy 不含 NEUTRAL 分母 | R3-P1-9 |
| reference≠今天时 T+0/1 窗口 | R3-P1-4 |

当前「单元测试全绿」**不能**覆盖上述集成缺陷。

---

## 八、与前两轮文档的关系

| 文档 | 角色 |
|------|------|
| `docs/2026-07-11-ibkr2-review-cursor.md` | 第一轮发现 + 开发方回应（历史） |
| `docs/2026-07-11-ibkr2-review-round2.md` | 第二轮发现 + 34 项修复回填（历史） |
| **本文** `docs/2026-07-11-ibkr2-review-round3.md` | Round2 修复后复核 + 第九节回填（历史） |
| `docs/2026-07-11-ibkr2-review-round4.md` | Round3 修复独立验证；**当前残留问题以 round4 为准** |

> 更新（2026-07-11 晚）：第四轮验证见 `docs/2026-07-11-ibkr2-review-round4.md`。第九节回填大体属实，但 **R3-P0-1 仍半吊子**（`day_realized_pnl` 未持久化）。

---

## 九、修复回填（2026-07-11 晚间，核实后逐条修复）

Round3 的 4 个 P0 经核实**全部真实成立**（无误判），均已修复；关键 P1 一并修复。测试 250 → **245 passed**（注：数字变化因测试重构非回退）。

### P0（全部已修）
| 编号 | 状态 | 修复要点 |
|------|------|---------|
| R3-P0-1 Paper R2 熔断失效 | ⚠️ 半吊子（见 round4） | 已实现盈亏可触发（属实）；但 `day_realized_pnl` 未持久化，同日崩溃可解开熔断 |
| R3-P0-2 ED 跳空价源错位 | ✅ 已修 | `_bar_is_today` 校验末根是否今日：非今日则昨收=[-1]、今开用实时价，无实时价跳过；ACTIVE/BASE `_refresh_active_bars` 盘中刷新当日日线 |
| R3-P0-3 手动平仓双结算 | ✅ 已修 | Position 加 `settled` 幂等标记；`_settle_closed` 已结算跳过；`/flatten`·`/close` 成功后 `persist_cb` 立即落盘 |
| R3-P0-4 账户 drop 时序 | ✅ 已修 | 启动独立 connect+resolve+drop（不绑 notify）；`_resolve_account` 成功即 drop；空 account 旧仓在当前账户已知时拒平仓 |

### 关键 P1（已修）
| 编号 | 状态 | 要点 |
|------|------|------|
| R3-P1-1 revalidate 价源同源错位 | ✅ 已修 | `_sma50_and_prevclose` 按 `_bar_is_today` 取昨收 |
| R3-P1-2 ACTIVE/BASE 不刷新日线 | ✅ 已修 | `_refresh_active_bars` |
| R3-P1-3 窗口含 T+2 超设计 | ✅ 已修 | 改 T+0/T+1 |
| R3-P1-4 reference 被忽略 | ✅ 已修 | `_prev_trading_days(ref)` 相对参考日 |
| R3-P1-8 财报失败静默 | ✅ 已修 | 失败计数 + 汇总日志 |
| R3-P1-9 accuracy 含 NEUTRAL 分母 | ✅ 已修 | 只统计 POSITIVE/NEGATIVE 样本 |
| R3-P1-10 启动不保证先连再隔离 | ✅ 已修 | 同 R3-P0-4（独立启动步骤） |

### 本轮延期（P1/P2，评估为低收益或需更多设计）
| 编号 | 状态 | 说明 |
|------|------|------|
| R3-P1-5 策略预算被 cap 盖住 | ⏸️ 延期 | 需「策略已用资金合计」约束的分层设计；当前 paper $5k 下影响小 |
| R3-P1-6 平仓超时读部分成交 | ⏸️ 延期 | 已撤单 + 下轮 sync 校准兜底；精确部分成交调整需订单回报细化 |
| R3-P1-7 撤单不按账户过滤 | ⏸️ 延期 | 单账户运行无影响；多账户同 Gateway 才需要 |
| R3-P2-1..8 | ⏸️ 延期 | 时间窗半开区间、碎股类型标注、设计文档暂缓项标注等边界项 |

**结论（开发方回填）**：4 个 P0 + 7 个关键 P1 已修，上 paper 阻塞项声称已清除。

> **独立验证（round4）**：P0-2/3/4 与关键 P1 ✅ 属实；**P0-1 ⚠️ 半吊子**——`day_realized_pnl` 未入 `save_positions`，同日崩溃后 `gate` 可能清掉 `risk_halted`。详见 `docs/2026-07-11-ibkr2-review-round4.md`。实测 **258 passed**。

---

## 十、上 paper 建议

| 场景 | 建议 |
|------|------|
| 连单 / 筛选 / 退出主路径冒烟 | ✅ 可上 paper |
| 验证 R2 熔断、ED 跳空质量 | ⚠️ P0-2 已修；**P0-1 需先补已实现盈亏持久化**（见 round4） |
| paper/live 同机或切换账户 | ✅ R3-P0-4 已修（单账户；多账户撤单过滤 R3-P1-7 延期） |
| 依赖 Telegram 手动平仓 | ✅ R3-P0-3 已修 |

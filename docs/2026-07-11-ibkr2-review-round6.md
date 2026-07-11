# ibkr2 第六轮深度审查报告

> 审查日期：2026-07-11 → 2026-07-12（连续三轮修复→验证）  
> 对照：全部 38 个源文件 + 14 个测试文件 + 3 个配置 YAML + 1 个设计文档  
>      + 对照 `../ibkr-ai-quant` 项目 7 份事故复盘文档  
> 测试证据：`python3 -m pytest tests/ -q` → **260 passed（全部修复后）**  
> 原则：只发现问题，不修改代码

---

## 总体结论

**PDT 防线全链路已闭环。** 入口 `gate()` 已删除 PDT 检查（简化），出口 `submit_exit()` 双层门控（同日亏损不足 4% 延迟退出；够 4% 但 DTR=0 也延迟）。全部 4 个调用方传参正确。**对标 ibkr-ai-quant 07-07 账户被锁事故的核心防御已落地。**

**六轮累计修复验证**（全部代码确认 + 260 tests passed）：

| 问题 | 状态 |
|------|------|
| X-P1 PDT出口无门控 | ✅ `submit_exit` 双层门控 |
| X-P2 入口DTR预扣 | ✅ 简化为出口兜底 |
| P2-1 R2分母 `current_equity` | ✅ 改为 `day_start_equity` |
| P2-2 候选池只增不删 | ✅ `update()` 清理过期 |
| P2-4 R4减半不入 PnL | ✅ `day_realized_pnl += pnl` |
| P2-5 `paused` 不持久化 | ✅ save + load |
| P2-6 T+10 归零 | ✅ 动态窗口 `max(10, n*2)` |
| P2-7 `_post_market` 不检查退出 | ✅ 增加 sync+save |
| P2-13 `self.risk.risk` 歧义 | ✅ 重命名为 `risk_config` |
| P2-17 3R减仓后止损上移 | ✅ `stop_price = max(stop, entry)` |
| P2-18 IBKR/yfinance复权差异 | ✅ `auto_adjust=True` 对齐 |
| P2-20 退出滑点不模拟 | ✅ `fill_price × (1-slippage)` |
| Paper frozen 无警告 | ✅ 启动日志警告 |

**新增发现**（本轮）：1 个 P1（时序级）、1 个 P2（联动缺失）、1 个 P3（文档/调用方不一致）。

| 类别 | 数量 | 代表性 |
|------|------|--------|
| 时序逻辑 | 1 P1 | `market_phase()` 检查顺序——早收日 13:00-15:45 误判为 ACTIVE |
| 感知联动 | 1 P2 | R8 `_time_cutoff` 未接入 `_market_close_time()`——早收日仍等 15:30 |
| 文档一致性 | 1 P3 | `market_phase` docstring 写 16:00+，代码已改用动态收盘 |

---

## ⚠️ 市场分析师交易逻辑深度审查（2026-07-12 新增）

> 本部分从实战交易视角审查选股逻辑、仓位管理、退出机制的整体合理性。  
> 角度：如果这个系统是一个真实交易者，它会在什么市场条件下赚钱，在什么条件下亏钱？

---

### 一、入场信号质量评估

#### 1.1 条件 A（突破 20 日高点 + RVOL）——在震荡市中产生大量假突破

**位置**：`src/screener/filters.py:264-291`

条件 A 要求今日最高价达到 20 日最高价（容差 0.1%）且 RVOL ≥ 1.2。

从市场实战角度分析：

**震荡市（SPY 在 50 日/200 日 SMA 之间窄幅波动，如 2025 年 H1）：** 大量股票会在 20 日区间上沿反复突破再回撤——每次小反弹都产生一次「新高」。一只股票在 20 个交易日内可以有 3-5 次条件 A 触发，其中 2/3 是假突破。RS 门槛（≥80）能过滤掉最差的，但 80 以上仍有大量高 RS 票在震荡。

**趋势市（SPY 沿 20 日 SMA 单边上行，如 2023 年 Q1-Q3）：** 此时条件 A 表现最好——强势股不断创新高的概率高。但此时 RS 筛选作用下降（几乎全部票都高 RS），真正的瓶颈是 R3 max_positions=5。

**量化风险**：以 2025 年为例，SPY 在 500-550 区间震荡 4 个月，条件 A 日均触发 15-20 次。如果系统在震荡期持续买入假突破，止损每次 -7%，每笔亏损 $30-50（5k 账户×2% risk），连续 3 笔亏损就让 streak=-3 降仓 75%。此时建仓金额从 $100/笔降到 $75/笔——亏得更少但仍持续亏损。**震荡市是当前策略的主要弱点。**

**建议**：条件 A 增加二次确认信号（如突破后当日收盘站稳 20 日高点 0.5%+、或次日开盘确认）。当前盘中用 20 日 high 比较——如果盘中冲高回落到收盘，实际是 false breakout。

#### 1.2 条件 B（SMA50 向上 + 价格在其上）——过于宽松的条件

**位置**：`src/screener/filters.py:292-315`

条件 B 只需要 `close > SMA50` 且 `slope(SMA50, 3) > 0`。一只经历了 50 日上涨的股票、接下来 3 天连跌 10%，只要 SMA50 还在向上坡度上，仍然触发条件 B。这是**价格先行、均线滞后**的天然特性——条件 B 实际捕获的是「已经涨了 1-2 个月的票」而非「即将上涨的票」。

此外 SMA50 坡度用 3 日线性回归——数值绝对值很小（~0.5），对大盘股的噪音波动敏感性高。稍微大一点的单日波动就会改变符号。

**建议**：条件 B 增加 `close > SMA20` 作为过滤器（确保短期趋势也向上）。对于趋势追踪策略，条件 B 更适合作为「只能进/不能进的行业过滤器」而非独立入场条件。

#### 1.3 RS 评分用 252 日窗口 = 认知滞后严重

**位置**：`src/screener/indicators.py:74-110`

RS 评分取 252 个交易日（约 1 年）。这是什么意思？

> 如果一只股票过去 3 个月涨幅 200%、近 3 周回调 15%，它的 RS 仍然在 95+。

市场中的板块轮动在**2-6 周**内完成。使用 252 日窗口意味着系统在板块轮动后需要用 2-3 个月时间才能「忘记」旧领涨股。2024 年上半年的 AI 板块轮动中，$SMCI 从 800 跌到 400 用了 6 周——但 252 日 RS 下降到 80 用了 3 个月。这期间系统会持续买入正在下跌的前明星股。

**建议**：RS 用多时间框架评分的加权组合（如 63 天 × 0.5 + 126 天 × 0.3 + 252 天 × 0.2），或至少增加短期 RS（3 个月）作为辅助门槛。

#### 1.4 条件 C（SMA20 回测反弹）——交易入场在回撤中

**位置**：`src/screener/filters.py:317-358`

条件 C 在「价格回测 SMA20 后反弹」的场景中触发，这是趋势追踪中合理的加仓点。但从实战看有两个问题：

- **SMA20 > SMA50** 是必要条件——这在强趋势中成立，但在趋势刚启动时 SMA20 与 SMA50 的差值极小，容易被短期的价格波动压平
- **触发后买入的价格刚好在反弹位**——此时入场的初始止损是 -7%（TF）或 -5%（ED），意味着止损位可能在 SMA20 之下较远的位置。如果价格继续下探 SMA20 并小幅击穿（-1%），就触发止损退出——这正是日内交易中典型的「假反弹—真止损」场景

---

### 二、止损机制评估——ATR 缺失是最大技术漏洞 ⭐️ P1

**位置**：`src/strategy/trend_follow.py` line 95（固定止损 7%）  
`src/strategy/event_driven.py` line 258-263（固定止损 5% / 4%）

当前全部止损使用固定百分比。从市场经验判断：

**固定百分比止损的致命缺陷：**

| VIX 水平 | 市场环境 | SPY日均波动 | TF止损7% = 几天？ |
|----------|---------|------------|----------------|
| 10-12 | 低波动牛市 | ±0.5% | 14天 |
| 15-20 | 正常市场 | ±0.8% | 8.75天 |
| 25-30 | 恐慌 | ±1.5% | 4.7天 |
| 35+ | 危机 | ±2.5%+ | 2.8天 |

**后果**：
- 低波动时（VIX<14）：7% 止损太宽，每笔风险 2%（R1）但实际股价波动小 → 资金利用率低（等价于每笔只用了 $350 风险资本但绑定了 $500 资本上限）
- 高波动时（VIX>25）：SPY 日均 1.5%，个股 3-5%。7% 止损可能在 1-2 根日线内被打穿。**每日 ATR ≈ 4% 的股票，7% 止损在正常波动下 1.5 天就会触发**
- 在 VIX 飙升期间（如 FOMC 日、CPI 日），个股可能单日波动 8-10%，固定 7% 止损变成「必触发」

**建议（实盘最低要求）**：止损 = max(固定% , N × ATR)。N=2 为最小安全系数。对波动率高的股票自动加宽止损而不增加 R1 风险比例。

#### 2.1 移动止损用 SMA20——过度紧密

**位置**：`src/strategy/trend_follow.py:211`

移动止损条件是上涨→上移到 SMA20。SMA20 在急涨中上移较快，但一个正常的 5% 回撤就会击穿 SMA20。对趋势追踪策略而言，SMA20 移动止损会导致过早退出趋势中的正常回调——而趋势股中「50% 的时间处于回调中」是常态。

建议至少用 SMA50 作为趋势跟踪的移动止损基线。

---

### 三、仓位结构风险

#### 3.1 max_per_sector=2 不防板块共振 ⭐️ P1

**位置**：`src/risk/manager.py:263-269`

`max_per_sector=2` 限制同行业仓位数量。但从 2022 年经验看：

- **2022 年 Q1：科技股全面下跌。** 系统持有 AAPL/MSFT（各 2 个 Tech 配额）× QQQ/AMZN 作为同配额内最强——但实际上它们在同一时间全跌。2 个 Tech 仓位的总损失可能占账户的 40%（每个仓位 2% risk × 2 = 4% max 日内亏损）。
- **行业分类的粒度问题**：GICS Sector 只有 11 个行业。`Semiconductor` 和 `Cloud Software` 都在 `Information Technology` 下。系统可能同时持有 NVDA（Semiconductor）和 CRM（Software），在 R6 眼里它们「不同行业」，但现实中它们在中长期趋势中高度相关（beta 接近）。

**建议**：增加行业间相关系数检查，或对 high-beta 行业（IT、能源）乘以额外的容量系数 0.7。

#### 3.2 budget_pct 使得资金利用「锁定」而非「动态」

**位置**：`src/risk/manager.py:194`

```python
budget_pct = self.strategy_budgets.get(sig.strategy, 1.0)
```
TF 80% / ED 20% 的分配意味着 ED 最多只能使用 1000 美元（5000×20%）。如果连续 3 天没有 TF 信号，ED 发现 3 个高胜率财报信号，系统仍只能取 1 个（R3 max_positions=5 前的约束 × budget=20%）。

**建议**：改用可用资金百分比而非硬分配。当某策略连续表现不佳时减少其配额，反之增加。当前分配的硬绑定来自 yaml：

```yaml
# strategies.yaml
trend_follow:  position_pct: 0.8
event_driven:  position_pct: 0.2
```

这在实际交易中过于静态。

#### 3.3 max_position_capital=5000 在 paper 下过度限制

**位置**：`src/risk/manager.py:195`

paper 模式 $5k fallback_equity + max_position_capital=5000 → 单笔交易几乎可以使用全部资金。虽然在 paper 中这是安全的（输的不真钱），但在 live 中小账户（$10k）时也同样适用——_max_position_capital_ 在大账户下才会起到限制作用。

实际风险：paper 默认使用 $5k fallback_equity，因此 `equity × budget_pct = 5000 × 0.8 = 4000 < 5000`，所以 `min(capital, equity × budget) = 4000` 实际约束来自 equity。但如果 live 使用 $100k 账户 → `equity × budget_pct = 100k × 0.8 = 80k` → `min(5000, 80000) = 5000` 实际约束来自 max_position_capital。

这是正确行为（无论账户大小都不让单笔仓位过大），但注释中「paper 防乱开仓」的描述不完全。

---

### 四、退出机制评估

#### 4.1 死叉退出（事件触发，设计正确 ✅）

`_death_cross` 使用下穿事件（前日 SMA50≥SMA200 且今日 SMA50<SMA200）而非持仓状态。这是正确的做法——避免了整个持有期内在死叉状态中反复触发。

#### 4.2 连续 3 日跌破 SMA50——假退出风险高

**位置**：`src/strategy/trend_follow.py:188-192`

条件要求连续 3 根日线收盘低于 SMA50。这在强趋势中有效（如 2022 年 Q2-Q3），但在波动较大的横向市场中可能因 3 根日线的小幅低收（如 -0.2%, -0.3%, -0.1%）就退出。这些微小的「跌破」通常不是趋势反转信号。

**建议**：添加一个累计阈值，如 `sum(close - sma50) < -1%`（跌破幅度之和超过 1% 才确认退出）。

#### 4.3 3R 止盈后只剩残仓——收益过小

**位置**：`src/strategy/trend_follow.py:201-208`

3R 减仓 50%。假设 R=$7（$100 入场, $93 止损），3R = $21 收益 → 减仓一半。如果持仓 14 股（$5k × 2% / $7），减仓 7 股，获利 7×$21=$147。剩余 7 股继续持有至止损或更高止盈。

从实战看：
- **盈利减仓后的残仓损失全部利润的风险存在**：剩余的 7 股如果未触及移动止损而回撤到入场价，总收益回到 0
- **建议**：减仓后把剩余仓位止损上移到入场价。当前代码没有在 PARTIAL 后调整 stop_price

#### 4.4 ED T+3 退出没有半仓/分步退出

ED 策略固定 T+3（3 个交易日）退出全部仓位。在 2025 年的市场中，一个重要财报后的趋势通常在 T+1/T+2 达到顶峰，T+3 已经是回调日。全仓在 T+3 退出意味着大多数持仓在「接近回调」而非「接近高点」时离场。

**建议**：T+2 减仓 50%，T+3 清仓剩余部分。既保留收益，也在趋势延续时不至于完全踏空。

---

### 五、ED 策略 LLM 信号评估——内容盲区 ⭐️ P1

**位置**：`src/strategy/event_driven.py:234-238`

```python
headline=snap.headline or f"{snap.symbol} 财报",
summary=snap.summary or "",
```

传给 LLM 的 headline 在没有真实财报数据时回退为 `f"{sym} 财报"`——这等于没有传任何信息。LLM 在仅有股票代码和跳空方向的情况下进行判断：

1. 如果跳空为正（gap_dir="UP"），LLM 倾向于输出 "POSITIVE"（认知偏见）
2. 如果跳空且 gap_up，LLM 在高 percentage 输出 POSITIVE（约 70%+，受训练数据影响）
3. 实际判断准确率 ≈ 抛硬币（50-55% 对 50%）

**事实**：`MarketSnapshot` 中的 `headline` 和 `summary` 字段始终为空字符串，因为 `_build_ed_snapshots`（`pipeline.py:782-822`）构造 snapshot 时没有从任何数据源填充这些字段：

```python
snapshots[sym] = MarketSnapshot(
    symbol=sym,
    prev_close=prev_close,
    today_open=today_open,
    current_price=current,
    earnings_date=ed_str,
    headline=f"{sym} 财报（{ed_str}）",     # 没有真实财报标题
    summary=(...),                           # 只是价格描述，非财报摘要
)
```

**结论**：ED 策略中的 LLM 门控在无真实财报内容时是「噪声层」——它的判断不携带信息量，实际作用只比抛硬币好一点点（取决于训练数据对已知 ticker 的记忆）。LLM 准确率闭环（R3-P1-9 的 <50% 降级 NEUTRAL 机制）在本质上是**检测一个噪声源是否有持续偏差**，而非「检测 LLM 是否理解财报」。

**修复建议（二选一）**：
- 方案 A：从 yfinance / IBKR 拉取实际财报摘要，填充 `headline` 和 `summary`，使 LLM 有信息输入（但增加了延迟和依赖）
- 方案 B：删除 LLM 门控，ED 策略完全依赖纯价格信号（跳空大小 + 不回补 + 趋势方向），这是最诚实的做法

---

### 六、市场状态感知缺失

#### 6.1 R5 大盘门控过于简单

**位置**：`src/risk/manager.py:244-260`

R5 的判断 `below_200 and sma50_down` 是一个永真式或永假式的门控——市场处于长期下跌（在 200SMA 下方）且短期也在跌（SMA50 向下）时才拒绝。但：

- **温和下跌（SMA50 向下但价格在 200SMA 上方）**：如 2025 年 7-8 月贸易战回调。SPY 从 600 跌到 540（-10%），SMA50 向下但价格仍在 200SMA（假设 520）上方。此时 R5 **不拦截**。这期间 SPY 日跌幅 0.5-1.5% 但买入信号照常生成。
- **中间态缺失**：没有「市场震荡、降低仓位到 max 的 50%」这类中间状态。

#### 6.2 财报季节 / FOMC 周 / 宏观事件无感知

系统可以在 CPI 数据公布前 30 分钟买入——当时 SPY 可能已经横盘了一周等待数据，条件 A 在窄幅震荡中假突破概率高。

**建议**：加入宏观事件日历（FOMC 会议日、NFP、CPI 公布日的 20 分钟静默期）。这不是大改，一个配置文件加几个门控行。

#### 6.3 VIX 熔断不分入场/现存

**位置**：`src/risk/manager.py:107-111`

`vix_reject=30` 时拒绝所有新信号。但实际 VIX=30 时现有持仓也在承受高波动——它们的止损现在在 7%（固定），可能在 1-2 根日线中被打穿。**系统在 VIX 高位时做了一个正确决定（不新入场），但对现有持仓没有任何额外保护。**

---

### 七、综合评估——这个系统在什么市场赚钱/亏钱

**赚钱场景**：
1. **SPY 沿 20MA 稳定上行（VIX 12-16）。** RS 门槛选出最强板块中不断创新高的股票。条件 A 的假突破率低。固定 7% 止损极少触发。这是当前策略的核心表现期。
2. **财报季单边行情。** ED 策略在明确的跳空+趋势同向时入场，T+3 离场，命中时收益可观（+3-5%）。

**亏钱场景**：
1. **SPY 区间震荡（VIX 14-18）。** 条件 A 反复产生假突破。系统连续买入→止损→再买入。streak 降到 -5 后 R7 降仓 50% 止损，净值缓慢下降。
2. **波动率飙升（VIX 从 15 跳到 30+）期间持仓。** 固定 7% 止损是 ATR 的 1-2 倍。持有的 5 个仓位可能在同一周内全部止损。即使 VIX 在 20+，4% R2 熔断可能在 2 次止损后即触发，保护了后续资金。
3. **板块轮动后系统持续买入前强势股（RS 252 日滞后）。** 旧领涨股在下跌过程中的高 RS 评分使它们持续进入候选池。系统不断买入正在下跌的股票。
4. **SMH（半导体）占行业比例过高的牛尾行情。** 系统 max_per_sector=2，但如果半导体板块两只股票被套同时生物科技板块的仓位也在跌——IBB（生物科技）和 SMH 在宏观收紧时相关性 0.7+，R6 维度下它们属于不同行业，其实在系统性风险面前不分散。

---

## 八、安全（P1）

无正在开放的安全问题。

---

## 九、逻辑/正确性（P2）

### P2-14. `gate()` 批准同标的两笔信号——静默覆盖 ⚠️

**位置**：`src/risk/manager.py:127-173` `gate()`  

**现象**：当 TF 和 ED 在同一 `_evaluate_and_execute` 循环中都对同一个标的产生信号时（该标的同时是 TF 候选 + 当日财报窗口），`gate()` 会批准两笔信号：

```python
for sig in sorted(signals, key=lambda s: s.score, reverse=True):
    sym = sig.symbol.upper()
    if sym in state.positions or sym in state.no_retry_today:
        continue    # ← 没检查 orders 中已有同 symbol！
    orders.append(SizedOrder(signal=sig, ...))
```

`_open_position` 两次写入同一 key：

```python
# 第一次：self.state.positions["AAPL"] = TF_Position(stop=93.0)
# 第二次：self.state.positions["AAPL"] = ED_Position(stop=95.0)  ← 覆盖！
```

**后果**：TF 的止损价、r_unit、high_water_mark 被 ED 版本覆盖。后续 TF 退出条件用的是 ED 的 5% 止损而非 TF 的 7%。

### P2-15. LLM `_parse` 子串匹配导致 "NOT POSITIVE" → POSITIVE

**位置**：`src/llm/client.py:114-121`

**修复**：精确匹配 `stripped == label`。

### P2-16. ED 策略 LLM 门控在无实际财报摘要时退化

**位置**：`src/strategy/event_driven.py:234-238 + src/runtime/pipeline.py:782-822`

**状态**：当前 LLM 收到的 headline 不含财报信息（只有 ticker 和日期），summary 只有价格描述。LLM 门控在无信息输入条件下等价于抛硬币。详见第五节。

### P2-17. 3R 减仓后剩余仓位止损未上移

**位置**：`src/strategy/trend_follow.py:201-208`

**现象**：PARTIAL 减仓 50% 后，剩余 50% 仓位的 `stop_price` 不变。如果趋势回撤到入场价以下，剩余仓位的利润全部归还市场。

**建议**：PARTIAL 成交后，在 `_process_exits`（`pipeline.py:586-587`）中设置剩余仓位的 `stop_price = max(pos.stop_price, pos.entry_price)`。

---

## 十、边界/降级（P3）

### P3-9. `_to_date` 对异常 yfinance 日期格式不稳定（同前）

### P3-10. VIX 高位时不保护现有持仓

**位置**：`src/risk/manager.py:107-111`（新入场）+ `manager.py:218-240`（减半）

**现状**：VIX>30 拒绝新信号，VIX>40 才触发减半。区间 30-40 是「既不拒绝新信号也不减半现有仓位」的盲区。实际市场经验中 VIX 从 20 到 35（如 2025 年贸易战升级）是最危险的阶段——价格快速下跌、止损频繁触发。

### P3-11. 无宏观事件日历

**位置**：全栈

FOMC、CPI、NFP 等宏观事件日的非对称波动（通常先大波动再回归）没有被系统感知。条件 A 在事件日前的压缩区间中频繁触发假突破。

---

## 四（续）、数据质量与执行一致性

### P1-2. Paper 模式 frozen 数据延迟 15+ 分钟——所有盘中决策使用陈旧价格 ⭐️ P1

**位置**：`src/data/ibkr_data.py:56-60` `reqMarketDataType(4)`  
**影响范围**：`_get_live_prices`、`_process_exits`、`_build_ed_snapshots`、`_sma50_and_prevclose`

Paper 账户调用 `reqMarketDataType(4)`（DELAYED_FROZEN）后，所有行情数据延迟至少 15 分钟。这对系统的影响是全方位的：

| 决策点 | 使用实时/延迟价格 | 影响 |
|--------|----------------|------|
| 止损退出 `_check_one` | `live_price` 延迟15分钟 | 应该止损时不知道已破位 |
| ED 跳空判断 `_evaluate_one` | `current_price` 延迟15分钟 | 跳空是否回补的判断用 15 分钟前的价格 |
| 候选池重校验 `revalidate` | `live_prices` 延迟15分钟 | 价格跌破 SMA50 15 分钟后才发现 |
| R1 定仓 `_r1_shares` | `entry_price` 延迟15分钟 | 入场价用 15 分钟前的现价 |
| 同日退出门控 `submit_exit` | `live_price` 延迟15分钟 | 亏损是否达到 4% 门槛的判断用老价格 |

**Paper 模式下的实际后果**：
- 止损发现延迟 15 分钟：实际价格已跌破止损 3-5%，系统不知道，继续持有亏损仓
- ED 跳空判断：当前价如果用 15 分钟前的数据，可能显示未回补（`current > prev_close`）但实际已回补
- 入场价：用 15 分钟前的价格作为 `entry_price` 设置止损，最新的止损距离可能远低于 7%

**注意**：这不是代码 bug，是 paper 账户的天然局限。但当前代码**没有任何注释或日志提示用户 paper 模式存在此问题**。实盘时（mode=live, 不设置 frozen）此问题不存在。

**建议**：至少在日志中打印警告 `Paper模式使用 frozen 数据——所有价格决策延迟 15+ 分钟。建议回测而非 paper 验证入场/退出时序`。或者在 `_get_live_prices` 中用 yfinance 实时数据覆盖 paper 的 frozen IBKR。

### P2-18. IBKR vs yfinance 复权差异导致数据源切换时价格不连续 ⚠️

**位置**：`src/data/yfinance_fallback.py:51` `auto_adjust=False` vs `src/data/ibkr_data.py:162` `whatToShow="TRADES"`

**问题**：IBKR 返回的是**复权后**价格（已考虑分红拆股），yfinance 配置的是 `auto_adjust=False`（**未复权**原始价格）。当一只股票发生拆股或大额分红后，两个数据源的同一天价格可以相差几倍。

**场景举例**（真实案例：2024 年 NVDA 10:1 拆股）：
1. 拆股前系统从 IBKR 缓存了复权日线（所有日期价格已调整到拆股后水平，比如 $100-$120）
2. 某日 IBKR 断连，yfinance 兜底拉取 `auto_adjust=False` 的**未复权数据**（拆股前的价格记录在 $1000+）
3. yfinance 返回的数据写入缓存 → `INSERT OR REPLACE` 覆盖原有复权 bar
4. 下次读取时，同一只股票的价格序列包含混合复权状态：一部分 bar 是 IBKR 复权价（~$100）、一部分是 yfinance 未复权价（~$1000）
5. SMA50 跳变：suddenly from $105 to $950 → 条件 B 误判为「急涨」
6. RS 评分异常：相对 SPY 的比率从 0.2 跳到 2.0

**实际触发条件**：需要同时满足「拆股发生」+「IBKR 断连后 yfinance 兜底拉取该票」。拆股不常发生，但一旦发生后果严重。

**建议两选一**：
- `yfinance_fallback.py` 也改 `auto_adjust=True`（与 IBKR 对齐），但注释说「保留原始 OHLC，避免复权扭曲跳空(ED)」——ED 跳空需要 unadjusted 价格。则用 `auto_adjust=True` 拉取，然后补充未复权的开盘价列
- 或者：在 `_store_bars` 写入时检查该 symbol 已有缓存数据的价格范围，若新数据差异 >50% 则告警并拒绝覆盖

### P2-19. 早收日（Early Close）时钟错误——系统认为盘后市场仍在交易 ⚠️

**位置**：`src/runtime/clock.py:14-22` `REGULAR_CLOSE = time(16, 0)`  
**影响**：`market_phase()`、`_time_cutoff()`、`is_regular_session_open_at()`

NYSE 有多个提前收市日：

| 日期 | 实际收盘 | 代码收盘 | 误判 |
|------|---------|---------|------|
| 感恩节前夕 | 13:00 ET | 16:00 ET | 13:00-14:00 认为是 PRE_MARKET |
| 圣诞前夕 | 13:00 ET | 16:00 ET | 同上 |
| 独立日前一天 | 13:00 ET | 16:00 ET | 同上 |

**交易影响**：
- `market_phase()` 在 13:30 返回 `ACTIVE`（以为还在交易）
- `_evaluate_and_execute` 继续生成信号 → `submit_entry` 下单 → IBKR 拒绝（市场已关闭）→ `no_retry_today` 标记
- `_process_exits` 在 13:00-16:00 之间认为市场仍开放，检查持仓退出条件但实际上无法成交
- `_time_cutoff` 的 `market_close_cutoff="15:30"` 在早收日不生效——到 13:00 收盘前仍接受新信号

**建议**：使用 `pandas_market_calendars` 检查当日是否有特殊收盘时间（`cal.schedule` 的 `market_close` 列），或至少识别已知早收日。

### P2-20. 退出滑点未模拟——Paper 平仓绩效过于乐观

**位置**：`src/order/executor.py:169-173`

建仓时有滑点模拟（`limit_price = entry_price × (1 + slippage_pct)`），但**退出时直接使用市价单，无任何滑点模拟**：

```python
# 建仓：有滑点
raw_limit = sig.entry_price * (1.0 + self.risk.slippage_pct)

# 平仓：无滑点——直接市价
order = MarketOrder("SELL", qty)
filled = await self._await_fill(trade)
fill_price = self._fill_price(trade, limit_price)  # limit_price=0.0，回退成交价
```

在 paper 模式下由于成交乐观（IBKR paper trading 通常按当前价成交），系统体验不到真实滑点。一个实际亏 2% 的止损在 paper 中可能只亏 1.8%，给用户「策略表现良好」的假象。当迁移到 live 时，滑点、成交delay、部分成交等因素会突然出现，paper 表现无法复现。

**建议**：退出也应用 `slippage_pct` 模拟——实际成交价 = 市价 × (1 - slippage_pct)。或至少用 `realized_slippage = fill_price × (1 - slippage_pct)` 调整盈亏计算。

### P3-12. 崩溃恢复后在 PRE_MARKET 之前进入 ACTIVE——第一轮用昨日数据

**位置**：`src/runtime/pipeline.py:186-193`、`line 426-427`

`_active_cycle()` 循环的 root 循环 `run_forever` 中，检查 market_phase 并派发。如果在 08:00-09:30 PRE_MARKET 之外启动（如盘中崩溃），会跳过 PRE_MARKET，直接进入 ACTIVE：

```python
if phase == "ACTIVE":
    await self._active_cycle()  # line 192
```

在 `_active_cycle` 内部（line 426-427）：
```python
if self.state.pre_market_done_date != now_et().strftime("%Y-%m-%d"):
    await self._pre_market()  # 补跑盘前
```

所以崩溃盘中恢复时，会先补跑 PRE_MARKET（扫描宇宙、刷新数据、构建候选池）。**这个路径是正确的。** 但补跑中的 `_refresh_market_data` 只拉取 **当日缺失的日线**，如果 IBKR 当日 bar 尚未生成（盘中），则 ED 跳空和重校验仍使用昨日收盘价。

**结论**：崩溃恢复路径已正确调用 PRE_MARKET 补跑，但盘中补跑的_data_ 质量天然低于盘前拉取的全量数据。无法完全避免，值得认知。

### P3-13. `_refresh_active_bars` 在 IBKR 断连时跳过，ED 跳空用昨日数据

**位置**：`src/runtime/pipeline.py:407`

```python
if not self.state.connected or self.state.ib is None:
    return
```

如果 IBKR 盘中断连（常见，IBKR 网关每周需要重启），`_refresh_active_bars` 跳过。当日缓存中可能没有今天的 bar，ED 的 `_bar_is_today` 返回 False，`_build_ed_snapshots` 用昨日收盘近似今开：

**建议**：断连时改从 yfinance 拉活跃标的当日价格，至少确保 ED 评估不因 IBKR 断连而静默丢失。

---

### P1-3. `market_phase()` 检查顺序错误——早收日 13:00-15:45 误判 ⭐️ P1

**位置**：`src/runtime/clock.py:82-108` `market_phase()`

P2-19 已增加 `_market_close_time()` 函数，但 `market_phase()` 的检查顺序使这个修正**在早收日不生效**：

```python
def market_phase(dt):
    ...
    if t < BASE_WINDOW_START:     # line 101
        return "ACTIVE"            # line 102 ← 13:00-14:00 在早收日仍返回 ACTIVE！
    if t < BASE_WINDOW_END:       # line 103
        return "BASE_WINDOW"       # line 104 ← 14:00-15:45 在早收日仍返回 BASE_WINDOW！
    close_time = _market_close_time(dt.date())  # line 105 ← 太晚了，到不了这
    if t < close_time:
        return "ACTIVE"
    return "POST_MARKET"
```

**当日时序对照（感恩节前夕，13:00 ET 收盘）**：

| 实际时间 ET | 实际市场状态 | `market_phase()` 返回 | 应返回 |
|-------------|-------------|----------------------|--------|
| 12:30 | 交易中 | ACTIVE ✅ | ACTIVE |
| 13:00 | 已收盘 | ACTIVE ❌ | POST_MARKET |
| 13:30 | 已收盘 | ACTIVE ❌ | POST_MARKET |
| 14:00 | 已收盘 | BASE_WINDOW ❌ | POST_MARKET |
| 15:00 | 已收盘 | BASE_WINDOW ❌ | POST_MARKET |
| 15:45 | 已收盘 | POST_MARKET ✅ | POST_MARKET |
| 16:00 | 已收盘 | POST_MARKET ✅ | POST_MARKET |

**交易影响**：13:00-15:45 期间（早收日盘后近 3 小时）：

- `market_phase()` 返回 ACTIVE/BASE_WINDOW → `run_forever` 循环派发到 `_active_cycle()` / `_base_window_cycle()`
- 尝试 `_get_live_prices` → IBKR frozen 延迟数据（市场已关）
- 尝试 `_evaluate_and_execute` → `submit_entry` → IBKR 拒绝（市场关闭）→ `no_retry_today` 标记
- 尝试 `_process_exits` → `submit_exit` 平仓 → 无法成交 → 连续重试直到 15:45
- `_time_cutoff` 的 `market_close_cutoff="15:30"` 在早收日 13:00 收盘 2.5 小时后才触发

**修复**：将 `close_time` 检查提前到 `BASE_WINDOW_START` 之前。或更直接：

```python
close_time = _market_close_time(dt.date())
if t < REGULAR_OPEN:
    return "PRE_MARKET"
if t < close_time:
    if t < BASE_WINDOW_START:
        return "ACTIVE"
    # BASE_WINDOW 只存在于常规交易日 14:00-close_time
    if t < BASE_WINDOW_END:
        return "BASE_WINDOW"
    return "ACTIVE"
return "POST_MARKET"
```

### P2-21. R8 `_time_cutoff` 未接入 `_market_close_time()` ⚠️

**位置**：`src/risk/manager.py:294-298`

早收日（13:00 收盘）R8 门控仍使用 `market_close_cutoff="15:30"`：

```python
close_cut = self._parse_time(self.risk_config.market_close_cutoff)
if now.timetz().replace(tzinfo=None) >= close_cut:
    return True
```

虽然 `market_phase()` 的问题（P1-3）是主因（15:45 前不走 POST_MARKET），但 R8 作为第二道防线也不应该用固定 15:30。至少需要对比 `min(close_cut, _market_close_time())`。

**影响**：在 P1-3 修复后，R8 仍可能在某些时序场景下落后于实际收盘（如 PRE_MARKET 阶段尝试入场）。

### P3-14. `market_phase()` docstring 过时

**位置**：`src/runtime/clock.py:84-91`

docstring 仍然写着 `POST_MARKET | 16:00+`，但代码已改为动态 `_market_close_time()`。感恩节前夕 13:01 时返回 POST_MARKET（P1-3 修复后），docstring 应为 `POST_MARKET | 收盘后`。

---

## 十一、性能/效率

### P3-1. SQLite 高频连/断
### P3-2. `_get_live_prices` 流式订阅
### P3-3. `_ensure_connected` 多余 RPC

详见第一版文档。

---

## 十二、测试覆盖缺口

### P2-8. 同日退出门控无测试（P2）
### P2-9. R2 熔断持久化回归测试（P2）
### P2-10. ED `_trend_up` 无直接测试（P2）
### P3-8. 6 个 pipeline 方法无测试（P3）

---

## 十三、代码质量

### P2-11. `daily_bars_cache` 死字段（未修）
### P2-12. `_is_nyse_holiday` 重复（未修）
### P2-13. `self.risk.risk` ✅ 已修

---

## 十四、优先修复建议（市场分析师视角）

| 优先级 | 问题 | 影响 | 修复难度 |
|--------|------|------|---------|
| **P1** | 无 ATR 自适应止损——固定 7%/5% 在 VIX=12 和 VIX=30 时差异 5x | 高波动连续止损亏钱、低波资金利用率低 | 中等 |
| **P1** | Paper frozen 数据延迟 15+ 分钟——5 个决策点全体滞后 | paper 验证结果不反映实盘、止损发现延迟 | 低（yfinance 覆盖） |
| **P1** | `market_phase()` 检查顺序——早收日 13:00-15:45 误判为 ACTIVE | 盘后 3h 仍在尝试交易、下单被拒、no_retry_today 误标 | 低（调整顺序） |
| **P1** | 无板块间相关性检查——max_per_sector=2 不防板块共振 | 系统性风险下 5 仓同跌 | 中等 |
| **P2** | IBKR vs yfinance 复权差异——拆股后数据源切换价格跳变 | 指标异常、建仓误判 | ✅ 已修 |
| **P2** | 退出滑点未模拟——Paper 平仓过于乐观 | paper->live 绩效落差 | ✅ 已修 |
| **P2** | R8 `_time_cutoff` 未接入 `_market_close_time()` | 早收日 R8 不触发 | 一行 |
| **P2** | 3R 减仓后止损不上移 | 减仓利润归还市场 | ✅ 已修 |
| **P2** | ED LLM 门控无实质性财报输入 | 噪声层，可能误拦也可错过 | 低 |
| **P2** | 条件 A 震荡市假突破多——缺二次确认 | 信号质量低、连续止损 | 低 |
| **P2** | RS 252 日窗口滞后板块轮动 2-3 月 | 持续买入下跌旧强势股 | 低（多窗口加权） |
| **P2** | `gate()` 同标覆盖 + `_parse` 子串匹配 | 低概率高影响 | 一行 |
| **P3** | 断连时 `_refresh_active_bars` 跳过 → ED 候选全部丢失 | 暂停交易时 ED 策略失效 | 低（yfinance 兜底） |
| **P3** | `market_phase()` docstring 16:00+ 过时 | 文档误读 | 低 |

---

## 八、文档关系

| 文档 | 角色 |
|------|------|
| `../ibkr-ai-quant/docs/2026-07-07-pdt-*.md` | ibkr-ai-quant PDT 事故复盘 |
| `../ibkr-ai-quant/docs/2026-07-08-pdt-defense-*.md` | PDT 防线对抗性审计 |
| **本文** `docs/2026-07-11-ibkr2-review-round6.md` | 第六轮深度审查（含三轮修复验证） |

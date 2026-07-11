# ibkr2 修复方向指引（供 DeepSeek 实施）

> 依优先级排列。每个问题标注：文件路径 · 改动量 · 测试要求

---

## 批次 1：Bug 修复（低风险，一行到几行）

### FIX-01. `market_phase()` 早收日误判 — P1

**文件**：`src/runtime/clock.py:82-108` `market_phase()`

**问题**：`close_time` 在 `BASE_WINDOW_START` 之后才检查，早收日（13:00 收盘）在 13:00-15:45 期间返回 ACTIVE/BASE_WINDOW。

**修复**：
```python
def market_phase(dt=None):
    dt = dt or now_et()
    if not is_nyse_trading_day(dt.date()):
        return "CLOSED"
    t = dt.timetz()
    if t < PRE_MARKET_START:
        return "CLOSED"
    if t < REGULAR_OPEN:
        return "PRE_MARKET"
    close_time = _market_close_time(dt.date())
    if t < close_time:
        if t < BASE_WINDOW_START:
            return "ACTIVE"
        if t < BASE_WINDOW_END:
            return "BASE_WINDOW"
        return "ACTIVE"
    return "POST_MARKET"
```

**关键**：`close_time` 提到 `REGULAR_OPEN` 之后立即检查，再分 ACTIVE/BASE_WINDOW。

**测试**：冻结 `_market_close_time` 返回 `time(13,0)`，验证 13:01 返回 POST_MARKET；冻结返回 `time(16,0)`，验证 14:30 返回 BASE_WINDOW。

**改动量**：~5 行

---

### FIX-02. `gate()` 同名双标静默覆盖 — P2

**文件**：`src/risk/manager.py:133-173` `gate()` for 循环内

**问题**：TF 和 ED 同时对同一标的产生信号时，`orders` 中出现两个相同 symbol 的 `SizedOrder`，第二笔 `_open_position` 覆盖第一笔。

**修复**：在 for 循环内（symbol 去重检查后、`orders.append` 前），增加 `orders` 已批准集合检查：

```python
# 在 `if sym in state.positions or sym in state.no_retry_today:` 之后增加
approved = {o.signal.symbol.upper() for o in orders}
if sym in approved:
    continue
```

**注意**：不要在外面计算 `approved`，因为它需要在每次 append 后更新。最简洁就是每次都重新计算（orders 数量小，开销可忽略）。

**测试**：`test_risk_manager.py` 加一个用例——构造两个同 symbol 但不同 strategy 的信号，`gate()` 返回只含第一笔。

**改动量**：2 行

---

### FIX-03. LLM `_parse` 子串匹配 — P2

**文件**：`src/llm/client.py:114-121` `_parse()`

**问题**：`"POSITIVE" in "NOT POSITIVE"` → True，模型意外产出近似文本时误判。

**修复**：改为精确匹配：

```python
text = (raw or "").strip()
for label in _VALID:
    if text.upper() == label:
        return label
return "NEUTRAL"
```

**测试**：`test_event_driven_llm.py` `TestLLMClient::test_parse_variants` 中补充 `"NOT POSITIVE"` 应返回 NEUTRAL 的用例。

**改动量**：3 行

---

### FIX-04. R8 `_time_cutoff` 未用动态收盘 — P2

**文件**：`src/risk/manager.py:294-298` `_time_cutoff()`

**问题**：`market_close_cutoff="15:30"` 硬编码，早收日（13:00 收盘）仍等到 15:30 才禁开新仓。

**修复**：导入 `_market_close_time`（来自 `src.runtime.clock`），在门控中用动态收盘时间：

```python
from src.runtime.clock import _market_close_time

def _time_cutoff(self) -> bool:
    now = now_et()
    close_time = _market_close_time(now.date())
    config_cut = self._parse_time(self.risk_config.market_close_cutoff)
    # 取两者更早的那个
    effective_cut = min(close_time, config_cut)
    if now.timetz().replace(tzinfo=None) >= effective_cut:
        return True
    # ...周五11点逻辑不变...
```

**注意**：`min(time, time)` 按时间序比较，Python 原生支持。`close_time` 和 `config_cut` 都是 `datetime.time` 类型。
另外，`_market_close_time` 是 `clock.py` 的私有函数（以下划线开头），如果 DeepSeek 报 lint 警告，可以改成公开 `market_close_time`（只改函数名，不改变行为）。建议统一：`clock.py` 中改为 `def market_close_time(...)` 公开，`_market_close_time` 保留别名。

**测试**：冻结 `_market_close_time` 返回 13:00，验证 13:01 时 `_time_cutoff()` 返回 True。冻结返回 16:00，验证 15:45 仍返回 False。

**改动量**：~5 行

---

### FIX-05. `market_phase()` docstring 过时 — P3

**文件**：`src/runtime/clock.py:84-91`

**问题**：docstring 写 `POST_MARKET | 16:00+`，但代码已动态收盘。

**修复**：把 `| POST_MARKET | 16:00+ | 盘后` 改为 `| POST_MARKET | 收盘后 | 盘后`。同时修改注释中硬编码的 16:00。

**改动量**：2 行

---

### FIX-06. `daily_bars_cache` 死字段 — P2

**文件**：`src/runtime/state.py:43`

**问题**：声明为 `dict[str, pd.DataFrame]` 但从未被写入或读取。

**修复**：直接删除该行。

**注意**：检查是否有遗留代码在别处引用 `state.daily_bars_cache`。搜索整个项目确认无引用后删除。

**测试**：不需要，纯代码清理。

**改动量**：1 行

---

### FIX-07. `_is_nyse_holiday` 函数重复 — P2

**文件**：`src/data/calendar.py:23` + `src/runtime/clock.py:30-42`

**问题**：完全相同函数在两个模块中定义。`calendar.py` 已经有 `from src.runtime.clock import _is_nyse_holiday` 的导入引用。

**修复**：删除 `src/data/calendar.py` 中重复的函数定义（24-35 行范围内）。确认只有 `is_nyse_trading_day` 在使用这个函数，导入已经存在了。

**测试**：纯重构，测试不应受影响。

**改动量**：删除 ~10 行

---

### FIX-08. `_post_market` 中 `_sync_and_settle` 应幂等且异常容错 — P2

**文件**：`src/runtime/pipeline.py:499-510`

**问题**：`_post_market` 现在加了 `_sync_and_settle`，但如果 sync 抛异常（如 IBKR 断连），会跳过持久化。`_sync_and_settle` 上已有 try/except 吗？检查。如果没有，增加 try/except 确保即使 sync 失败也执行 save。

**修复**：
```python
async def _post_market(self) -> None:
    today = now_et().strftime("%Y-%m-%d")
    if self.state.post_market_done_date == today:
        return
    LOG.info("POST_MARKET 同步 + 持久化")
    try:
        await self._sync_and_settle()
    except Exception:
        LOG.warning("盘后同步失败，继续持久化", exc_info=True)
    self.state.save_positions(self.positions_path)
    ...
```

**测试**：用 stub 让 `_sync_and_settle` 抛异常，验证 save 仍执行且 `post_market_done_date` 仍更新。

**改动量**：+5 行

---

## 批次 2：策略增强（中等风险，需 review）

### FIX-09. ATR 自适应止损 — P1

**文件**：`src/strategy/trend_follow.py` `_check_one()` + `src/strategy/event_driven.py` `_evaluate_one()`  
**配置**：`config/strategies.yaml`

**方向**：固定止损改为 `max(固定%, ATR 倍数)`。

**具体实施**：

1. `trend_follow.py` — 在 `_check_one` 入口处，从日线 DataFrame 计算 ATR(14)（已有 `compute_all_indicators` 返回 `atr14`）。动态止损价：
   ```python
   atr14 = indicators.get("atr14")
   if atr14 is not None and not atr14.empty:
       atr_val = float(atr14.iloc[-1])
       stop_loss_pct = max(self.params.stop_loss_pct, atr_val / price * 2.0)
   else:
       stop_loss_pct = self.params.stop_loss_pct
   fix_stop = price * (1.0 - self.params.stop_loss_pct)
   atr_stop = price - atr_val * 2.0
   dynamic_stop = min(fix_stop, atr_stop)  # 取更保守的（更宽的止损）
   ```

2. 同理修改 `event_driven.py` 的 `_evaluate_one`。

3. 不需要改 `_r1_shares`（R1 仍用 entry_price - stop_price 计算每股风险，ATR 止损更宽时自然减少股数）。

**测试要求**：注入高波动率日线（ATR 大），验证 `_check_one` 返回的止损比固定 7% 更宽。注入低波动日线（ATR 小），验证止损 = 固定 7%。

**改动量**：趋势跟踪 ~10 行 + 事件驱动 ~10 行 + strategies.yaml 加 `atr_multiplier: 2.0`

---

### FIX-10. ED LLM 门控方案定案（二选一）— P2

**文件**：`src/strategy/event_driven.py` `_evaluate_one()` + `src/runtime/pipeline.py` `_build_ed_snapshots()`

**我的推荐（方案 B）：删除 LLM 门控，ED 完全依赖纯价格信号。**

理由：
- LLM 门控当前无实质性财报输入（headline = 无信息、summary = 价格描述）
- 从 yfinance 拉实际财报摘要 ① 增加延迟 ② API 可能超时/限流 ③ 拉来后 LLM 判对仍需验证
- 纯价格信号（跳空 >1% + 30 分钟不回补 + 趋势同向）已经是多条件过滤，够用了

**具体实施（方案 B）**：

1. `event_driven.py` `_evaluate_one()` — 删除 LLM 相关代码（约 10 行：`judgment, used_provider = await self.llm.judge_earnings_impact_ex(...)` 到 `if judgment == "NEGATIVE": return None` 整块）
2. `event_driven.py` `__init__` — `self.llm` 参数可保留但不再用于入场判断（留作将来备用）
3. 删除 `event_driven.py` 中 LLM 准确率降级逻辑（`self.stats.accuracy() < 0.5` 块）
4. 保留 `EarningsStatsTracker` 类本身（可用于未来数据收集，不占用运行时）
5. `pipeline.py` `_build_ed_snapshots()` — 简化 `headline` 和 `summary` 字段，不需要再从 IBKR/yfinance 拉新闻。

**测试要求**：移除后保持现有测试通过（`test_event_driven_llm.py` 中关于 LLM 判断的测试需要保留或调整方向——建议保留 StubLLM 测试架构但移除「NEGATIVE → 跳过」的断言，改为验证纯价格信号路径）。

**改动量**：删除 ~15 行代码

---

### FIX-11. 条件 A 震荡市二次确认 — P2

**文件**：`src/screener/filters.py:264-291` `_check_condition_a()`

**方向**：突破 20 日高点时，要求收盘价也站上 20 日高点（而非盘中最高价达到）。

**差异**：
```python
# 当前：盘中最高价达到 20 日最高
today_high = highs.iloc[-1]
max_20d_high = highs.max()
passed = today_high >= max_20d_high * 0.999 and rvol_val >= ...

# 改为：收盘价站上 20 日最高（排除盘中假突破）
today_close = df["close"].iloc[-1]
passed = today_close >= max_20d_high * 0.999 and rvol_val >= ...
```

**注意**：这会降低条件 A 触发频率，但提升信号质量。如果觉得太严格，也可以取折中：`today_high >= max_20d_high AND today_close >= max_20d_high * 0.995`。

**配置**：可以在 `screener.yaml` 的 `condition_a` 下加 `close_confirm_pct: 0.0`（0=禁用，设正值=收盘需在 20 日高点下方此比例内）。但最简单就是直接改代码，因为这是个策略定性决策。

**测试**：`test_screener.py` 中 `TestConditionA::test_breakout_with_volume_passes` 需要确认——如果合成数据构造的是「盘中突破收盘回落」的情景，现在应返回 False。

**改动量**：1-3 行

---

### FIX-12. RS 多时间框架加权 — P2

**文件**：`src/screener/indicators.py:74-110` + `src/screener/filters.py:168-173`

**方向**：当前 `rs_score` 只用 252 日。改为三分窗加权：

```python
def rs_score(...) -> float:
    """多时间框架加权 RS（252d×0.2 + 126d×0.3 + 63d×0.5）"""
    rs_long = _rs_single(symbol_close, spy_close, 252)  # 原函数体
    rs_med  = _rs_single(symbol_close, spy_close, 126)
    rs_short = _rs_single(symbol_close, spy_close, 63)
    return rs_long * 0.2 + rs_med * 0.3 + rs_short * 0.5
```

重构：把现有 `rs_score` 函数体提取为私有 `_rs_single(data, spy, lookback)`，然后公开 `rs_score` 调三次加权。

**配置**：权重可以在 `screener.yaml` 的 `trend` 段加，也可以先硬编码。

**注意**：`compute_all_indicators` 中 `rs_score` 作为指标返回，其他模块使用 `rs_score` 字段的地方不变（都是 float，语义一样）。

**测试**：`test_indicators.py` 中 `TestRSScore::test_outperforming_stock_high_score` 分数可能变化（从接近 100 变到略低），可能需要更新断言阈值。验证斜率方向不变（强势股仍 >80，弱势股仍 <20）。

**改动量**：~15 行（新增 `_rs_single` 函数 + 修改 `rs_score`）

---

### FIX-13. 条件 B 增加 SMA20 过滤 — P3

**文件**：`src/screener/filters.py:292-315` `_check_condition_b()`

**方向**：增加 `close > SMA20` 条件：

```python
# 当前
passed = slope_val > 0 and close_latest > sma50_latest

# 改为
close_above_sma20 = sma20_series is not None and close_latest > sma20_series.dropna().iloc[-1]
passed = slope_val > 0 and close_latest > sma50_latest and close_above_sma20
```

**注意**：`sma20_series` 在 `indicators` 中已有，直接取用即可。

**测试**：`TestConditionB::test_uptrend_above_sma50_passes` 可能需要修——如果合成数据 SMA20 > close 可能不成立。

**改动量**：3 行

---

### FIX-14. 连续 3 日跌破 SMA50 累计阈值 — P3

**文件**：`src/strategy/trend_follow.py:229-236` `_n_days_below()`

**方向**：从只检查「方向（低于）」改为检查「幅度（低于之和 >1%）」：

```python
def _n_days_below(close, sma, n):
    aligned = pd.concat([close, sma], axis=1).dropna()
    if len(aligned) < n:
        return False
    tail = aligned.iloc[-n:]
    below = tail.iloc[:, 0] < tail.iloc[:, 1]
    if not below.all():
        return False
    deviation_sum = ((tail.iloc[:, 1] - tail.iloc[:, 0]) / tail.iloc[:, 1]).sum()
    return deviation_sum >= 0.01  # 累计偏离 ≥1%
```

**测试**：`TestExit3DaysBelowSMA50::test_three_days_below` 用例可能因累计偏离不够而不触发，需要调整合成数据确保 `(SMA50 - close)/SMA50` 之和 ≥1%。

**改动量**：~8 行

---

## 批次 3：基础设施（低风险，渐进）

### FIX-15. `_get_live_prices` 用快照模式 — P3

**文件**：`src/runtime/pipeline.py:720-737`

**方向**：`ib.reqMktData(contract, "", False, False)` → `ib.reqMktData(contract, "", True, False)`（第三个参数 `snapshot=True`）。

**理由**：快照不建立流式连接，减少 IBKR 连接负载和限流风险。且快照在 paper frozen 模式下同样可用。

**改动量**：1 字符（`False` → `True`）

---

### FIX-16. `_refresh_active_bars` 断连时用 yfinance 兜底 — P3

**文件**：`src/runtime/pipeline.py:401-418`

**方向**：当前 IBKR 断连直接 return。改为断连时尝试 yfinance：

```python
async def _refresh_active_bars(self) -> None:
    symbols = self._active_symbols()
    if not symbols:
        return
    if self.state.connected and self.state.ib is not None:
        try:
            results = await fetch_daily_bars_batch(self.ib, symbols, self.settings.data)
            if results:
                await self.cache.store_bars_batch(results, "ibkr")
        except Exception as e:
            LOG.debug("IBKR 日线刷新失败，尝试 yfinance 兜底: %s", e)
    # yfinance 兜底
    missing = [s for s in symbols if not await self.cache.is_fresh(s, now_et().strftime("%Y-%m-%d"))]
    if missing:
        yf_results = await yf_fetch_batch(missing, self.settings.data.daily_bars_lookback_days)
        if yf_results:
            await self.cache.store_bars_batch(yf_results, "yfinance")
```

**注意**：`yf_fetch_batch` 已经在模块顶部引入（`from src.data.yfinance_fallback import fetch_daily_bars_batch as yf_fetch_batch`）。

**测试**：mock `fetch_daily_bars_batch` 抛异常，验证 `yf_fetch_batch` 被调用。mock `state.connected=False`，验证直接走 yfinance 路径。

**改动量**：~15 行

---

### FIX-17. `_ensure_connected` 已连接时跳过 `_resolve_account()` — P3

**文件**：`src/runtime/pipeline.py:232-236`

**方向**：`state.account_id` 已有时跳过 `_resolve_account()`：

```python
async def _ensure_connected(self) -> None:
    if self.conn_mgr.is_connected:
        self.state.connected = True
        if not self.state.account_id:  # ← 新增
            await self._resolve_account()
        return
    # ...重连逻辑不变...
```

**理由**：每 120 秒查询一次 `managedAccounts()` 是无意义 RPC。

**改动量**：3 个字符（多一个 if）

---

### FIX-18. SP500 缓存文件同次读两次 — P3

**文件**：`src/screener/universe.py:96-109`

**方向**：`_load_from_cache` 的返回值增加 `cache_date`：

```python
def _load_from_cache() -> tuple[list[str] | None, dict[str, str], str]:
    ...
    cache_date = data.get("date", "")
    return symbols, sector_map, cache_date
```

然后调用方在 `fetch_sp500_symbols` 中直接取 `cached, _, cache_date = _load_from_cache()`，删掉第二次读文件的代码块（第 101-106 行）。

**改动量**：~5 行

---

## 批次 4：待定（需用户确认）

### DEFER-01. 无板块间相关性检查 — P1
**方向**：引入相关系数矩阵，禁止高 beta 行业仓位超过 max_positions × 0.5。或简单的：对 `Information Technology` 和 `Energy` 等行业乘以 0.7 容量系数。**复杂度高，建议深度设计后再改。**

### DEFER-02. Paper frozen 数据 yfinance 覆盖 — P1
**方向**：在 `_get_live_prices` 中增加 yfinance 实时数据作为 frozen IBKR 的覆盖。**paper 模式下可能有用，但不阻塞上线。**

### DEFER-03. ED T+3 分步退出 — P3
**方向**：T+2 减仓 50%，T+3 清仓剩余。需要改 `event_driven.py` 的 `check_exits` 逻辑和 `Position` 数据结构（加 `partially_exited: bool`）。**改动分散，建议单独一轮。**

---

## 实施顺序建议

```
   批次 1（Bug 修复）← 先做，逐个文件修改，风险低
   ├── FIX-01 → FIX-04 → FIX-02 → FIX-03
   ├── FIX-05 → FIX-06 → FIX-07 (顺手)
   └── FIX-08（后提交，依赖1-7的基线）
    
   批次 2（策略增强）← 做完1后，按顺序
   ├── FIX-10 ED LLM删除（最简单）
   ├── FIX-11 条件A确认（1行）
   ├── FIX-13 条件B加SMA20（1行）
   ├── FIX-12 RS多窗口（核心增强）
   ├── FIX-09 ATR止损（核心增强）
   └── FIX-14 3日跌破幅阈值
    
   批次 3（基础设施）← 随时可做
   ├── FIX-15 → FIX-17 → FIX-18
   └── FIX-16
    
   批次 4（待定）← 上线后
```

每批后执行 `python3 -m pytest tests/ -q` 确保 260+ passed。批次 2 中策略调整后，预期测试数可能下降（旧用例数据需要适配），此时应紧跟着调测试数据而非放弃测试。

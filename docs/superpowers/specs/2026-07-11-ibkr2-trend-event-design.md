# ibkr2 — 趋势追踪 + 事件驱动美股交易系统

## 概述

独立于现有 `us-ai-quant`（蓄势突破系统）的全新项目。基于 IBKR 单一券商，覆盖趋势追踪波段 + 财报脉冲事件驱动。

核心原则：
- **信号质量优先于信号数量**——重扫间隔 2 分钟而非 60 秒
- **不做新闻流扫描**——事件驱动只做固定的财报日历
- **风控独立于策略**——强制 R1-R8 门控，策略无权绕过
- **LLM 仅用于财报过滤**——不参与选股、评分、复盘

---

## 1. 持仓周期与策略协作

### 1.1 策略分工

| 策略 | 持仓周期 | 信号来源 | 仓位占比 |
|------|---------|---------|---------|
| 趋势追踪（TF） | 数天~数周 | 技术形态 + 量能确认 | ~80% |
| 事件驱动（ED） | 财报后1-3天 | 财报日 + 跳空 + LLM 方向确认 | ~20% |

### 1.2 不冲突的理由

- TF 进的票是"已经突破/趋势已确认"
- ED 进的票是"刚好发财报且跳空方向对了"
- 不存在同一只票同时触发两个策略入口——如果一个头寸同时满足条件，以"先触发的"为准，后触发的不做二次建仓

### 1.3 IBKR Paper 账号限制

- Paper 成交过于乐观 → 代码中固定加 0.2% 滑点模拟
- Paper 盘前数据不全 → 财报脉冲延迟到 09:30 开盘后 30 分钟执行
- 无真实市场深度 → 仓位按实盘 $5k 计算，不用 paper 的 $1M
- 需要勾选 US Securities 数据源后在 TWS 中订阅

---

## 2. 项目结构

```
../ibkr2/
├── src/
│   ├── main.py                     # 启动入口
│   ├── config/
│   │   ├── settings.py             # YAML 加载 + Pydantic 校验
│   │   └── loader.py               # 配置统一加载函数
│   ├── data/
│   │   ├── ibkr_data.py            # IBKR 日线+实时行情
│   │   ├── yfinance_fallback.py    # 兜底数据源
│   │   └── calendar.py             # 交易日历 + 财报日历
│   ├── screener/
│   │   ├── universe.py             # S&P 500 成分股获取
│   │   ├── filters.py              # 趋势追踪 3 条件 + 评分
│   │   ├── indicators.py           # 指标(SMA/ATR/RS/RVOL/斜率)
│   │   └── candidate_pool.py        # 候选池管理
│   ├── strategy/
│   │   ├── base.py                 # Strategy 抽象 + EntrySignal
│   │   ├── trend_follow.py         # 趋势追踪策略
│   │   └── event_driven.py         # 事件驱动策略
│   ├── risk/
│   │   └── manager.py              # R1-R8 风控
│   ├── llm/
│   │   ├── client.py               # 统一 LLM 接口
│   │   └── providers.py            # OpenAI/Claude/Gemini/DeepSeek
│   ├── order/
│   │   └── executor.py             # IBKR 订单执行
│   ├── runtime/
│   │   ├── pipeline.py             # 时序管线
│   │   ├── state.py                # 运行时状态
│   │   └── clock.py                # 时间工具（复用现有）
│   └── common/
│       ├── logger.py               # 日志配置
│       └── errors.py               # 错误类型
├── config/
│   ├── settings.yaml               # 运行时配置
│   ├── screener.yaml               # 筛选阈值
│   └── strategies.yaml             # 策略参数
├── docker/
│   ├── Dockerfile
│   └── docker-compose.yml
├── data/                           # SQLite 持久化
├── logs/                           # 运行日志
├── .env.example
├── requirements.txt
├── CLAUDE.md
└── README.md
```

---

## 3. 时序管线

| 时段 | 时间(ET) | 行为 | 循环间隔 |
|------|---------|------|---------|
| PRE_MARKET | 08:00-09:30 | 连接/扫描/财报检查/LLM | 一次性 |
| ACTIVE | 09:30-14:00 | 趋势评估/事件检查/风控 | 2分钟 |
| BASE_WINDOW | 14:00-15:45 | 限价趋势建仓/事件确认 | 5分钟 |
| POST_MARKET | 16:00+ | 持久化/缓存清理 | 一次性 |

### 3.1 PRE_MARKET 详细流程

1. 连接 IBKR Gateway（重试最多 5 次，间隔递增）
2. 刷新 S&P 500 成分股列表（Wikipedia，每日一次，SQLite 缓存当天）
3. 批量拉取全市场日线（365 天回看） + SPY 日线
4. 逐只股票运行趋势追踪信号扫描 → 候选池
5. 拉取当日财报日历（yfinance）
6. 对于发财报且在候选池中的股票 → 跑 LLM 判断
7. 计算当日仓位预算
8. 持久化候选池快照到 SQLite

### 3.2 ACTIVE 循环

```
每 2 分钟：
  1. revalidate 候选池（实时价格检查趋势是否延续）
     - 跌破 SMA50 → 从候选池移除
     - 当日涨幅 > 6% 且不是突破首日 → 移到观察列表（防追高）
  2. 趋势追踪.evaluate(candidate_pool) → EntrySignal 列表
     - 只评估"趋势已确认"的信号
  3. 事件驱动.evaluate(earnings_candidates) → EntrySignal 列表
     - 只评估"今日发财报且 LLM 确认方向"的信号
  4. 风控过滤 EntrySignal
     - R1(单笔2%) → R4(VIX) → R5(大盘斜率) → R3(持仓上限)
  5. 执行通过的 EntrySignal
     - 限价单，尝试 3 次后撤单
  6. 检查现有持仓退出条件
     - 止损/止盈/趋势结束(SMA50 下穿 SMA200)

每 30 分钟：全市场重扫（发现新出现的趋势票）
```

### 3.3 BASE_WINDOW

```
每 5 分钟：
  1. 趋势追踪：限价单建仓（午后波动消退，信号确认度高）
     - 回测 SMA20 支撑的票 → 限价稍高于 SMA20 挂单
  2. 事件驱动：最后一批入场确认
     - 14:00 后不再接受新的事件驱动入场
  3. 风控收盘前检查
     - 15:30 后不开新仓
```

---

## 4. 策略信号逻辑

### 4.1 趋势追踪入场（3 选 1）

```
条件 A: 价格突破 20 日高点 + 量能确认
  - 高: max(highs[-20:]) = 今日最高且 RVOL ≥ 1.2
  - 优先门槛: 60 分

条件 B: SMA50 趋势向上 + 价格在 SMA50 之上
  - SMA50 斜率(3 日 linear regression) > 0
  - Close > SMA50
  - 优先门槛: 40 分

条件 C: 回测 SMA20 支撑反弹
  - SMA20 > SMA50（短期均线在长期上方 = 趋势完好）
  - 最低价曾下触 SMA20（Low[-1] ≤ SMA20 × 1.005）
  - 收盘价 > SMA20（确认支撑有效）
  - 优先门槛: 50 分

最低通过门槛：任一条件达标且 RS 评分 ≥ 80
```

### 4.2 趋势追踪退出

```
止损:
  - 固定止损: 入场价的 -7%（R1 决定具体金额）
  - 移动止损: 价格创新高后止损上移到 SMA20

趋势结束退出:
  - SMA50 下穿 SMA200（死叉）→ 无条件退出
  - 价格跌破 SMA50 连续 3 日 → 退出
  - 价格跌破 SMA20 且 RVOL < 0.8（量价背离）→ 退出

止盈:
  - R 倍数止盈: 达到 3R（入场风险×3）后减仓 50%
  - 尾随止盈: 剩余 50% 用 SMA20 做尾随止损
```

### 4.3 事件驱动入场

```
触发条件：发财报且在当日财报日历上

时间窗：
  - 第 1 个交易日: 10:00-11:00（开盘后先给 30 分钟验证跳空不回补）
  - 第 2 个交易日: 10:00-11:00

入场条件（全部必须通过）：
  1. 开盘跳空方向明确：|开盘价 - 昨收| / 昨收 > 1%
  2. 从开盘起 30 分钟没有回补跳空缺口（06:30-09:59 观察期）
  3. LLM 判断结果与跳空方向一致（正→涨、负→跌）
  4. 趋势方向与跳空方向一致（如 SMA50 向上且跳空上涨 → 强确认）
  5. 如趋势方向与跳空方向相反 → 仓位减半、止损收紧至 4%

退出：
  - 固定 T+3 退出（无论盈亏，持有 3 个交易日），实盘发现 T+3 太短可调为 5-7 日
  - 期间如触发止损(-5%)则提前退出
```

### 4.4 事件驱动统计追踪

```python
# 记录每笔 LLM 判断与实际结果，累积统计
{
  "symbol": "AAPL",
  "earnings_date": "2026-07-15",
  "llm_judgment": "POSITIVE",
  "llm_provider": "openai",
  "price_day1": 235.0,
  "price_day3": 241.0,
  "profitable": True,
}
```

| 统计指标 | 用途 |
|---------|------|
| LLM 判断准确率 | 指导是否继续用 LLM，某 provider 准确率 < 50% 则回退到纯价格信号 |
| 各 provider 准确率对比 | 决定主 LLM 和备用 LLM 的分配 |
| 跳空幅度与后续收益的相关性 | 判断是否提高最小跳空要求(1%→1.5%) |

---

## 5. 风控设计 (R1-R8)

### 5.1 仓位分配流程

```
EXECUTION_PATH（所有 EntrySignal 必经）:
  1. R1: position_shares = min(总资金×2% / |入场价-止损价|, 剩余预算)
  2. R2: 当日已亏损 > 4%? → 拒绝所有新信号
  3. R3: 当前持仓 ≥ 5? → 队列等待（不拒绝，排队）
  4. R4: VIX > 30? → 拒绝; VIX > 40? → 强制减半现有持仓
  5. R5: SPY < 200SMA 且 SPY SMA50 向下? → 拒绝
  6. R6: 同行业已有 2 只? → 拒绝
  7. R7: 连续亏损 3 笔? → 仓位 ×0.75; 连续亏损 5 笔? → 仓位 ×0.5
     - 连续盈利 2 笔解除降仓
  8. R8: 周五 14:00 后? → 拒绝新仓
```

### 5.2 熔断恢复

```
- R2 熔断后: 次日自动恢复，不要求手动介入
- R4 高 VIX: 每 10 分钟检查一次，VIX 回落到阈值下方后恢复
- R7 降仓: 盈利 2 笔后自动恢复到正常仓位
- 断电/断网/断 API: 持仓不做任何操作，保持到重连
```

---

## 6. LLM 模块设计

```yaml
# config/settings.yaml
llm:
  provider: openai              # openai / claude / gemini / deepseek
  model: gpt-4o-mini
  api_key: ${LLM_API_KEY}
  fallback_provider: claude
  fallback_api_key: ${CLAUDE_API_KEY}
```

```python
# src/llm/client.py
class LLMClient:
    """统一LLM接口，4 家 provider 可配置切换"""

    providers = {
        "openai": OpenAIProvider,
        "claude": ClaudeProvider,
        "gemini": GeminiProvider,
        "deepseek": DeepSeekProvider,
    }

    async def judge_earnings_impact(
        self,
        symbol: str,
        headline: str,           # 财报标题
        summary: str,            # 财报摘要
        price_direction: str,    # "UP" / "DOWN"（跳空方向）
    ) -> str:
        """
        判断财报对股价方向的正/负/中性影响。

        输出: "POSITIVE" / "NEGATIVE" / "NEUTRAL"

        只做二分类偏中性分类——降低策略对 LLM 判断的依赖。
        """
```

### 6.1 各 Provider 配置

| Provider | 默认模型 | 环境变量 |
|----------|---------|---------|
| OpenAI | gpt-4o-mini | OPENAI_API_KEY |
| Claude | claude-sonnet-5 | CLAUDE_API_KEY |
| Gemini | gemini-2.0-flash | GEMINI_API_KEY |
| DeepSeek | deepseek-chat | DEEPSEEK_API_KEY |

### 6.2 LLM 使用范围限制

- **只做财报判断**：不参与选股、不写复盘、不做情绪打分
- **非必须**：LLM 不可用（超时/限流/KEY 失效）时，事件驱动回退到纯价格跳空信号
- **延迟容忍**：LLM 调用超时设为 5 秒，超过则跳过判断直接放行

---

## 7. Docker 部署

### 7.1 docker-compose.yml

```yaml
version: "3.8"
services:
  ibgateway:
    image: ghcr.io/unusualalpha/ib-gateway-docker:latest
    container_name: ibgateway
    ports:
      - "4002:4002"               # paper
    environment:
      - TZ=America/New_York
      - TRADING_MODE=paper
    volumes:
      - ./scripts:/home/ibuser/scripts
    restart: unless-stopped

  trader:
    build: .
    container_name: ibkr2-trader
    depends_on:
      - ibgateway
    env_file: .env
    volumes:
      - ./config:/app/config
      - ./data:/app/data
      - ./logs:/app/logs
    restart: unless-stopped
```

### 7.2 Dockerfile

```dockerfile
FROM python:3.11-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY src/ src/
CMD ["python", "-u", "src/main.py"]
```

### 7.3 .env.example

```
IBKR_HOST=ibgateway
IBKR_PORT=4002
IBKR_CLIENT_ID=10
IBKR_ACCOUNT_ID=

LLM_PROVIDER=openai
LLM_API_KEY=
LLM_MODEL=gpt-4o-mini

CLAUDE_API_KEY=
GEMINI_API_KEY=
DEEPSEEK_API_KEY=

TRADING_MODE=paper
```

---

## 8. 错误处理策略

| 场景 | 行为 |
|------|------|
| IBKR 断连 | 重试 5 次(5s/15s/30s/60s/120s)，失败后每 2 分钟尝试重连，持仓不变 |
| LLM 超时 | 跳过 LLM 判断，事件驱动回退到纯价格信号 |
| 订单失败(超时) | 撤单，标记为该标的当日不重试 |
| 数据不足(新上市) | 跳过，记录到日志 |
| 系统异常崩溃 | 状态已持久化到 SQLite，重启后从上次缓存恢复持仓和候选池 |

---

## 9. 不算在当前项目中的功能（明确排除）

- **多券商** → 仅 IBKR，后续可加但当前不做
- **日内均值回复** → 当前只做趋势波段 + 事件，不入场日内
- **新闻流扫描** → 不做新闻聚合器，只做固定财报日
- **实时 tick 流** → 不需要毫秒级响应，2 分钟循环够用
- **回测框架** → 不内置回测引擎，跑 paper 几个月本身就是回测
- **Web UI/通知** → 不开发前置界面，日志够用就算

---

## 10. 开发顺序

| 阶段 | 内容 | 预计 |
|------|------|------|
| Phase 1 | 项目骨架 + IBKR 连接 + 数据拉取 + 日线缓存 | 1-2 天 |
| Phase 2 | 全市场扫描 + 趋势追踪 3 条件 + 候选池 | 1-2 天 |
| Phase 3 | 风控 R1-R8 + 订单执行 | 1 天 |
| Phase 4 | 时序管线 + 趋势追踪入场/退出 | 2 天 |
| Phase 5 | 财报日历 + 事件驱动 + LLM 模块 | 2 天 |
| Phase 6 | Docker 化 + 日志 + .env + 部署检查 | 1 天 |

# ibkr2 — 趋势追踪 + 事件驱动美股交易系统

基于 IBKR 的量化交易系统，覆盖**趋势追踪波段** + **财报脉冲事件驱动**两大策略。

## 架构

- **Python 3.11+** + asyncio 异步架构
- **ib_async** — IBKR API 连接
- **Pydantic** + YAML 配置体系
- **SQLite** 日线数据缓存
- **yfinance** 兜底数据源
- **Docker** 容器化部署

## 快速开始

### 方式一：Docker 部署（推荐）

合并式单容器：IB Gateway + IBC + TOTP 自动登录 + 交易应用打包在一个镜像里，
无需手动开 Gateway，容器起来即自动登录并交易。

```bash
# 1. 配置
cp .env.example .env
# 编辑 .env，至少填写：
#   IBKR_USER / IBKR_PASS      IBKR 登录用户名密码
#   IBKR_ACCOUNT               交易账号 ID（一个用户多账号时必填，如 U1234567）
#   TWS_TOTP_SECRET            TOTP 密钥（见下方「TOTP 自动登录」）
#   TELEGRAM_BOT_TOKEN/CHAT_ID 可选，交易/风控通知
#   OPENAI_API_KEY 等          可选，LLM 财报判断

# 2. 构建镜像（国内用 china 走 aliyun 镜像源加速）
./docker/run.sh build      # 或：./docker/run.sh china

# 3. 启动 & 看日志
./docker/run.sh start
./docker/run.sh logs       # 交易应用日志
tail -f logs/ibgateway-console.log   # Gateway 登录日志

# 其他：stop / restart / reset（无缓存重建）
./docker/run.sh help
```

**TOTP 自动登录**：在 IBKR 官网启用「IB Key / Mobile Authenticator」时，会给出一个
Base32 种子密钥，填入 `TWS_TOTP_SECRET` 即可免人工二次验证。凭据 + TOTP 齐全时
容器全自动登录 Gateway。

### 方式二：本地运行（需自备 Gateway）

```bash
python3.11 -m venv venv && source venv/bin/activate
pip install -r requirements.txt
cp .env.example .env        # 填入连接信息
# 自行启动 TWS / IB Gateway，确保 API 端口 4002(paper) 可用
python src/main.py
```

未配置 LLM key 时，事件驱动自动回退纯价格信号；未配置 Telegram 时静默跳过通知。

## 项目结构

```
ibkr2/
├── src/
│   ├── main.py                 # 启动入口
│   ├── config/                 # 配置体系 (Pydantic + YAML)
│   ├── data/                   # 数据层 (IBKR + yfinance + 缓存)
│   ├── screener/               # 筛选 (宇宙 + 指标)
│   ├── strategy/               # 策略 (趋势追踪 + 事件驱动)
│   ├── risk/                   # 风控 (R1-R8)
│   ├── llm/                    # LLM 财报判断 (4 家 provider)
│   ├── order/                  # 下单执行
│   ├── notify/                 # Telegram 通知
│   ├── runtime/                # 运行时 (时钟 + 状态 + 时序管线)
│   └── common/                 # 通用 (日志 + 异常 + asyncio 工具)
├── config/                     # YAML 配置文件
├── docker/                     # Docker 部署
├── data/                       # SQLite 缓存 + 持仓/候选池/统计快照
└── logs/                       # 运行日志
```

## 开发阶段

| 阶段 | 内容 | 状态 |
|------|------|------|
| Phase 1 | 项目骨架 + IBKR连接 + 数据拉取 + 日线缓存 | ✅ 完成 |
| Phase 2 | 全市场扫描 + 趋势追踪3条件 + 候选池 | ✅ 完成 |
| Phase 3 | 风控 R1-R8 + 订单执行 | ✅ 完成 |
| Phase 4 | 时序管线 + 趋势追踪入场/退出 | ✅ 完成 |
| Phase 5 | 财报日历 + 事件驱动 + LLM 模块 | ✅ 完成 |
| Phase 6 | Docker 化 + 日志 + 部署检查 | ✅ 完成 |

## 策略概览

### 趋势追踪 (TF) ~80% 仓位

- **条件 A**: 价格突破 20 日高点 + 量能确认 (RVOL ≥ 1.2)
- **条件 B**: SMA50 趋势向上 + 价格在 SMA50 之上
- **条件 C**: 回测 SMA20 支撑反弹
- 持仓周期: 数天~数周

### 事件驱动 (ED) ~20% 仓位

- 财报日 + 跳空 + LLM 方向确认
- 持仓周期: 财报后 1-3 天

## 风控

强制 R1-R8 门控，策略无权绕过：
- R1: 单笔最大 2% 风险
- R2: 日亏损熔断 4%
- R3: 最大持仓 5 只
- R4: VIX 熔断
- R5: 大盘趋势过滤
- R6: 行业集中度
- R7: 连续亏损降仓
- R8: 周五收盘前不开新仓

## Telegram 通知与命令

配置 `TELEGRAM_BOT_TOKEN` + `TELEGRAM_CHAT_ID` 后启用：

**事件推送**：启动摘要（账户净值/持仓/PDT/风控状态）、建仓/平仓/减仓、熔断/减半、断连重连。

**命令**（仅接受来自 `TELEGRAM_CHAT_ID` 的消息）：
- `/status`、`/positions` — 账户 + 持仓 + 风控摘要
- `/pause`、`/resume` — 暂停/恢复开新仓（退出与风控照常运行）
- `/flatten` — 市价平掉所有持仓
- `/close SYMBOL` — 平掉单只持仓
- `/help` — 命令列表

安全：不提供主动下单命令；未配置 `TELEGRAM_CHAT_ID` 时命令监听拒绝启动。

## 交易排除名单

在 `config/screener.yaml` 的 `excluded_symbols` 配置定投 ETF 等长期持有标的，
这些标的**不参与任何交易**：不选股、不入场、不平仓、不被 `/flatten` 动到。

```yaml
excluded_symbols:
  - SPY
  - QQQ
  - QQQM
  - VOO
```

注意：`SPY` 即使列入排除名单，仍照常用作 RS 评分与大盘过滤(R5)的**基准数据**——
排除只影响"交易"，不影响"作基准"。

## 持仓接管

启动与每日盘前，系统会把账户里**未被系统管理的常规持仓**（例如你手动买入的股票）
自动接管为 `ADOPTED` 持仓，按 **当前价 -7% 止损** 纳入退出管理（止损/死叉/移动止损）。

- 排除名单里的 ETF（如 QQQM）**不接管**、不交易。
- 已被系统管理的持仓不会被覆盖（保留原止损/策略元数据）。
- 开关：`config/settings.yaml` 的 `risk.adopt_untracked_positions`（默认 `true`），
  止损比例 `risk.adopt_stop_loss_pct`（默认 `0.07`）。

`/status` 摘要中，账户实际持仓与系统管理持仓（含 `[ADOPTED]`）分开展示。

## License

Private

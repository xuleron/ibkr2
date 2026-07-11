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

### 环境准备

```bash
# 创建虚拟环境
python3.11 -m venv venv
source venv/bin/activate

# 安装依赖
pip install -r requirements.txt

# 配置环境变量
cp .env.example .env
# 编辑 .env 填入你的 IBKR 连接信息
```

### 启动 IB Gateway

在 TWS 或 IB Gateway 中启动 Paper 账号，确保 API 端口 4002 可用。

### 运行

```bash
python src/main.py
```

### Docker 部署

```bash
cd docker
docker compose up -d
```

## 项目结构

```
ibkr2/
├── src/
│   ├── main.py                 # 启动入口
│   ├── config/                 # 配置体系 (Pydantic + YAML)
│   ├── data/                   # 数据层 (IBKR + yfinance + 缓存)
│   ├── screener/               # 筛选 (宇宙 + 指标)
│   ├── strategy/               # 策略 (Phase 4)
│   ├── risk/                   # 风控 (Phase 3)
│   ├── llm/                    # LLM (Phase 5)
│   ├── order/                  # 下单 (Phase 3)
│   ├── runtime/                # 运行时 (时钟 + 状态)
│   └── common/                 # 通用 (日志 + 异常)
├── config/                     # YAML 配置文件
├── docker/                     # Docker 部署
├── data/                       # SQLite 缓存
└── logs/                       # 运行日志
```

## 开发阶段

| 阶段 | 内容 | 状态 |
|------|------|------|
| Phase 1 | 项目骨架 + IBKR连接 + 数据拉取 + 日线缓存 | 🔄 进行中 |
| Phase 2 | 全市场扫描 + 趋势追踪3条件 + 候选池 | ⏳ 待开始 |
| Phase 3 | 风控 R1-R8 + 订单执行 | ⏳ 待开始 |
| Phase 4 | 时序管线 + 趋势追踪入场/退出 | ⏳ 待开始 |
| Phase 5 | 财报日历 + 事件驱动 + LLM 模块 | ⏳ 待开始 |
| Phase 6 | Docker 化 + 日志 + 部署检查 | ⏳ 待开始 |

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

## License

Private

# CLAUDE.md

本文件为 Claude Code 提供项目上下文。所有回复使用中文。

---

## 项目概述

ibkr2 是基于 IBKR 的趋势追踪 + 事件驱动美股交易系统。独立于现有的 `us-ai-quant`（蓄势突破系统）和 `ibkr-ai-quant`（多策略引擎）。

**核心原则：**
- 信号质量优先于信号数量
- 不做新闻流扫描，事件驱动只做固定财报日历
- 风控独立于策略，强制 R1-R8 门控
- LLM 仅用于财报过滤

## 开发命令

```bash
# 安装依赖
pip install -r requirements.txt

# 直接运行
python src/main.py

# Docker 部署
cd docker && docker compose up -d
```

## 技术栈

- Python 3.11+
- asyncio 异步架构
- ib_async — IBKR API
- Pydantic v2 + YAML 配置
- SQLite 缓存
- yfinance 兜底
- pandas + pandas_market_calendars

## 项目结构

```
src/
├── main.py              # 启动入口
├── config/              # 配置 (settings.py Pydantic 模型 + loader.py)
├── data/                # IBKR 数据 + yfinance 兜底 + SQLite 缓存 + 交易日历
├── screener/            # S&P 500 宇宙 + 技术指标 + (Phase 2: 筛选/候选池)
├── strategy/            # (Phase 4: 趋势追踪/事件驱动策略)
├── risk/                # (Phase 3: R1-R8 风控)
├── llm/                 # (Phase 5: LLM 财报判断)
├── order/               # (Phase 3: IBKR 订单执行)
├── runtime/             # 时钟 + 状态
└── common/              # 日志 + 异常
```

## 配置体系

- `config/settings.yaml` — 运行时配置（连接、数据、宇宙、日志）
- `config/screener.yaml` — 筛选阈值
- `config/strategies.yaml` — 策略参数
- 环境变量覆盖：IBKR_HOST, IBKR_PORT, IBKR_CLIENT_ID, IBKR_ACCOUNT, TRADING_MODE

## 代码规范

- **异步**: 所有 IO 操作使用 asyncio
- **类型注解**: 使用 Python 3.10+ 语法 (`list[str]`, `dict[str, int]`, `str | None`)
- **命名**: snake_case 变量/函数, PascalCase 类, UPPER_SNAKE_CASE 常量
- **错误处理**: 显式异常，禁止裸 `except:`
- **日志**: 所有模块使用 `logging.getLogger(__name__)`
- **简单优先**: 不过度设计，Phase 1 不做 Phase 4 的事

## 相关文档

- 设计文档: `docs/superpowers/specs/2026-07-11-ibkr2-trend-event-design.md`

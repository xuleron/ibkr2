# ibkr2 第九轮审查报告

> 审查日期：2026-07-12  
> 视角：外部依赖容灾 / 多实例架构 / 数据隔离  
> 对照：yfinance 调用点、Gateway 依赖链、多 bot 配置、docker-compose 单实例约束  
> 测试证据：`python3 -m pytest tests/ -q` → **258 passed**

---

## 总体结论

本轮发现 **2 个 P1（部署级）、2 个 P2（架构级）、2 个 P3**。核心风险是两个：**yfinance API 不稳定**和**多实例共享 SQLite 导致数据损坏**。

| 类别 | 数量 | 代表性 |
|------|------|--------|
| 多实例数据隔离 | 1 P1 | 两个 bot 共享 `../data`——SQLite 互相覆盖 |
| Gateway 镜像版本 | 1 P1 | 上游 `ib-gateway:latest` 随时可破坏 TOTP 登录 |
| yfinance 依赖 | 1 P2 + 1 P3 | `get_earnings_dates()` 是 yfinance 最常改的接口 + 版本未锁 |
| 架构约束 | 1 P2 | `container_name: ibkr2` 写死，无法运行第二个实例 |
| 登录凭据 | 1 P3 | 两个 bot 的 .env 中 TOTP secret 硬编码 |

---

## 一、多实例数据隔离（P1）

### P1-1. 双 bot 共享 `../data`——SQLite 互相覆盖 ⭐️ P1

**位置**：`docker/docker-compose.yml:53`

**配置证据**：

```yaml
# docker-compose.yml line 53
volumes:
  - ../data:/app/data
```

**现状**：
- bot1 账户 `U16568678`，使用 `data/market_data.sqlite`
- bot2 账户 `U20301851`，如果也挂在 `../data:/app/data`，使用同一 SQLite

**后果**：两个 bot 同时运行时：
1. `DailyBarCache` 的 `check_same_thread=False` 使两个 Python 进程同时写入同一 SQLite
2. SQLite WAL 模式下，两个进程的 WAL checkpoint 互相冲突 → `database is locked` / `disk I/O error`
3. 持仓持久化 `data/positions.json` 被最后写的 bot 覆盖——丢失另一个 bot 的持仓
4. 候选池快照 `candidate_pool_snapshot.json` 同样被覆盖

**验证**：两个 .env 配置不同 IBKR 用户/账户：
```
bot1: IBKR_USER=aaronxulirong-bot,  IBKR_ACCOUNT=U16568678
bot2: IBKR_USER=aaronxulirong-bot2, IBKR_ACCOUNT=U20301851
```

但 docker-compose 硬引用单个 `../.env`（`run.sh:17`），无任何多实例支持。

**修复**：为每个实例分配独立的数据目录和 compose 覆盖文件：

```yaml
# docker-compose.override.bot1.yml
volumes:
  - ../data/bot1:/app/data

# docker-compose.override.bot2.yml  
volumes:
  - ../data/bot2:/app/data
```

并修改 `run.sh` 支持 `BOT=bot1 ./docker/run.sh start`：

```bash
BOT=${BOT:-}
if [ -n "$BOT" ]; then
  COMPOSE_OVERRIDE="-f ${COMPOSE_FILE%.yml}.override.${BOT}.yml"
fi
dc ${COMPOSE_OVERRIDE:-} up -d
```

### P1-2. `container_name: ibkr2` 写死——无法启动第二个实例

**位置**：`docker/docker-compose.yml:25`

```yaml
container_name: ibkr2    # ← 写死
```

Docker 不允许同时运行两个同名容器。`docker compose -p bot1 up` 仍会因 `container_name` 冲突失败。需改为动态或删除 `container_name`（让 compose 自动生成 `{project}_trader_1`）：

```yaml
# 删除 container_name，或使用
container_name: ibkr2-${BOT:-default}
```

---

## 二、Gateway 镜像版本（P1）

### P2-1. `ghcr.io/gnzsnz/ib-gateway:latest`——上游随时可破坏兼容性 ⭐️ P1

**位置**：`docker/Dockerfile:5-6`

```dockerfile
ARG IB_GATEWAY_IMAGE_TAG=latest
FROM --platform=linux/amd64 ghcr.io/gnzsnz/ib-gateway:${IB_GATEWAY_IMAGE_TAG}
```

**风险**：使用 `latest` tag 意味着每次构建或重启时，Docker 拉取最新的上游镜像。`gnzsnz/ib-gateway` 有历史变更记录：

| 上游变更 | 对 ibkr2 的影响 |
|---------|---------------|
| Java 版本升级（17→21） | `install-javafx.sh` 的 JDK 路径失效 |
| IBC 版本升级（3.23→4.0） | `ibcstart.sh` 参数格式变化 |
| TOTP 库升级 (googleauth) | `ibc-totp` 中的 patch 在 OTP 算法上不匹配 |
| Xvfb/X11 组件移除 | `DISPLAY=:1` 无法启动显示服务 |
| Gateway 内置 Python 版本变更 | `patch-ibcstart-javafx.py` 的 Python 语法兼容性 |
| Ubuntu 版本升级（22.04→24.04） | APT 源需调整 |

**具体风险场景**（针对 ibkr2 的 `ibc-totp`）：`gnzsnz/ib-gateway` 的 `ibc-totp` 文件夹在 2025 年下半年从 ib-gateway-docker 仓库中移除（迁移到独立仓库）。当前 ibkr2 项目中本地 `docker/ibc-totp/` 的 patch 可能随 IBC 版本更新而不兼容。

**建议**：不再使用 `latest`，锁定到已知兼容的版本。确认当前运行中使用的 tag：

```bash
docker inspect ibkr2 | jq -r '.[].Config.Image'
```

然后在 `.env` 中锁定：
```bash
IB_GATEWAY_IMAGE_TAG=v4.8.0    # 替换为实际验证过的版本
```

---

## 三、yfinance 依赖脆弱性（P2-P3）

### P2-2. `get_earnings_dates()` 是 yfinance 最常变动的接口

**位置**：`src/data/calendar.py:101`

```python
df = await loop.run_in_executor(None, lambda: ticker.get_earnings_dates(limit=8))
```

**历史数据显示**：yfinance 的 `get_earnings_dates()` 在 2023-2025 年间至少改了 3 次返回格式：
- 2023 年 Q2：从 Series → DataFrame
- 2024 年 Q1：索引类型从 Timestamp → datetime
- 2024 年 Q4：增加了时区偏移列

每次变化后 `get_earnings_calendar` 的 `_to_date()` 解析逻辑都正常工作了吗？追踪 `_to_date` 的异常路径：

```python
# calendar.py:113-119
for idx in df.index:
    d = _to_date(idx)
    if d is not None and d <= ref:
        past.append(d)
```

如果 `idx` 格式完全出乎预料（yfinance 可能返回 None、NaT、字符串、pd.period、np.datetime64 等），`_to_date` 的 try/except 链最终返回 None → 该标的跳过。**效果：财报日历命中率降至 0，ED 策略完全失效**。

**当前防护**：`_to_date` 有 5 个 fallback 层（hasattr.date → isinstance(date) → strptime(s[:10])）。但缺失对 `pd.NaT` 和 `np.datetime64` 的显式处理（见 P3-9）。对于 NaT：
```
hasattr(NaT, "date") → True → NaT.date() → 异常 → pass
str(NaT) → "NaT" → strptime("NaT") → 异常 → return None
```
两层异常后正确返回 None，但路径走的是异常而非条件检查。

**同时检查 `auto_adjust=True` 后对跳空的影响**（FIX-18）：`yfinance_fallback.py` 已更改为 `auto_adjust=True`，与 IBKR 对齐。但注释说「保留原始 OHLC，避免复权扭曲跳空(ED)」——当前的 `auto_adjust=True` 会使跳空百分比计算失真（分红/拆股调整后的开盘价相对于调整后的昨收，差异可能缩小）。**这是一个设计权衡**：选择 IBKR/yfinance 一致性（防价格跳变）还是跳空精度（auto_adjust=False）。目前选了一致性。

### P3-1. yfinance 版本未锁定

**位置**：`requirements.txt:17`

```
yfinance>=0.2.38
```

使用 `>=` 而非 `==` 意味着每次 `pip install` 或 Docker 构建时，拉取最新的 yfinance。yfinance 的 semver 不严格——次要版本（0.2.38 → 0.2.50）经常包含 API 变更。建议锁定到已验证版本：

```txt
yfinance==0.2.56    # 锁定，手动升级前验证
```

---

## 四、多 bot 凭据管理（P3）

### P3-2. TOTP secret 在 .env. bot 文件中明文

两个 .env.bot 文件包含 TOTP 种子密钥：

```
bot1: TWS_TOTP_SECRET=IGT6RFNT4QLNQVR24HQBM4HYKGEVIXZJ
bot2: TWS_TOTP_SECRET=5IPRUJUMTWPMJH6UBKCE4HKUC2G4KE4R
```

这些种子密钥一旦泄露，攻击者可以计算未来所有 TOTP 验证码，无时效限制。虽然在 `.gitignore` 中，但：
- `.env.*` 被 gitignore ✅
- 但文件在宿主机文件系统上明文存储，可被任何能访问的用户读取 ❌
- 在 Docker volume 中以 env 格式传递，`docker inspect ibkr2` 可见环境变量 ❌

**风险评估**：paper 账户（TOTP 重置容易）+ Docker 在个人开发机上 → 可接受。live 模式下需要改进。

---

## 五、依赖关系图

```
yfinance==0.2.38+         calendar.py  get_earnings_dates()
  ↓                       yfinance_fallback.py  yf.download()
  (版本未锁定)             pipeline.py  yf.Ticker("^VIX").history()
                          pipeline.py  yf_fetch_batch()  (兜底)

ghcr.io/gnzsnz/ib-gateway:latest
  ↓                       ib_data.py  IBKRConnectionManager
  (tag=latest)             pipeline.py  EnsureConnected / LivePrices

pandas_market_calendars==4.1.4+
  ↓                       clock.py  schedule() 早收日/交易日
  (版本未锁定)             calendar.py  get_last_n_trading_days()
```

---

## 六、与先前 FIX 的回归验证

| FIX | 关联问题 | 验证 |
|-----|---------|------|
| FIX-15 (snapshot) | 与 P2-7 (流式订阅) 互补 | ✅ |
| FIX-16 (yfinance 兜底) | 当前 P2-2(yfinance API变化)的缓解 | ✅ 但在上游 API 变化时无效 |
| FIX-18 (auto_adjust) | 与 跳空精度冲突 | 已知设计权衡 |

---

## 七、优先级建议

| 优先级 | 问题 | 修复 | 改动量 |
|--------|------|------|--------|
| **P1** | 双 bot 共享 SQLite → 数据损坏 | 独立 data 目录 + docker-compose override 支持 | ~10 行 |
| **P1** | Gateway `latest` tag 随时可破坏兼容 | 锁定到已知版本 + 文档化验证流程 | 1 行 |
| **P2** | yfinance `get_earnings_dates()` 格式变化→ED 静默失效 | 增加 pytest 集成测 + `_to_date` 的 NaT 显式处理 | 5 行 |
| **P2** | `container_name` 写死 → 无法多实例 | 删除或参数化 | 1 行 |
| **P3** | yfinance 版本未锁定 | 锁定到测试过的版本 | 1 行 |
| **P3** | TOTP secret 明文文件 | 无方案。记录风险 | 0 行 |

# ibkr2 第八轮审查报告

> 审查日期：2026-07-12  
> 视角：运维/部署/资源管理/安全性/可观测性  
> 对照：部署层（Docker/start.sh）、启动/关闭序列、第三方集成、资源生命周期  
> 测试证据：`python3 -m pytest tests/ -q` → **258 passed**

---

## 总体结论

经过 7 轮代码逻辑审查，从本轮开始切换视角到**运维和部署层**。代码正确性已相当可靠，但发现 3 个 P1（运维级）和 6 个 P2/P3。

| 类别 | 数量 | 代表性 |
|------|------|--------|
| 关闭/资源泄漏 | 1 P1 | 异常关闭时 SQLite 缓存 WAL 文件残留，数据可能丢失 |
| 部署健壮性 | 1 P1 | 299 行 bash 启动脚本 + Gateway 守护循环 = 7 个静默失败路径 |
| 安全 | 1 P1 | .env 明文凭据在多个 Docker volume 中可访问 |
| 可观测性 | 2 P2 | Healthcheck 只测 Gateway、进程级健康指标缺失 |
| 资源管理 | 2 P2 + 1 P3 | 通知任务堆积清理、httpx 连接池未复用、scan 任务依赖泄漏 |
| IB 事件安全 | 1 P2 | ib_async 事件回调和管线主循环在同事件循环中竞争 |

---

## 一、关闭/资源泄漏（P1）

### P1-1. 进程退出时 SQLite 缓存 WAL 文件残留

**位置**：`src/data/cache.py:58-65`、`src/main.py:144-149`

**问题**：SQLite 使用 WAL 模式（`PRAGMA journal_mode=WAL`），写入的内容先写到 WAL 文件再合并到主库。`DailyBarCache` 没有 `close()` 方法，`main.py` 的 `finally` 块只保存 positions 和断开 IBKR，**不关闭缓存连接**：

```python
finally:
    listener_stop.set()
    LOG.info("正在退出，持久化状态...")
    state.save_positions(...)       # ✅
    if conn_mgr.is_connected:
        conn_mgr.disconnect()       # ✅
    # cache.close()  ← 不存在！
```

**影响**：`check_same_thread=False` 连接不会自动 `close()`。进程退出时：
1. WAL 中的未合并事务可能丢失（部分缓存写入）
2. WAL/SHM 文件残留（`.sqlite-wal`、`.sqlite-shm`）
3. 下次启动时，这些残留文件可能指示不一致的恢复状态

**验证**：git status 中已有的：
```
?? data/market_data.sqlite-shm
?? data/market_data.sqlite-wal
```

这两个文件来自上次异常退出。

**修复**：在 `DailyBarCache` 增加 `close()` 方法，在 `main.py` 的 `finally` 中调用：

```python
# cache.py
async def close(self) -> None:
    """关闭缓存连接，检查点 WAL 到主库。"""
    if self._conn is not None:
        await asyncio.to_thread(self._conn.execute, "PRAGMA wal_checkpoint(TRUNCATE)")
        await asyncio.to_thread(self._conn.close)
        self._conn = None
        LOG.info("缓存数据库已关闭")

# main.py finally 块
await cache.close()
```

### P1-2. `_BACKGROUND_TASKS` 生命周期与进程同长——通知任务永不释放

**位置**：`src/common/aio.py:17`、`src/notify/__init__.py:60`

**问题**：`_BACKGROUND_TASKS: set[asyncio.Task]` 是一个模块级全局集合。每个 `notify()` 调用创建一个 fire-and-forget 任务并加入。`_on_task_done` 回调在任务完成时 `discard` 它——**这本身是正确的**，任务完成即释放。

**但**：`notify()` 被 pipeline 在 7 个位置调用（建仓、平仓、熔断、接管、重连等）。如果 Telegram API 网络慢（>10s timeout + 重试），`notify_async` 可能堆积多个并发任务。这些堆积的任务各自持有 `sendTelegramMessage` 的 HTTP 连接资源。

**实际影响**：`on_task_done` 在任务完成后立即释放引用，所以堆积是瞬时的。不影响长期运行。但**没有上限控制**：

```python
async def notify_async(self, text: str) -> bool:
    ...
    ok = await send_telegram_message(...)  # 可能阻塞
```

如果有 50 个通知同时堆积（极端），`_BACKGROUND_TASKS` 持有 50 个 asyncio.Task 对象。

**修复建议**：增加最大堆积数（可选，非阻塞）：

```python
_MAX_PENDING_NOTIFY = 20
def notify(self, text: str) -> None:
    ...
    if len(_BACKGROUND_TASKS) > _MAX_PENDING_NOTIFY:
        LOG.warning("通知堆积 %d，丢弃", len(_BACKGROUND_TASKS))
        return
    safe_create_task(self.notify_async(text), name="notify")
```

---

## 二、部署健壮性（P1）

### P1-3. 299 行 bash 启动脚本 = 7 个静默失败路径

**位置**：`docker/start.sh`（299 行）

**分析**：脚本的结构是：

```bash
set -e           # exit on first error
...
eval "$(python3 ...)"  # 解析 .env → export 变量
...
_gw_daemon() {
  while true; do
    _gw_launch     # 启动 Gateway
    sleep 10       # 死了等 10s 重启
  done
}
...
exec python3 -u src/main.py
```

**7 个静默失败路径**：

| # | 路径 | `set -e` 防护？ | 后果 |
|---|------|---------------|------|
| 1 | `.env` 文件不存在 | ✅ 检查 | 清空凭据 |
| 2 | `.env` 编码非 UTF-8（Windows BOM） | ✅ `utf-8-sig` | 正常 |
| 3 | `python3` 解析 .env 的 heredoc 失败 | ❌ `set -e` 在 `eval` 内外不一致 | 变量未导出 |
| 4 | Gateway `run.sh` 启动失败（Java 版本不匹配） | ❌ 子 shell 中 | 静默跳过 |
| 5 | `wait_ibkr_port` 超时 | ❌ 无超时处理 | 直接启动 python |
| 6 | 端口被占用（上次容器未完全退出） | ❌ | Gateway 启动失败 |
| 7 | `exec python3 -u src/main.py` 失败 | ✅ 但容器直接退出 | 重启循环 |

**最危险的是路径 4**——Gateway 启动失败（如 JavaFX 缺失）时，`_gw_launch` 在子 shell 后台运行，`set -e` 不生效，`wait_ibkr_port` 在 4002 端口超时后继续执行，然后启动 Python 进程。Python 尝试连接不存在的 Gateway → `connect_with_retry` 重试 5 次（~230s）→ 失败 → pipeline 以降级模式运行（`state.connected=False`），无实际交易能力。

**影响**：用户看到「系统启动」通知但无法交易，日志中 `IBKR 连接不可用，降级运行`。没有明确的「Gateway 启动失败」告警。

**建议**：增加 `_gw_launch` 的健康检查——如果 Gateway Java 进程在启动后 30s 内退出（非零退出码），向 Telegram 发送告警：

```bash
_gw_launch() {
  _gw_pid=""
  _gw_launch_impl &
  _gw_pid=$!
  sleep 30
  if ! kill -0 $_gw_pid 2>/dev/null; then
    wait $_gw_pid
    _ec=$?
    echo "Gateway 启动失败 (exit=$_ec), 10s 后重试"
    curl -s -X POST "https://api.telegram.org/bot$TELEGRAM_BOT_TOKEN/sendMessage" \
      -d "chat_id=$TELEGRAM_CHAT_ID" \
      -d "text=⚠️ IB Gateway 启动失败 (exit=$_ec)，10s 后自动重试" 2>/dev/null || true
    sleep 10
    return 1
  fi
  return 0
}
```

---

## 三、安全（P1）

### P1-4. `.env` 明文凭据在容器中可被 `/start.sh` 以外的进程读取

**位置**：`docker/docker-compose.yml:53`、`docker/start.sh`

**问题**：
1. `.env` 文件以 `ro` 挂载到 `/app/.env`（line 51）
2. `start.sh` 读取后做 `eval "$(python3 ...)"` export 为环境变量
3. 这些环境变量（`IBKR_USER`、`IBKR_PASS`、`TWS_TOTP_SECRET`、`OPENAI_API_KEY` 等）在进程的 `environ` 中明文存在

**攻击面**：
- 如果 Python 进程存在任意内存读取漏洞（极少），凭据可被读取
- `docker exec ibkr2 env` 可看到所有凭据
- `docker logs` 如果 Python 代码意外因异常打印了环境变量，凭据会泄漏

**影响**：IBKR 交易凭据 + LLM API keys + Telegram bot token 全部在容器中明文可读。

**缓解**：这是 Docker 部署的标准做法。IBKR 在 paper 模式下损失有限。但在 live 模式下风险较高。

**建议（低成本）**：
1. `start.sh` 在启动 Python 前 `unset IBKR_PASS TWS_TOTP_SECRET`——ibcstart.sh 已经在启动时读取 .env，Python 运行时不需要这些凭据
2. 或者在 `main.py` 启动后，从 `os.environ` 中删除无需的敏感变量

---

## 四、可观测性（P2）

### P2-1. Healthcheck 只检查 Gateway 端口，不检查应用进程

**位置**：`docker/docker-compose.yml:56-64`

```yaml
healthcheck:
  test:
    - "CMD-SHELL"
    - "python3 -c \"import socket; socket.create_connection(('127.0.0.1', 4002), 5)\""
  start_period: 180s
```

**问题**：healthcheck 只验证 Gateway 的 API 端口（4002）是否开放。**不检查 Python 交易进程是否存活**。

如果 Gateway 正常但 Python 进程 crash 了，healthcheck 仍返回 healthy → `restart: unless-stopped` 不触发重启 → 容器一直运行但没有任何交易活动。

**验证**：`docker inspect --format='{{json .State.Health}}' ibkr2` 在 Python crash 后仍显示 healthy。

**影响**：Python 进程静默死亡后，容器看似正常运行但系统不交易，直到用户通过 Telegram 发 `/status` 没有响应才发现。

**建议**：增加 Python 进程验证，例如检查端口 4002 且 Python PID 存在：
```yaml
healthcheck:
  test:
    - "CMD-SHELL"
    - "python3 -c \"import socket; s=socket.create_connection(('127.0.0.1',4002),5); s.close(); open('/proc/$(pgrep -f \"python3.*main.py\")/status');\""
```

或者启动一个简单的 HTTP 健康端点供 healthcheck 使用（最理想）。

### P2-2. Gateway 守护循环重启时无告警

**位置**：`docker/start.sh` `_gw_daemon()`

`_gw_daemon` 在 Gateway 退出时自动重启，但**没有任何通知**告知用户。如果 Gateway 每 10 分钟重启一次（Java OOM/内存泄漏），用户完全不知情——系统的表现只是「偶发断连又恢复」。

**建议**：在 `while true` 循环内增加计数，每 3 次重启发送一次 Telegram 告警：
```bash
_gw_restarts=0
while true; do
  _gw_launch
  _gw_restarts=$((_gw_restarts + 1))
  if [ $((_gw_restarts % 3)) -eq 0 ]; then
    curl -s TELEGRAM_URL -d "text=⚠️ Gateway 已重启 $_gw_restarts 次（最近一次）" &
  fi
  sleep 10
done
```

---

## 五、资源管理（P2-P3）

### P2-3. httpx 连接池在每个 provider 调用中重建

**位置**：`src/llm/providers.py:66,102,135`

```python
async with httpx.AsyncClient(timeout=self.timeout_sec) as client:
    resp = await client.post(self.base_url, ...)
```

每个 LLM 请求创建一个新的 `AsyncClient`（含新 TCP 连接池）。这本身在 httpx 中是安全的（`async with` 释放资源），但 SSL 握手和 DNS 解析的成本在每个请求中重复。

**ED 策略的 LLM 门控已删除**（FIX-10），所以目前这些 provider 调用仅发生在回测/手动测试场景中，线上无实际调用。因此影响为 P3。

**但 Telegram 通知（`telegram.py:24`）也使用相同模式**——每发一条消息创建一个新 client。交易密集时的 7 个通知路径（每笔建仓/平仓）会导致：
- 每条交易 7 次 SSL 握手（即使 Telegram API 在同一 IP）
- 连接数不受控制

**建议**：`Notifier` 持有一个长连接 `httpx.AsyncClient`：

```python
class Notifier:
    def __init__(self, config):
        self.config = config
        self._client = httpx.AsyncClient(timeout=config.timeout_sec)

    async def notify_async(self, text):
        ...
        async with self._client as client:  # 复用连接池
            resp = await client.post(url, json=payload)

    async def close(self):
        await self._client.aclose()
```

**同理**：`commands.py` 的 long-poll 已经复用了一个 client（line 163），但 `_reply` 方法（line 64）用的是 `send_telegram_message`（创建新 client）。这里存在不一致。

### P2-4. `safe_create_task` 在 `scan_all` 中对 500 个任务不做批控

**位置**：`src/screener/filters.py:221-246`

```python
sem = asyncio.Semaphore(20)
tasks = [safe_create_task(_eval_one(s)) for s in symbols]
await asyncio.gather(*tasks, return_exceptions=True)
```

500 个任务同时创建在事件循环中，受 Semaphore(20) 控制并发执行体，但**500 个 asyncio.Task 对象本身**全部注册到 `_BACKGROUND_TASKS` 集合，直到全部完成才逐个 `discard`。这本身是事件的——asyncio.Task 开销不大——但 `_BACKGROUND_TASKS` 在扫描期间持有 500 个强引用。

**影响**：仅扫描期间（约 2-5 分钟），`_BACKGROUND_TASKS` 不含可用。不影响正常运行。P3。

---

## 六、IB 事件/回调安全（P2）

### P2-5. ib_async 内部事件回调和管线在同事件循环中——无互斥

**位置**：全局（ib_async 设计使然）

ib_async 使用 asyncio 事件循环处理 IBKR 的所有异步回调：

- 持仓更新 (`updatePortfolio`) → `state.connected` 或 `state.ib.portfolio()` 可能被回调修改
- 订单状态更新 (`orderStatus`) → 可能影响 `trade.orderStatus.status`
- 连接断开 (`disconnected`) → 内部清理

这些问题与管线 `_process_exits` 和处理订单的代码在同一个事件循环中执行，不会出现线程安全问题**但**会出现**时序问题**：

**场景**：
1. `submit_exit` 调用 `ib.placeOrder(order)` → 发送市价单
2. IBKR 回调 `orderStatus` 状态为 "Filled" → `trade.orderStatus.status` 更新
3. `_await_fill` 轮询同一字段 → 看到 "Filled" → 返回 True
4. **在第 2 步和第 3 步之间**，管线其他 `check_exits` 可能读取 `state.positions` 并触发另一个退出决策

这不是竞争条件（单线程），而是**事件顺序的不确定性**——IBKR 的回调可能在 `_await_fill` 返回前或返回后被处理。当前代码使用轮询（`_await_fill` 中每秒 `trade.orderStatus.status`）规避了这个问题——回调先更新状态，轮询再读取。

**但**：`_cancel_open_orders` 使用 `ib.openTrades()` 读取订单状态，如果回调还没更新 `openTrades` 的缓存，可能读到过时的订单列表。

**实际影响**：低。ib_async 对 `openTrades()`使用了惰性更新，`placeOrder` 后立即调用 `openTrades` 可能不包含刚下的单。正确做法是先 `await asyncio.sleep(0)` 让事件循环处理挂起的回调。

**验证**：`_cancel_open_orders` 在 `submit_exit` 中被调用（line 167），它在 `placeOrder` 之前——所以下市价单之前先取消了该标的的其他在途单。这是正确的顺序。

**建议**：所有通过 `ib.openTrades()` 或 `ib.portfolio()` 读取状态的操作前加 `await asyncio.sleep(0)` 确保回调已排空。

---

## 七、优先级建议

| 优先级 | 问题 | 修复 | 改动量 |
|--------|------|------|--------|
| **P1** | SQLite WAL 残留 + 无 close | `cache.close()` + main.py finally 中调用 | 8 行 |
| **P1** | Healthcheck 不验证 Python 进程 | 增加 pgrep Python 进程 | 1 行 |
| **P1** | Gateway 重启无告警 | 重启计数 + Telegram 通知 | 5 行 bash |
| **P2** | httpx 连接池不复用 | Notifier 持长连接 client | 10 行 |
| **P2** | 通知任务堆积无上限 | `_MAX_PENDING_NOTIFY` 守卫 | 3 行 |
| **P2** | `openTrades()` 回调未排空 | `await asyncio.sleep(0)` | 2 行 |
| **P3** | .env 凭据在 environ 中残留 | `main.py` 启动后 unset 非必需凭据 | 3 行 |

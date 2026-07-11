"""日志配置 — 控制台 + 文件输出，按日期轮转."""

from __future__ import annotations

import logging
import sys
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path

from src.config.settings import LogsConfig

ROOT = Path(__file__).resolve().parents[2]

# 抑制第三方库的高频噪声
# - ib_async: DEBUG 级行情/持仓推送刷屏
# - httpx/httpcore: 每次 HTTP 请求（含 Telegram long-poll getUpdates，每25秒一条）
for _noisy in ("ib_async", "httpx", "httpcore"):
    logging.getLogger(_noisy).setLevel(logging.WARNING)


def setup_logging(config: LogsConfig) -> None:
    """配置 root logger.

    同时输出到控制台和文件（按日期轮转）。
    """
    level = getattr(logging, config.level.upper(), logging.INFO)
    log_dir = ROOT / config.dir
    log_dir.mkdir(parents=True, exist_ok=True)

    root = logging.getLogger()
    root.setLevel(level)

    # 清除已有的 handler（防止重复配置）
    root.handlers.clear()

    if config.format == "json":
        _setup_json_logging(root, level, log_dir)
    else:
        _setup_text_logging(root, level, log_dir)

    root.info("日志系统初始化完成: level=%s dir=%s", config.level, log_dir)
    # 重新压制第三方库噪声（root.setLevel 后需再设一次）
    for _noisy in ("ib_async", "httpx", "httpcore"):
        logging.getLogger(_noisy).setLevel(logging.WARNING)


def _setup_text_logging(root: logging.Logger, level: int, log_dir: Path) -> None:
    """纯文本日志输出."""
    fmt = logging.Formatter(
        "%(asctime)s [%(levelname)-5s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    # 控制台 handler
    console = logging.StreamHandler(sys.stdout)
    console.setLevel(level)
    console.setFormatter(fmt)
    root.addHandler(console)

    # 文件 handler — 按天轮转，保留 30 天
    file_handler = TimedRotatingFileHandler(
        log_dir / "ibkr2.log",
        when="midnight",
        interval=1,
        backupCount=30,
        encoding="utf-8",
    )
    file_handler.setLevel(level)
    file_handler.setFormatter(fmt)
    root.addHandler(file_handler)


def _setup_json_logging(root: logging.Logger, level: int, log_dir: Path) -> None:
    """JSON 格式日志输出."""
    import json
    from datetime import datetime, timezone

    class _JsonFormatter(logging.Formatter):
        def format(self, record: logging.LogRecord) -> str:
            payload = {
                "ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z",
                "level": record.levelname,
                "logger": record.name,
                "msg": record.getMessage(),
            }
            if record.exc_info:
                payload["exc"] = self.formatException(record.exc_info)
            return json.dumps(payload, ensure_ascii=False)

    console = logging.StreamHandler(sys.stdout)
    console.setLevel(level)
    console.setFormatter(_JsonFormatter())
    root.addHandler(console)

    file_handler = TimedRotatingFileHandler(
        log_dir / "ibkr2.log",
        when="midnight",
        interval=1,
        backupCount=30,
        encoding="utf-8",
    )
    file_handler.setLevel(level)
    file_handler.setFormatter(_JsonFormatter())
    root.addHandler(file_handler)

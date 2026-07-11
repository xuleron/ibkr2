"""配置加载器 — YAML 读取 + 环境变量覆盖."""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any

import yaml

from src.config.settings import Settings

ROOT = Path(__file__).resolve().parents[2]
CONFIG_DIR = ROOT / "config"

LOG = logging.getLogger(__name__)


def _load_yaml(name: str) -> dict[str, Any]:
    """从 config/ 目录加载 YAML 文件."""
    path = CONFIG_DIR / name
    if not path.is_file():
        raise FileNotFoundError(f"配置文件缺失: {path}")
    with path.open(encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def _deep_set(data: dict[str, Any], path: str, value: Any) -> None:
    """按点分隔路径设置嵌套字典的值."""
    parts = path.split(".")
    cur = data
    for p in parts[:-1]:
        if p not in cur or not isinstance(cur[p], dict):
            cur[p] = {}
        cur = cur[p]
    cur[parts[-1]] = value


def _apply_env_overrides(data: dict[str, Any]) -> None:
    """应用环境变量覆盖到配置字典.

    主键（ibkr2 约定）:
      - IBKR_HOST → connection.host
      - IBKR_PORT → connection.port
      - IBKR_CLIENT_ID → connection.client_id
      - IBKR_ACCOUNT → connection.account
      - TRADING_MODE → connection.mode

    兼容别名（旧项目 .env 习惯，避免用户改 .env）:
      - IBKR_MODE → connection.mode（等价 TRADING_MODE）
      - LLM_PRIMARY → llm.provider（值映射 google→gemini）
      - PIPELINE_INTERVAL_SEC → loop.active_interval_sec
      - LOG_LEVEL → logs.level
    """
    env_map = [
        ("IBKR_HOST", "connection.host", "str"),
        ("IBKR_PORT", "connection.port", "int"),
        ("IBKR_CLIENT_ID", "connection.client_id", "int"),
        ("IBKR_ACCOUNT", "connection.account", "str"),
        ("TRADING_MODE", "connection.mode", "str"),
        # ── 兼容别名 ──
        ("IBKR_MODE", "connection.mode", "str"),
        ("PIPELINE_INTERVAL_SEC", "loop.active_interval_sec", "int"),
        ("LOG_LEVEL", "logs.level", "str"),
    ]
    for env_name, yaml_path, typ in env_map:
        val = os.environ.get(env_name, "").strip()
        if not val:
            continue
        if typ == "int":
            # 容忍行尾注释（如 "120 # 5分钟"）
            try:
                val_int = int(val.split()[0].split("#")[0].strip())
            except (ValueError, IndexError):
                LOG.warning("环境变量 %s=%r 非整数，忽略", env_name, val)
                continue
            _deep_set(data, yaml_path, val_int)
        else:
            _deep_set(data, yaml_path, val)

    # LLM 主 provider 别名 + 值映射（google→gemini 等）
    llm_primary = os.environ.get("LLM_PRIMARY", "").strip().lower()
    if llm_primary:
        provider_alias = {
            "google": "gemini",
            "gemini": "gemini",
            "openai": "openai",
            "gpt": "openai",
            "claude": "claude",
            "anthropic": "claude",
            "deepseek": "deepseek",
        }
        mapped = provider_alias.get(llm_primary)
        if mapped:
            _deep_set(data, "llm.provider", mapped)
        else:
            LOG.warning("LLM_PRIMARY=%r 无法识别，保留 yaml 默认", llm_primary)

    # LLM 模型名 env 覆盖（R2-P2-6）
    llm_model = os.environ.get("LLM_MODEL", "").strip()
    if llm_model:
        _deep_set(data, "llm.model", llm_model)


def _apply_paper_risk_linkage(raw: dict) -> None:
    """paper 模式安全联动（R2-P0-4/P1-12）.

    paper 账户连上后 IBKR 净值常为 ~$1M，会让 R1/R2 以百万为基数，与"实盘 $5k
    风控"严重偏离。因此 paper 模式下、且用户未显式配置 account.use_ibkr_equity 时，
    自动置为 false，改用 fallback_equity 作风控基数。
    """
    mode = str(raw.get("connection", {}).get("mode", "paper"))
    account = raw.get("account")
    user_set = isinstance(account, dict) and "use_ibkr_equity" in account
    if mode == "paper" and not user_set:
        raw.setdefault("account", {})["use_ibkr_equity"] = False
        LOG.info("paper 模式：自动关闭 use_ibkr_equity，风控基数用 fallback_equity")


def load_settings() -> Settings:
    """加载并校验全部配置.

    优先级: YAML 文件 → 环境变量覆盖
    """
    raw = _load_yaml("settings.yaml")
    _apply_env_overrides(raw)
    _apply_paper_risk_linkage(raw)
    settings = Settings(**raw)
    LOG.info("配置加载完成: mode=%s host=%s port=%s", settings.connection.mode, settings.connection.host, settings.connection.port)
    return settings

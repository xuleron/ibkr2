"""LLM Provider 实现 — 4 家统一用 httpx 原生 HTTP 调用.

只做财报方向的二分类偏中性判断，不引入各家重量级 SDK。
API key 从环境变量读取（见 .env.example）。
"""

from __future__ import annotations

import logging
import os
from abc import ABC, abstractmethod

import httpx

LOG = logging.getLogger(__name__)

# 统一 system prompt：只输出单词，偏中性
SYSTEM_PROMPT = (
    "你是财报影响分类器。根据给定的财报信息判断其对股价的方向性影响。"
    "只回答一个单词：POSITIVE、NEGATIVE 或 NEUTRAL。"
    "不确定时回答 NEUTRAL。不要输出任何解释。"
)


class BaseProvider(ABC):
    """LLM Provider 抽象基类."""

    name: str = "base"
    default_model: str = ""
    api_key_env: str = ""

    def __init__(self, model: str | None = None, timeout_sec: float = 5.0) -> None:
        self.model = model or self.default_model
        self.timeout_sec = timeout_sec
        self.api_key = os.environ.get(self.api_key_env, "").strip()

    @property
    def available(self) -> bool:
        return bool(self.api_key)

    @abstractmethod
    async def complete(self, prompt: str) -> str:
        """发送 prompt，返回模型的文本回复（原始）."""
        raise NotImplementedError


class OpenAIProvider(BaseProvider):
    """OpenAI Chat Completions."""

    name = "openai"
    default_model = "gpt-4o-mini"
    api_key_env = "OPENAI_API_KEY"
    base_url = "https://api.openai.com/v1/chat/completions"

    async def complete(self, prompt: str) -> str:
        headers = {"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"}
        payload = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": prompt},
            ],
            "temperature": 0,
            "max_tokens": 8,
        }
        async with httpx.AsyncClient(timeout=self.timeout_sec) as client:
            resp = await client.post(self.base_url, headers=headers, json=payload)
            resp.raise_for_status()
            data = resp.json()
            return data["choices"][0]["message"]["content"]


class DeepSeekProvider(OpenAIProvider):
    """DeepSeek — 与 OpenAI 同构 API."""

    name = "deepseek"
    default_model = "deepseek-chat"
    api_key_env = "DEEPSEEK_API_KEY"
    base_url = "https://api.deepseek.com/v1/chat/completions"


class ClaudeProvider(BaseProvider):
    """Anthropic Claude Messages API."""

    name = "claude"
    default_model = "claude-sonnet-4-6"
    api_key_env = "CLAUDE_API_KEY"
    base_url = "https://api.anthropic.com/v1/messages"

    async def complete(self, prompt: str) -> str:
        headers = {
            "x-api-key": self.api_key,
            "anthropic-version": "2023-06-01",
            "Content-Type": "application/json",
        }
        payload = {
            "model": self.model,
            "max_tokens": 8,
            "system": SYSTEM_PROMPT,
            "messages": [{"role": "user", "content": prompt}],
        }
        async with httpx.AsyncClient(timeout=self.timeout_sec) as client:
            resp = await client.post(self.base_url, headers=headers, json=payload)
            resp.raise_for_status()
            data = resp.json()
            # content 是 block 列表
            blocks = data.get("content", [])
            for b in blocks:
                if b.get("type") == "text":
                    return b.get("text", "")
            return ""


class GeminiProvider(BaseProvider):
    """Google Gemini generateContent."""

    name = "gemini"
    default_model = "gemini-2.0-flash"
    api_key_env = "GEMINI_API_KEY"

    @property
    def base_url(self) -> str:
        return (
            f"https://generativelanguage.googleapis.com/v1beta/models/"
            f"{self.model}:generateContent"
        )

    async def complete(self, prompt: str) -> str:
        payload = {
            "system_instruction": {"parts": [{"text": SYSTEM_PROMPT}]},
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {"temperature": 0, "maxOutputTokens": 8},
        }
        params = {"key": self.api_key}
        async with httpx.AsyncClient(timeout=self.timeout_sec) as client:
            resp = await client.post(self.base_url, params=params, json=payload)
            resp.raise_for_status()
            data = resp.json()
            candidates = data.get("candidates", [])
            if candidates:
                parts = candidates[0].get("content", {}).get("parts", [])
                if parts:
                    return parts[0].get("text", "")
            return ""


PROVIDERS: dict[str, type[BaseProvider]] = {
    "openai": OpenAIProvider,
    "claude": ClaudeProvider,
    "gemini": GeminiProvider,
    "deepseek": DeepSeekProvider,
}


def build_provider(name: str, model: str | None = None, timeout_sec: float = 5.0) -> BaseProvider | None:
    """按名称构造 provider 实例，未知名称返回 None."""
    cls = PROVIDERS.get(name)
    if cls is None:
        LOG.warning("未知 LLM provider: %s", name)
        return None
    return cls(model=model, timeout_sec=timeout_sec)

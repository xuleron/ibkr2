"""统一 LLM 接口 — 财报方向判断.

设计约束（设计文档 §6.2）：
- 只做财报判断，不选股、不复盘
- 非必须：不可用/超时时返回 NEUTRAL，事件驱动回退到纯价格信号
- 延迟容忍：超时 5 秒直接放行
"""

from __future__ import annotations

import asyncio
import logging

from src.config.settings import LLMConfig
from src.llm.providers import BaseProvider, build_provider

LOG = logging.getLogger(__name__)

_VALID = {"POSITIVE", "NEGATIVE", "NEUTRAL"}


class LLMClient:
    """统一 LLM 接口，主 provider + fallback 可配置切换."""

    def __init__(self, config: LLMConfig) -> None:
        self.config = config
        self.primary: BaseProvider | None = None
        self.fallback: BaseProvider | None = None
        if config.enabled:
            self.primary = build_provider(config.provider, config.model, config.timeout_sec)
            if config.fallback_provider:
                self.fallback = build_provider(config.fallback_provider, None, config.timeout_sec)

    @property
    def available(self) -> bool:
        """至少有一个 provider 配置了 API key."""
        return bool(
            (self.primary and self.primary.available)
            or (self.fallback and self.fallback.available)
        )

    async def judge_earnings_impact(
        self,
        symbol: str,
        headline: str,
        summary: str,
        price_direction: str,
    ) -> str:
        """判断财报对股价的方向影响.

        Args:
            symbol: 股票代码
            headline: 财报标题
            summary: 财报摘要
            price_direction: 跳空方向 "UP" / "DOWN"

        Returns:
            "POSITIVE" / "NEGATIVE" / "NEUTRAL"
            任何失败/超时/未配置 → "NEUTRAL"（放行到纯价格信号）
        """
        judgment, _ = await self.judge_earnings_impact_ex(symbol, headline, summary, price_direction)
        return judgment

    async def judge_earnings_impact_ex(
        self, symbol: str, headline: str, summary: str, price_direction: str
    ) -> tuple[str, str]:
        """同 judge_earnings_impact，但同时返回实际使用的 provider 名（R2-P2-7）.

        Returns:
            (judgment, provider_name)；未调用任何 provider 时 provider_name 为 ""。
        """
        if not self.config.enabled or not self.available:
            return "NEUTRAL", ""

        prompt = (
            f"股票代码: {symbol}\n"
            f"开盘跳空方向: {price_direction}\n"
            f"财报标题: {headline}\n"
            f"财报摘要: {summary}\n\n"
            f"该财报对股价的方向性影响是？只回答 POSITIVE / NEGATIVE / NEUTRAL。"
        )

        result = await self._try_provider(self.primary, prompt, symbol)
        if result is not None:
            return result, (self.primary.name if self.primary else "")

        result = await self._try_provider(self.fallback, prompt, symbol)
        if result is not None:
            return result, (self.fallback.name if self.fallback else "")

        LOG.info("LLM 判断不可用，%s 回退 NEUTRAL", symbol)
        return "NEUTRAL", ""

    async def _judge_earnings_impact_legacy(
        self,
        symbol: str,
        headline: str,
        summary: str,
        price_direction: str,
    ) -> str:
        """判断财报对股价的方向影响.

        Args:
            symbol: 股票代码
            headline: 财报标题
            summary: 财报摘要
            price_direction: 跳空方向 "UP" / "DOWN"

        Returns:
            "POSITIVE" / "NEGATIVE" / "NEUTRAL"
            任何失败/超时/未配置 → "NEUTRAL"（放行到纯价格信号）
        """
        if not self.config.enabled or not self.available:
            return "NEUTRAL"

        prompt = (
            f"股票代码: {symbol}\n"
            f"开盘跳空方向: {price_direction}\n"
            f"财报标题: {headline}\n"
            f"财报摘要: {summary}\n\n"
            f"该财报对股价的方向性影响是？只回答 POSITIVE / NEGATIVE / NEUTRAL。"
        )

        # 主 provider
        result = await self._try_provider(self.primary, prompt, symbol)
        if result is not None:
            return result

        # fallback provider
        result = await self._try_provider(self.fallback, prompt, symbol)
        if result is not None:
            return result

        LOG.info("LLM 判断不可用，%s 回退 NEUTRAL", symbol)
        return "NEUTRAL"

    async def _try_provider(
        self, provider: BaseProvider | None, prompt: str, symbol: str
    ) -> str | None:
        """尝试单个 provider，超时/异常返回 None."""
        if provider is None or not provider.available:
            return None
        try:
            raw = await asyncio.wait_for(
                provider.complete(prompt), timeout=self.config.timeout_sec
            )
            parsed = self._parse(raw)
            LOG.info("LLM[%s] %s → %s (raw=%r)", provider.name, symbol, parsed, raw.strip()[:40])
            return parsed
        except asyncio.TimeoutError:
            LOG.warning("LLM[%s] %s 超时 (%.1fs)", provider.name, symbol, self.config.timeout_sec)
            return None
        except Exception as e:
            LOG.warning("LLM[%s] %s 调用失败: %s", provider.name, symbol, e)
            return None

    @staticmethod
    def _parse(raw: str) -> str:
        """从模型输出解析出三分类，无法识别时 NEUTRAL."""
        text = (raw or "").strip().upper()
        for label in _VALID:
            if label in text:
                return label
        return "NEUTRAL"

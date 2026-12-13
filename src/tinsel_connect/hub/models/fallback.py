"""Use the primary model, and fall back to the built-in rules if it is unreachable.

This keeps the core device commands working when Ollama is stopped or still
loading, which matters more for this product than clever answers.
"""

from __future__ import annotations

import logging

from .base import ModelError, ModelReply

log = logging.getLogger(__name__)


class FallbackProvider:
    def __init__(self, primary, fallback):
        self.primary = primary
        self.fallback = fallback
        self.name = f"{primary.name}+{fallback.name}"

    async def chat(self, messages: list[dict], tools: list[dict]) -> ModelReply:
        try:
            return await self.primary.chat(messages, tools)
        except ModelError as exc:
            log.warning("Primary model failed (%s); using built-in rules", exc)
            reply = await self.fallback.chat(messages, tools)
            reply.stats["fallback_reason"] = str(exc)
            return reply

    async def health(self) -> dict:
        return {"primary": await self.primary.health(), "fallback": await self.fallback.health()}

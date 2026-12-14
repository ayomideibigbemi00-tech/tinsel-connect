"""Use the primary model, and fall back to the built-in rules if it is unreachable.

This keeps the core device commands working when Ollama is stopped or still
loading, which matters more for this product than clever answers.

Short, unambiguous commands ("open snapchat", "close claude", "next song") skip the
model and go straight to the rules: small models sometimes refuse them in plain text,
and the rules are instant. Anything longer or compound still goes to the model.
"""

from __future__ import annotations

import logging
import re

from .base import ModelError, ModelReply
from .rules import parse_command

log = logging.getLogger(__name__)


class FallbackProvider:
    def __init__(self, primary, fallback):
        self.primary = primary
        self.fallback = fallback
        self.name = f"{primary.name}+{fallback.name}"

    async def chat(self, messages: list[dict], tools: list[dict]) -> ModelReply:
        direct = _direct_command(messages, {t["name"] for t in tools})
        if direct:
            return ModelReply(tool_calls=direct, provider="rules", model="rules",
                              stats={"direct": True})
        try:
            return await self.primary.chat(messages, tools)
        except ModelError as exc:
            log.warning("Primary model failed (%s); using built-in rules", exc)
            reply = await self.fallback.chat(messages, tools)
            reply.stats["fallback_reason"] = str(exc)
            return reply

    async def health(self) -> dict:
        return {"primary": await self.primary.health(), "fallback": await self.fallback.health()}


def _direct_command(messages: list[dict], allowed: set[str]) -> list | None:
    if not messages or messages[-1].get("role") != "user":
        return None
    text = " ".join(str(messages[-1].get("content") or "").split())
    if not text or len(text.split()) > 10 or "?" in text:
        return None
    if re.search(r"\b(and|then|after|also|but|if|why|how|what|which|should)\b", text.lower()):
        return None
    calls = parse_command(text)
    if isinstance(calls, list) and calls and all(c.name in allowed for c in calls):
        return calls
    return None

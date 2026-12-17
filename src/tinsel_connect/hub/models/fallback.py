"""Use the primary model, and fall back to the built-in rules if it is unreachable.

This keeps the core device commands working when Ollama is stopped or still
loading, which matters more for this product than clever answers.

Short, unambiguous commands ("open snapchat", "close claude", "next song") skip the
model and go straight to the rules: small models sometimes refuse them in plain text,
and the rules are instant. Anything longer or compound still goes to the model.
"""

from __future__ import annotations

import json
import logging
import re

from .base import ModelError, ModelReply
from .rules import parse_command, strip_voice_fillers

log = logging.getLogger(__name__)

# Tools whose summary is already a complete, user-ready reply—skip the second LLM round-trip
# so commands feel instant (<100 ms instead of 2-4 s).
_INSTANT_REPLY_TOOLS = {
    "open_app", "close_app", "open_project", "open_url", "media_control",
    "set_volume", "set_brightness", "lock_screen", "sleep_device", "shutdown_device", "keep_awake",
    "window_control", "list_open_windows", "system_toggle", "set_audio_output",
    "notify", "get_clipboard", "set_clipboard", "play_video", "play_youtube", "spotify_play",
    "spotify_queue", "open_spotify", "install_app", "uninstall_app", "update_apps", "undo_organise",
    "wake_device", "create_schedule", "list_schedules", "delete_schedule",
    "list_devices", "system_info", "send_file", "organise_folder", "image_search",
}
_VISUAL_Q_RE = re.compile(
    r"\b(what(?:'s| is) on|what(?:'s| is) open|describe|look at|see|read|explain|"
    r"error|showing|summari[sz]e)\b",
    re.IGNORECASE,
)


class FallbackProvider:
    def __init__(self, primary, fallback):
        self.primary = primary
        self.fallback = fallback
        self.name = f"{primary.name}+{fallback.name}"

    async def chat(self, messages: list[dict], tools: list[dict],
                   on_token=None) -> ModelReply:
        instant = _instant_tool_reply(messages)
        if instant is not None:
            return instant
        direct = _direct_command(messages, {t["name"] for t in tools})
        if direct:
            return ModelReply(tool_calls=direct, provider="rules", model="rules",
                              stats={"direct": True})
        try:
            if on_token is not None:
                return await self.primary.chat(messages, tools, on_token=on_token)
            return await self.primary.chat(messages, tools)
        except ModelError as exc:
            log.warning("Primary model failed (%s); using built-in rules", exc)
            reply = await self.fallback.chat(messages, tools)
            reply.stats["fallback_reason"] = str(exc)
            return reply

    async def embed(self, text: str, model: str = "nomic-embed-text") -> list[float] | None:
        if hasattr(self.primary, "embed"):
            return await self.primary.embed(text, model=model)
        return None

    async def health(self) -> dict:
        return {"primary": await self.primary.health(), "fallback": await self.fallback.health()}


def _instant_tool_reply(messages: list[dict]) -> ModelReply | None:
    """Return the tool's summary immediately for simple single-step actions."""
    if not messages:
        return None
    # If engine attached a visual screenshot user message for inspection, let the LLM see it
    # only when the user actually asked a visual question; otherwise answer instantly.
    tail_tools: list[dict] = []
    idx = len(messages) - 1
    if (messages[idx].get("role") == "user" and messages[idx].get("images")
            and idx >= 1 and messages[idx - 1].get("role") == "tool"):
        user_q = next(
            (m.get("content", "") for m in reversed(messages[:idx]) if m.get("role") == "user"),
            "",
        )
        if _VISUAL_Q_RE.search(user_q):
            return None
        idx -= 1
    while idx >= 0 and messages[idx].get("role") == "tool":
        tail_tools.append(messages[idx])
        idx -= 1
    if not tail_tools:
        return None
    tail_tools.reverse()
    allowed = _INSTANT_REPLY_TOOLS | {"screenshot"}
    if not all(m.get("name") in allowed for m in tail_tools):
        return None
    # Don't short-circuit multi-step user requests (e.g. "open X and then Y").
    user_q = next(
        (m.get("content", "") for m in reversed(messages[: idx + 1]) if m.get("role") == "user"),
        "",
    )
    if re.search(r"\b(and then|after that|then)\b", user_q.lower()):
        return None
    parts: list[str] = []
    for m in tail_tools:
        raw = m.get("content") or ""
        try:
            data = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            return None
        if not isinstance(data, dict) or data.get("pending"):
            return None
        txt = data.get("summary") or data.get("error")
        if not txt:
            return None
        parts.append(str(txt))
    return ModelReply(content="\n\n".join(parts), provider="rules", model="rules",
                      stats={"direct": True, "instant_reply": True})


def _direct_command(messages: list[dict], allowed: set[str]) -> list | None:
    if not messages or messages[-1].get("role") != "user":
        return None
    text = strip_voice_fillers(str(messages[-1].get("content") or ""))
    if not text or len(text.split()) > 20 or "?" in text:
        return None
    low = text.lower()
    is_queue = low.startswith("queue ") or " to queue" in low or " to my queue" in low
    if (not is_queue
            and re.search(r"\b(and|then|after|also|but|if|why|how|what|which|should)\b", low)
            and not re.search(r"\b(clipboard|windows are open|queue)\b", low)):
        return None
    calls = parse_command(text)
    if isinstance(calls, list) and calls and all(c.name in allowed for c in calls):
        return calls
    return None

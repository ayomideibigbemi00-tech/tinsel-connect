"""The model interface.

Any model (local Ollama, llama.cpp, or an optional hosted API later) plugs in by
implementing ``ModelProvider.chat``. Messages use the common chat format:

    {"role": "system" | "user" | "assistant" | "tool", "content": str,
     "tool_calls": [{"id", "name", "arguments"}]?, "tool_call_id"?, "name"?}

Tools are JSON-schema function specs: {"name", "description", "parameters"}.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol


class ModelError(Exception):
    """The model could not be reached or returned something unusable."""


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any]

    def as_dict(self) -> dict:
        return {"id": self.id, "name": self.name, "arguments": self.arguments}


@dataclass
class ModelReply:
    content: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    provider: str = ""
    model: str = ""
    stats: dict[str, Any] = field(default_factory=dict)


class ModelProvider(Protocol):
    name: str

    async def chat(self, messages: list[dict], tools: list[dict]) -> ModelReply: ...

    async def health(self) -> dict: ...

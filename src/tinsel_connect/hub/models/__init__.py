"""Swappable model providers. See base.ModelProvider."""

from .base import ModelError, ModelProvider, ModelReply, ToolCall
from .fallback import FallbackProvider
from .ollama import OllamaProvider
from .rules import RulesProvider

__all__ = [
    "FallbackProvider",
    "ModelError",
    "ModelProvider",
    "ModelReply",
    "OllamaProvider",
    "RulesProvider",
    "ToolCall",
]


def build_provider(cfg) -> ModelProvider:
    rules = RulesProvider(assistant_name=cfg.assistant_name)
    if cfg.model_provider == "rules":
        return rules
    if cfg.model_provider == "ollama":
        primary = OllamaProvider(
            base_url=cfg.ollama_url,
            model=cfg.ollama_model,
            num_ctx=cfg.ollama_num_ctx,
            keep_alive=cfg.ollama_keep_alive,
            timeout_s=cfg.model_timeout_s,
        )
        return FallbackProvider(primary, rules)
    raise ValueError(f"Unknown model_provider {cfg.model_provider!r}")

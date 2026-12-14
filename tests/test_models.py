import json

import httpx
import pytest

from tinsel_connect.hub.models import FallbackProvider, ModelError, OllamaProvider, RulesProvider


def ollama_transport(reply: dict, status: int = 200, seen: list | None = None):
    def handler(request: httpx.Request):
        if seen is not None:
            seen.append(json.loads(request.content))
        return httpx.Response(status, json=reply)

    return httpx.MockTransport(handler)


async def test_ollama_parses_tool_calls_and_strips_think():
    seen = []
    reply = {"message": {"content": "<think>hmm</think>", "tool_calls": [
        {"function": {"name": "open_project", "arguments": {"project": "tinsel"}}}]},
        "eval_count": 20, "eval_duration": 1_000_000_000}
    p = OllamaProvider("http://x", "qwen3:4b", transport=ollama_transport(reply, seen=seen))
    out = await p.chat([{"role": "user", "content": "open tinsel"},
                        {"role": "assistant", "content": "", "tool_calls": [
                            {"id": "1", "name": "a", "arguments": {}}]},
                        {"role": "tool", "name": "a", "content": "{}"}],
                       [{"name": "open_project", "description": "", "parameters": {}}])
    assert out.tool_calls[0].name == "open_project" and out.content == ""
    assert out.stats["tokens_per_s"] == 20.0
    body = seen[0]
    assert body["tools"][0]["type"] == "function" and body["stream"] is False
    assert body["messages"][2]["tool_name"] == "a"
    assert body["messages"][1]["tool_calls"][0]["function"]["name"] == "a"


async def test_ollama_errors_raise_model_error():
    p = OllamaProvider("http://x", "m", transport=ollama_transport({"error": "x"}, 500))
    with pytest.raises(ModelError):
        await p.chat([{"role": "user", "content": "hi"}], [])

    def boom(request):
        raise httpx.ConnectError("refused")

    p = OllamaProvider("http://x", "m", transport=httpx.MockTransport(boom))
    with pytest.raises(ModelError):
        await p.chat([{"role": "user", "content": "hi"}], [])


async def test_fallback_uses_rules_when_ollama_down():
    def boom(request):
        raise httpx.ConnectError("refused")

    p = FallbackProvider(OllamaProvider("http://x", "m", transport=httpx.MockTransport(boom)),
                         RulesProvider())
    out = await p.chat([{"role": "user", "content": "take a screenshot and then tell me"}],
                       [{"name": "screenshot"}])
    assert out.tool_calls[0].name == "screenshot" and out.provider == "rules"
    assert "fallback_reason" in out.stats


async def test_short_commands_skip_a_model_that_refuses():
    from tinsel_connect.hub.models.base import ModelReply
    from tinsel_connect.hub.models.fallback import FallbackProvider

    class Refuser:
        name = "refuser"

        async def chat(self, messages, tools):
            return ModelReply(content="Snapchat is not an approved application.")

    p = FallbackProvider(Refuser(), RulesProvider())
    tools = [{"name": "open_app"}, {"name": "close_app"}, {"name": "media_control"}]
    for text, tool, app in [("Open Snapchat", "open_app", "snapchat"),
                            ("Close Claude", "close_app", "claude"),
                            ("open snapchat on my laptop", "open_app", "snapchat")]:
        out = await p.chat([{"role": "user", "content": text}], tools)
        assert out.tool_calls[0].name == tool and out.tool_calls[0].arguments["app"] == app
    # Longer or compound requests still go to the model.
    out = await p.chat([{"role": "user", "content": "open snapchat and message my brother"}],
                       tools)
    assert out.content and not out.tool_calls
    # After a tool result, the model writes the reply as usual.
    out = await p.chat([{"role": "user", "content": "open snapchat"},
                        {"role": "tool", "name": "open_app", "content": "{}"}], tools)
    assert out.content

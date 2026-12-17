"""Ollama provider (local open-weight models, free, no account needed)."""

from __future__ import annotations

import json
import time
import uuid

import httpx

from .base import ModelError, ModelReply, ToolCall


class OllamaProvider:
    name = "ollama"

    def __init__(self, base_url: str, model: str, num_ctx: int = 8192, keep_alive: str = "5m",
                 timeout_s: float = 180.0, transport: httpx.AsyncBaseTransport | None = None):
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.num_ctx = num_ctx
        self.keep_alive = keep_alive
        self.timeout_s = timeout_s
        self._transport = transport
        self._think_supported = True

    def _client(self, timeout: float) -> httpx.AsyncClient:
        return httpx.AsyncClient(timeout=timeout, transport=self._transport, trust_env=False)

    @staticmethod
    def to_ollama_messages(messages: list[dict]) -> list[dict]:
        out = []
        for m in messages:
            om: dict = {"role": m["role"], "content": m.get("content") or ""}
            if m.get("tool_calls"):
                om["tool_calls"] = [
                    {"function": {"name": c["name"], "arguments": c.get("arguments") or {}}}
                    for c in m["tool_calls"]
                ]
            if m["role"] == "tool" and m.get("name"):
                om["tool_name"] = m["name"]
            if m.get("images"):
                om["images"] = list(m["images"])
            out.append(om)
        return out

    async def chat(self, messages: list[dict], tools: list[dict],
                   on_token=None) -> ModelReply:
        stream = on_token is not None
        body: dict = {
            "model": self.model,
            "messages": self.to_ollama_messages(messages),
            "stream": stream,
            "keep_alive": self.keep_alive,
            "options": {"num_ctx": self.num_ctx, "temperature": 0.2},
        }
        if tools:
            body["tools"] = [{"type": "function", "function": t} for t in tools]
        if self._think_supported:
            body["think"] = False  # faster; small "thinking" models otherwise ramble
        started = time.perf_counter()
        data: dict = {}
        chunks: list[str] = []
        raw_calls: list[dict] = []
        try:
            async with self._client(self.timeout_s) as client:
                if stream:
                    async with client.stream("POST", f"{self.base_url}/api/chat",
                                             json=body) as resp:
                        if resp.status_code == 400:
                            err_txt = (await resp.aread()).decode(errors="replace")
                            if "think" in err_txt.lower():
                                self._think_supported = False
                                body.pop("think", None)
                                return await self.chat(messages, tools, on_token=on_token)
                            raise ModelError(f"Ollama error 400: {err_txt[:300]}")
                        if resp.status_code != 200:
                            err_txt = (await resp.aread()).decode(errors="replace")
                            raise ModelError(f"Ollama error {resp.status_code}: {err_txt[:300]}")
                        async for line in resp.aiter_lines():
                            if not line.strip():
                                continue
                            try:
                                part = json.loads(line)
                            except json.JSONDecodeError:
                                continue
                            data = part
                            m = part.get("message") or {}
                            tok = m.get("content") or ""
                            if tok:
                                chunks.append(tok)
                                on_token(tok)
                            if m.get("tool_calls"):
                                raw_calls.extend(m["tool_calls"])
                else:
                    resp = await client.post(f"{self.base_url}/api/chat", json=body)
                    if resp.status_code == 400 and "think" in resp.text.lower():
                        self._think_supported = False
                        body.pop("think", None)
                        resp = await client.post(f"{self.base_url}/api/chat", json=body)
                    if resp.status_code != 200:
                        raise ModelError(f"Ollama error {resp.status_code}: {resp.text[:300]}")
                    data = resp.json()
                    msg = data.get("message") or {}
                    chunks.append(msg.get("content") or "")
                    raw_calls = list(msg.get("tool_calls") or [])
        except httpx.HTTPError as exc:
            raise ModelError(f"Ollama unreachable at {self.base_url}: {exc}") from exc
        calls = []
        for c in raw_calls:
            fn = c.get("function") or {}
            args = fn.get("arguments") or {}
            if isinstance(args, str):
                try:
                    args = json.loads(args)
                except json.JSONDecodeError:
                    args = {}
            calls.append(ToolCall(id=f"call_{uuid.uuid4().hex[:10]}", name=fn.get("name", ""),
                                  arguments=args if isinstance(args, dict) else {}))
        elapsed = time.perf_counter() - started
        eval_count = data.get("eval_count") or 0
        eval_ns = data.get("eval_duration") or 0
        stats = {
            "seconds": round(elapsed, 2),
            "prompt_tokens": data.get("prompt_eval_count"),
            "output_tokens": eval_count,
            "tokens_per_s": round(eval_count / (eval_ns / 1e9), 1) if eval_ns else None,
        }
        content = _strip_think("".join(chunks))
        return ModelReply(content=content, tool_calls=calls, provider=self.name,
                          model=self.model, stats=stats)

    async def embed(self, text: str, model: str = "nomic-embed-text") -> list[float] | None:
        """Compute a local embedding vector via Ollama /api/embed (None if unavailable)."""
        try:
            async with self._client(15) as client:
                resp = await client.post(f"{self.base_url}/api/embed",
                                         json={"model": model, "input": text[:4000]})
                if resp.status_code != 200:
                    return None
                vecs = resp.json().get("embeddings") or []
                return vecs[0] if vecs and isinstance(vecs[0], list) else None
        except (httpx.HTTPError, ValueError):
            return None

    async def health(self) -> dict:
        try:
            async with self._client(5) as client:
                tags = (await client.get(f"{self.base_url}/api/tags")).json()
                running = (await client.get(f"{self.base_url}/api/ps")).json()
        except (httpx.HTTPError, ValueError) as exc:
            return {"ok": False, "error": str(exc), "model": self.model}
        names = [m.get("name") for m in tags.get("models", [])]
        loaded = [
            {"name": m.get("name"), "size_vram": m.get("size_vram"), "size": m.get("size")}
            for m in running.get("models", [])
        ]
        return {"ok": True, "model": self.model, "installed": self.model in names
                or f"{self.model}:latest" in names, "available": names, "loaded": loaded}


def _strip_think(text: str) -> str:
    """Remove <think>…</think> blocks some models emit even when asked not to."""
    while "<think>" in text and "</think>" in text:
        a = text.index("<think>")
        b = text.index("</think>") + len("</think>")
        text = text[:a] + text[b:]
    return text.strip()

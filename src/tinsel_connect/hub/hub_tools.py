"""Tools the hub runs itself (web, memory, activity, devices)."""

from __future__ import annotations

from datetime import datetime

import httpx

from .devices import DeviceManager
from .memory import MemoryStore
from .spotify import SpotifyClient, SpotifyError
from .web import WebClient, WebError


class HubTools:
    def __init__(self, memory: MemoryStore, web: WebClient, devices: DeviceManager,
                 spotify: SpotifyClient | None = None):
        self.memory = memory
        self.web = web
        self.devices = devices
        self.spotify = spotify

    async def run(self, name: str, params: dict) -> dict:
        handler = getattr(self, f"_{name}", None)
        if handler is None:
            return {"ok": False, "error": f"No hub handler for {name}"}
        return await handler(**params)

    async def _web_search(self, query: str, limit: int = 8) -> dict:
        try:
            results = await self.web.search(query, max(1, min(int(limit), 10)))
        except WebError as exc:
            return {"ok": False, "error": str(exc), "query": query}
        lines = [f"{i + 1}. {r['title']} - {r['url']}" for i, r in enumerate(results)]
        return {"ok": True, "untrusted": True, "query": query, "results": results,
                "summary": (f"Top results for '{query}':\n" + "\n".join(lines))
                if results else f"No results for '{query}'."}

    async def _web_fetch(self, url: str, selector: str | None = None, save: bool = False) -> dict:
        try:
            page = await self.web.fetch(url, selector)
        except WebError as exc:
            return {"ok": False, "error": str(exc), "url": url}
        saved = None
        if save and page["text"]:
            saved = self.memory.add_document(page["title"] or page["url"], page["url"],
                                             page["text"])["id"]
        preview = page["text"][:400].replace("\n", " ")
        summary = f"Read '{page['title'] or page['url']}' ({len(page['text'])} characters)"
        if selector:
            summary += f", {len(page['matches'])} elements matched '{selector}'"
        if saved:
            summary += ", saved to knowledge"
        return {"ok": True, "untrusted": True, **page, "saved_document": saved,
                "summary": summary + f". Starts: {preview}"}

    async def _spotify_play(self, query: str, kind: str = "track") -> dict:
        if self.spotify is None:
            return {"ok": False, "error": "Spotify isn't set up on this hub."}
        try:
            return {"ok": True, **await self.spotify.play(query, kind)}
        except SpotifyError as exc:
            return {"ok": False, "error": str(exc)}
        except httpx.HTTPError as exc:
            return {"ok": False, "error": f"Couldn't reach Spotify ({exc.__class__.__name__})."}

    async def _remember(self, content: str, category: str = "personal",
                        project: str | None = None) -> dict:
        try:
            mem = self.memory.add_memory(content, category, project, source="assistant")
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}
        return {"ok": True, "memory_id": mem["id"], "summary": f"Got it, I'll remember: "
                f"{mem['content']}"}

    async def _recall(self, query: str) -> dict:
        mems = self.memory.search_memories(query)
        docs = self.memory.search_documents(query)
        items = [f"- {m['content']}" for m in mems] + [
            f"- (saved page) {d['title']}: {d['snippet']}" for d in docs]
        return {"ok": True, "memories": [{"id": m["id"], "category": m["category"],
                                          "content": m["content"]} for m in mems],
                "documents": docs,
                "summary": ("Here's what I have:\n" + "\n".join(items)) if items
                else f"I don't have anything saved about '{query}'."}

    async def _activity(self, day: str = "yesterday") -> dict:
        try:
            act = self.memory.activity(day or "yesterday")
        except ValueError:
            return {"ok": False, "error": "Use 'today', 'yesterday' or a date like 2026-12-12."}
        convs = [c["title"] for c in act["conversations"]]
        tasks = [f"{t['summary']} ({t['status']})" for t in act["tasks"]]
        if not convs and not tasks:
            text = f"I have no record of activity on {act['date']}."
        else:
            text = f"On {act['date']}:"
            if convs:
                text += "\nConversations: " + "; ".join(convs[:10])
            if tasks:
                text += "\nTasks: " + "; ".join(tasks[:15])
        return {"ok": True, **act, "summary": text}

    async def _list_devices(self) -> dict:
        agents = self.devices.agents()
        lines = []
        for a in agents:
            seen = (datetime.fromtimestamp(a["last_seen"]).strftime("%d %b %H:%M")
                    if a["last_seen"] else "never")
            lines.append(f"- {a['name']}: {'online' if a['online'] else f'offline (seen {seen})'}")
        return {"ok": True, "devices": [{"name": a["name"], "online": a["online"]}
                                        for a in agents],
                "summary": "Your devices:\n" + "\n".join(lines) if lines
                else "No computers are paired yet."}

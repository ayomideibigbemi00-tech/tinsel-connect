"""A deterministic, model-free command parser.

It is the safety net when no local model is running, and it makes the core device
commands instant. It understands a fixed set of phrasings; anything else gets an
honest "I need the local model for that" answer.
"""

from __future__ import annotations

import json
import re
import uuid

from .base import ModelReply, ToolCall

URL_RE = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)

_APP_ALIASES = {
    "vs code": "vscode", "vscode": "vscode", "visual studio code": "vscode", "code": "vscode",
    "notepad": "notepad", "explorer": "explorer", "file explorer": "explorer",
    "browser": "browser", "chrome": "chrome", "edge": "edge", "terminal": "terminal",
    "powershell": "terminal", "calculator": "calculator", "spotify": "spotify",
    "word": "word", "excel": "excel", "outlook": "outlook", "teams": "teams",
}

_FOLDERS = {
    "downloads": "Downloads", "download": "Downloads", "documents": "Documents",
    "desktop": "Desktop", "pictures": "Pictures", "research": "Research",
    "projects": "Projects",
}


def _call(tool_name: str, **args) -> ToolCall:
    return ToolCall(id=f"call_{uuid.uuid4().hex[:10]}", name=tool_name, arguments=args)


def _folder_in(text: str, default: str | None = None) -> str | None:
    for word, folder in _FOLDERS.items():
        if re.search(rf"\b{word}\b", text):
            return folder
    return default


_PROJECT_RE = re.compile(
    r"\b(?:the|my)\s+([\w\-]+(?:\s[\w\-]+)?)\s+(?:project|repo|codebase)\b"
)
_PROJECT_RE_BARE = re.compile(r"\b([\w\-]+)\s+(?:project|repo|codebase)\b")
_NOT_PROJECT = {"open", "and", "on", "the", "my", "current", "python", "this", "that"}


def _project_in(text: str) -> str | None:
    for rx in (_PROJECT_RE, _PROJECT_RE_BARE):
        m = rx.search(text)
        if m:
            words = [w for w in m.group(1).split() if w not in _NOT_PROJECT]
            if words:
                return " ".join(words)
    return None


def _slug(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return s[:50] or "notes"


def parse_command(text: str) -> list[ToolCall] | str | None:
    """Return tool calls for a recognised command, a direct reply, or None."""
    t = " ".join(text.lower().split()).rstrip(".!?")

    # "powershell: winget install vlc" or "run command: git pull" (case kept as typed).
    m = re.match(r"\s*(?:powershell|ps|run command|run shell)\s*:\s*(.+)", text,
                 re.IGNORECASE | re.DOTALL)
    if m and m.group(1).strip():
        return [_call("run_shell", command=m.group(1).strip())]

    project = _project_in(t)
    if project and re.search(r"\bopen\b", t):
        if re.search(r"\b(vs ?code|visual studio code)\b", t):
            return [_call("open_project", project=project, app="vscode")]
        return [_call("open_project", project=project)]

    if re.search(r"\b(screenshot|screen shot|screen capture)\b", t):
        return [_call("screenshot")]

    if re.search(r"\brun (?:the |my )?tests?\b", t):
        m = re.search(r"\bin (?:the |my )?([\w\-]+)(?: project)?$", t)
        args = {"name": "tests"}
        if m and m.group(1) not in {"current", "python"}:
            args["project"] = m.group(1)
        return [_call("run_command", **args)]

    if re.search(r"\b(organi[sz]e|tidy|sort|clean up)\b", t):
        folder = _folder_in(t, "Downloads")
        return [_call("organise_folder", folder=folder, apply=False)]

    if re.search(r"\bwhat (?:was|did) i (?:working on|work on|do)\b", t):
        day = "today" if "today" in t else "yesterday"
        return [_call("activity", day=day)]

    m = re.match(r"(?:please )?remember(?: that)? (.+)", text.strip(), re.IGNORECASE)
    if m:
        return [_call("remember", content=m.group(1).strip(), category="personal")]

    m = re.search(r"\b(?:what do you (?:know|remember) about|recall) (.+)", t)
    if m:
        return [_call("recall", query=m.group(1))]

    url = URL_RE.search(text)
    if url and re.search(r"\b(scrape|fetch|read|summari[sz]e|get|extract|what does)\b", t):
        return [_call("web_fetch", url=url.group(0).rstrip(").,"))]
    if url and re.search(r"\bopen\b", t):
        return [_call("open_url", url=url.group(0).rstrip(").,"))]

    m = re.search(r"\b(?:search (?:the web|online|google) for|look up|research|google) (.+)", t)
    if m:
        query = re.sub(r"\b(and )?(summari[sz]e|save).*$", "", m.group(1)).strip(" ,.;")
        return [_call("web_search", query=query or m.group(1))]

    if re.search(r"\b(downloaded|latest|newest|recent)\b", t) and re.search(
        r"\b(file|document|pdf|download)", t
    ):
        days = 1 if "yesterday" in t or "today" in t else 7
        args = {"folder": _folder_in(t, "Downloads"), "modified_within_days": days + 1, "limit": 5}
        if "pdf" in t:
            args["extensions"] = ["pdf"]
        elif "document" in t:
            args["extensions"] = ["pdf", "docx", "doc", "txt", "md", "xlsx", "pptx"]
        return [_call("find_files", **args)]

    m = re.search(r"\b(?:find|search for|where is) (?:the |my )?(?:file )?(.+?)"
                  r"(?: in (?:my )?(\w+))?$", t)
    if m and not re.search(r"\bweb\b", t):
        args = {"name_contains": m.group(1).strip(), "limit": 10}
        folder = _FOLDERS.get(m.group(2) or "")
        if folder:
            args["folder"] = folder
        return [_call("find_files", **args)]

    if re.search(r"\b(system info|battery|cpu|ram|memory usage|disk space|how is my laptop)\b", t):
        return [_call("system_info")]

    m = re.match(r"(?:please )?play (?:me )?(?:some |the )?(?:(song|track|artist|album|playlist)"
                 r" )?(.+?)(?: on (?:my )?spotify)?(?: on my (?:laptop|computer|pc))?$", t)
    if m and m.group(2) not in {"music", "it", "again", "something"}:
        kind = {"song": "track"}.get(m.group(1) or "track", m.group(1) or "track")
        if not m.group(1) and t.startswith(("play some ", "please play some ")):
            kind = "artist"  # "play some burna boy"
        return [_call("spotify_play", query=m.group(2), kind=kind)]
    media = [(r"\b(pause|stop) (?:the )?(music|song|spotify|playback)\b|^pause$", "play_pause"),
             (r"\b(resume|unpause)\b|^play(?: (?:music|it|again))?$", "play_pause"),
             (r"^(?:next|skip)(?: (?:song|track|this(?: song)?))?$"
              r"|\b(?:next|skip (?:this |the )?)(?:song|track)\b", "next"),
             (r"\b(previous|last) (?:song|track)\b|\bgo back a (?:song|track)\b", "previous"),
             (r"\b(volume up|turn (?:it|the volume|the music) up|louder)\b", "volume_up"),
             (r"\b(volume down|turn (?:it|the volume|the music) down|quieter)\b", "volume_down"),
             (r"\b(mute|unmute)\b", "mute")]
    for rx, action in media:
        if re.search(rx, t):
            args = {"action": action}
            if action.startswith("volume"):
                args["times"] = 5
            return [_call("media_control", **args)]

    if re.search(r"\block (?:my |the )?(?:laptop|computer|pc|screen)\b", t):
        return [_call("lock_screen")]

    if re.search(r"\b(my devices|which devices|devices online|is my laptop (?:on|online))\b", t):
        return [_call("list_devices")]

    m = re.match(r"(?:please )?(?:close|quit|exit|kill) (?:the )?([\w\. ]+?)(?: app)?"
                 r"(?: on my (?:laptop|computer|pc))?$", t)
    if m and m.group(1) not in {"it", "this", "that", "window", "the window"}:
        name = m.group(1).strip()
        return [_call("close_app", app=_APP_ALIASES.get(name, name))]

    m = re.search(r"\bopen (?:up )?(?:the )?([\w\. ]+?)(?: on my (?:laptop|computer|pc))?$", t)
    if m:
        name = m.group(1).strip()
        folder = _FOLDERS.get(name.replace("my ", "").replace(" folder", "").strip())
        if folder:
            return [_call("open_app", app="explorer", path=folder)]
        return [_call("open_app", app=_APP_ALIASES.get(name, name))]

    if re.fullmatch(r"(hi|hello|hey|good (morning|afternoon|evening))( there)?\W*\w*", t):
        return "greeting"
    return None


class RulesProvider:
    name = "rules"

    def __init__(self, assistant_name: str = "Lumen"):
        self.assistant_name = assistant_name

    async def health(self) -> dict:
        return {"ok": True, "model": "built-in rules"}

    async def chat(self, messages: list[dict], tools: list[dict]) -> ModelReply:
        allowed = {t["name"] for t in tools}
        last = messages[-1] if messages else {"role": "user", "content": ""}
        if last["role"] == "tool":
            return self._after_tools(messages, allowed)
        user_text = last.get("content", "")
        follow_up = _follow_up(messages, user_text)
        if follow_up and follow_up.name in allowed:
            return ModelReply(tool_calls=[follow_up], provider=self.name, model="rules")
        parsed = parse_command(user_text)
        if parsed == "greeting":
            return self._reply(f"Hi! I'm {self.assistant_name}. What would you like me to do?")
        if isinstance(parsed, list):
            calls = [c for c in parsed if c.name in allowed]
            if calls:
                return ModelReply(tool_calls=calls, provider=self.name, model="rules")
        return self._reply(
            "I couldn't match that to a command, and the local AI model isn't available to "
            "work it out. I can open projects and apps, find and organise files, take "
            "screenshots, run approved commands, search and read web pages, and remember things."
        )

    def _reply(self, text: str) -> ModelReply:
        return ModelReply(content=text, provider=self.name, model="rules")

    def _after_tools(self, messages: list[dict], allowed: set[str]) -> ModelReply:
        results = []
        for m in reversed(messages):
            if m["role"] != "tool":
                break
            results.append(m)
        results.reverse()
        user_text = next(
            (m.get("content", "") for m in reversed(messages) if m["role"] == "user"), ""
        )
        # Multi-step: "research X and save it" -> after the search, write a notes file.
        for r in results:
            data = _load(r.get("content", ""))
            if (r.get("name") == "web_search" and data.get("ok")
                    and re.search(r"\bsave\b", user_text, re.IGNORECASE)
                    and "write_file" in allowed and not _already_called(messages, "write_file")):
                query = data.get("query", "research")
                lines = [f"# {query}", "", "Search results gathered by the assistant "
                         "(unverified web content):", ""]
                for item in data.get("results", [])[:8]:
                    lines.append(f"- [{item.get('title')}]({item.get('url')})")
                    if item.get("snippet"):
                        lines.append(f"  {item['snippet']}")
                return ModelReply(
                    tool_calls=[_call("write_file", path=f"Research/{_slug(query)}.md",
                                      content="\n".join(lines) + "\n")],
                    provider=self.name, model="rules")
        # Multi-step: "find the file I downloaded and send it to me" -> send the newest match.
        for r in results:
            data = _load(r.get("content", ""))
            if (r.get("name") == "find_files" and data.get("ok") and data.get("files")
                    and re.search(r"\bsend\b", user_text, re.IGNORECASE)
                    and "send_file" in allowed and not _already_called(messages, "send_file")):
                return ModelReply(
                    tool_calls=[_call("send_file", path=data["files"][0]["path"])],
                    provider=self.name, model="rules")
        parts = []
        for r in results:
            data = _load(r.get("content", ""))
            summary = data.get("summary") or data.get("error") or r.get("content", "")[:300]
            parts.append(str(summary))
        return self._reply("\n\n".join(parts) if parts else "Done.")


_YES = re.compile(r"^(yes|yeah|yep|ok|okay|sure|go ahead|do it|please do|proceed|"
                  r"organi[sz]e (it|them)|apply( it)?)\b", re.IGNORECASE)


def _follow_up(messages: list[dict], user_text: str) -> ToolCall | None:
    """'go ahead' after an organise plan applies it."""
    if not _YES.match(user_text.strip()):
        return None
    for m in reversed(messages[:-1]):
        for c in m.get("tool_calls") or []:
            if c.get("name") == "organise_folder" and not (c.get("arguments") or {}).get("apply"):
                return _call("organise_folder", folder=c["arguments"].get("folder"), apply=True)
        if m["role"] == "user":
            break
    return None


def _load(text: str) -> dict:
    if isinstance(text, str) and text.startswith("UNTRUSTED DATA") and "<<<" in text:
        text = text.split("<<<", 1)[1].rsplit(">>>", 1)[0]
    try:
        data = json.loads(text)
        return data if isinstance(data, dict) else {}
    except (json.JSONDecodeError, TypeError):
        return {}


def _already_called(messages: list[dict], name: str) -> bool:
    for m in messages:
        for c in m.get("tool_calls") or []:
            if c.get("name") == name:
                return True
    return False

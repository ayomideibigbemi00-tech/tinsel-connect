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


_VOICE_PREFIX_RE = re.compile(
    r"^(?:(?:hey|ok|okay|hi)\s+)?(?:nova|nano|lumen|echo|assistant)\s*[,:\-!]?\s*",
    re.IGNORECASE,
)
_POLITE_PREFIX_RE = re.compile(
    r"^(?:(?:can|could|would|will) you\s+)?(?:please\s+)?",
    re.IGNORECASE,
)


def strip_voice_fillers(text: str) -> str:
    s = " ".join((text or "").split())
    s = _VOICE_PREFIX_RE.sub("", s)
    s = _POLITE_PREFIX_RE.sub("", s)
    return s.strip()


def parse_command(text: str) -> list[ToolCall] | str | None:
    """Return tool calls for a recognised command, a direct reply, or None."""
    cleaned = strip_voice_fillers(text)
    t = cleaned.lower().rstrip(".!?")
    text = cleaned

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

    if re.search(r"\b(screenshot|screen shot|screen capture|"
                 r"what(?:'s| is) on my screen|what error is on my screen|"
                 r"explain (?:this |the )?error on my screen|"
                 r"summari[sz]e what(?:'s| is) open(?: on my (?:laptop|screen|pc))?|"
                 r"look at my screen|describe my screen)\b", t):
        return [_call("screenshot")]

    if re.search(r"\brun (?:the |my )?tests?\b", t):
        m = re.search(r"\bin (?:the |my )?([\w\-]+)(?: project)?$", t)
        args = {"name": "tests"}
        if m and m.group(1) not in {"current", "python"}:
            args["project"] = m.group(1)
        return [_call("run_command", **args)]

    if re.search(r"\bundo (?:the )?(?:last )?(?:folder )?organi[sz](?:e|ation)\b", t):
        return [_call("undo_organise")]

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

    m = re.match(
        r"(?:show me |find |search for |get )?(?:some |a )?"
        r"(?:pictures?|photos?|images?) (?:of|for) (.+)",
        t,
    )
    if m and m.group(1).strip():
        return [_call("image_search", query=m.group(1).strip(), limit=3)]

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

    m = re.search(r"\b(?:find|search for|where is) (?:the |my )?(?:(file|document|folder) )?(.+?)"
                  r"(?: in (?:my )?(\w+))?$", t)
    if m and not re.search(r"\bweb\b", t):
        noun, target, loc = m.group(1), m.group(2).strip(), m.group(3)
        folder = _FOLDERS.get(loc or "")
        # Avoid hijacking general questions like "find out ..." or "where is my phone"
        # unless a file/document keyword or an approved folder is mentioned.
        if (noun or folder or "." in target) and not target.startswith(("out ", "how ", "why ")):
            args = {"name_contains": target, "limit": 10}
            if folder:
                args["folder"] = folder
            return [_call("find_files", **args)]

    if re.search(r"\b(system info|battery|cpu|ram|memory usage|disk space|how is my laptop)\b", t):
        return [_call("system_info")]

    m = re.match(r"(?:please )?(?:play|watch) (.+?) on youtube(?: on my (?:laptop|computer|pc))?$",
                 t)
    if m and m.group(1).strip():
        return [_call("play_youtube", query=m.group(1).strip())]

    t_no_dev = re.sub(r"\s+on my (?:laptop|computer|pc)$", "", t)
    m = re.match(r"(?:please )?(?:find and )?(?:play|watch) (?:the )?(?:(latest|newest|recent) )?"
                 r"(?:video|movie)(?: called| named)?(?: (.+))?$", t_no_dev)
    if m:
        q = (m.group(2) or m.group(1) or "").strip()
        args = {"query": q} if q else {}
        return [_call("play_video", **args)]

    m = re.match(r"(?:please )?(?:find|search for|list) (?:playable )?videos?"
                 r"(?: (?:called|named|matching) (.+?))?(?: on my (?:laptop|computer|pc))?$", t)
    if m:
        args = {"list_only": True}
        if m.group(1) and m.group(1).strip():
            args["query"] = m.group(1).strip()
        return [_call("play_video", **args)]

    if re.search(r"\b(?:what(?:'s| is) in|show|list) (?:my )?(?:spotify )?queue\b", t):
        return [_call("spotify_queue")]

    m = re.match(
        r"(?:remove|revoke|skip) (?:the )?(?:(?:song|track) )?(.+?)"
        r"(?: from (?:my |the )?(?:spotify )?queue| on (?:my )?spotify)?$",
        t_no_dev,
    )
    if m and m.group(1).strip() not in {"", "it", "this", "song", "track", "this song",
                                        "this track", "the song", "the track"}:
        if t_no_dev.startswith(("remove ", "revoke ")) or "queue" in t_no_dev or (
            t_no_dev.startswith("skip ") and len(m.group(1).split()) >= 1
        ):
            return [_call("spotify_queue", query=m.group(1).strip(), skip_if_playing=True)]

    m = re.match(
        r"(?:queue|add) (?:the )?(?:(?:song|songs|track|tracks) )?(.+?)"
        r"(?: to (?:my |the )?(?:spotify )?queue| on (?:my )?spotify)?$",
        t_no_dev,
    )
    if m and (t_no_dev.startswith("queue ") or "queue" in t_no_dev):
        songs = _split_song_queue(m.group(1).strip())
        if songs:
            return [_call("spotify_play", query=s, kind="track", queue=True) for s in songs[:5]]

    m = re.match(r"(?:please )?play (?:me )?(?:(some) |the )?(?:(song|track|artist|album|playlist)"
                 r" )?(.+?)( on (?:my )?spotify)?(?: on my (?:laptop|computer|pc))?$", t)
    if m and m.group(3) not in {"music", "it", "again", "something"}:
        some, explicit_kind, query, on_spotify = m.group(1), m.group(2), m.group(3), m.group(4)
        not_music = ("a game", "game", "games", "chess", "with ", "video", "youtube")
        if (explicit_kind or some or on_spotify) or not query.startswith(not_music):
            kind = {"song": "track"}.get(explicit_kind or "track", explicit_kind or "track")
            if not explicit_kind and some:
                kind = "artist"  # "play some burna boy"
            return [_call("spotify_play", query=query, kind=kind)]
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

    m = re.search(r"\b(?:set )?(?:the )?volume(?: to)? (\d{1,3})\s*%?\b", t)
    if m:
        return [_call("set_volume", level=max(0, min(100, int(m.group(1)))))]

    m = re.search(r"\b(?:set )?(?:the )?(?:screen )?brightness(?: to)? (\d{1,3})\s*%?\b", t)
    if m:
        return [_call("set_brightness", level=max(0, min(100, int(m.group(1)))))]

    if re.search(r"\b(put (?:my |the )?(?:laptop|computer|pc) to sleep|sleep (?:my |the )?"
                 r"(?:laptop|computer|pc))\b", t):
        return [_call("sleep_device")]

    if re.search(r"\b(shut ?down|power off|turn off) (?:my |the )?(?:laptop|computer|pc)\b", t):
        return [_call("shutdown_device")]

    if re.search(r"\bkeep (?:my |the )?(?:laptop|computer|pc) awake\b|\bprevent sleep\b", t):
        return [_call("keep_awake", enabled=True)]

    if re.search(r"\b(allow sleep|stop keeping (?:my |the )?(?:laptop|computer|pc) awake|"
                 r"restore normal sleep)\b", t):
        return [_call("keep_awake", enabled=False)]

    if re.search(r"\b(list|show|what) (?:open )?windows\b|\bwhat windows are open\b", t):
        return [_call("list_open_windows")]

    m = re.match(r"(?:please )?(focus|switch to|minimi[sz]e|maximi[sz]e|restore) "
                 r"(?:the )?([\w\. ]+?)(?: window)?(?: on my (?:laptop|computer|pc))?$", t)
    if m:
        verb = {"switch to": "focus", "minimise": "minimize", "maximise": "maximize"}.get(
            m.group(1), m.group(1))
        name = m.group(2).strip()
        return [_call("window_control", app=_APP_ALIASES.get(name, name), action=verb)]

    if re.search(r"\b(?:get|read|show|what(?:'s| is) on)(?: my| the)?(?: laptop)? clipboard\b", t):
        return [_call("get_clipboard")]

    m = re.match(r"(?:please )?(?:copy to clipboard|set clipboard(?: to)?)\s*:?\s+(.+)",
                 text.strip(), re.IGNORECASE | re.DOTALL)
    if m and m.group(1).strip():
        return [_call("set_clipboard", text=m.group(1).strip())]

    m = re.match(r"(?:please )?wake(?: up)? (?:my |the )?(.+?)$", t)
    if m:
        target = m.group(1).strip()
        args = {} if target in {"laptop", "computer", "pc"} else {"device": target}
        return [_call("wake_device", **args)]

    m = re.match(r"(?:please )?remind me in (\d+(?:\.\d+)?)\s*(min|mins|minute|minutes|hour|hours|"
                 r"hr|hrs)\s+(?:to\s+)?(.+)", text.strip(), re.IGNORECASE)
    if m:
        val = float(m.group(1))
        if m.group(2).lower().startswith(("h",)):
            val *= 60.0
        return [_call("create_schedule", prompt=m.group(3).strip(), delay_minutes=val,
                      kind="reminder")]

    m = re.match(r"(?:please )?remind me (?:every day |daily )?at (\d{1,2}:\d{2})\s+(?:to\s+)?(.+)",
                 text.strip(), re.IGNORECASE)
    if m:
        return [_call("create_schedule", prompt=m.group(2).strip(), daily_time=m.group(1),
                      kind="reminder")]

    if re.search(r"\b(list|show|my) (?:active )?(reminders|schedules|scheduled actions)\b", t):
        return [_call("list_schedules")]

    m = re.search(r"\b(turn|switch) (on|off) (?:the )?(dark mode|light mode|bluetooth|"
                  r"wi-?fi|do not disturb|dnd|focus assist)\b", t)
    if m:
        on = m.group(2) == "on"
        raw = m.group(3)
        if raw == "light mode":
            setting, on = "dark_mode", not on
        elif raw == "dark mode":
            setting = "dark_mode"
        elif raw == "bluetooth":
            setting = "bluetooth"
        elif raw in {"wifi", "wi-fi"}:
            setting = "wifi"
        else:
            setting = "dnd"
        return [_call("system_toggle", setting=setting, enabled=on)]

    if re.search(r"\b(list|show|what) audio (?:output )?devices\b", t):
        return [_call("set_audio_output")]

    m = re.match(r"(?:please )?(?:switch|set|change) (?:the )?audio(?: output)? to (.+?)"
                 r"(?: on my (?:laptop|computer|pc))?$", t)
    if m and m.group(1).strip():
        return [_call("set_audio_output", device_name=m.group(1).strip())]

    m = re.match(
        r"(?:please )?(?:notify|send notification to)(?: my| the)?(?: laptop)?\s*:?\s+(.+)",
        text.strip(), re.IGNORECASE,
    )
    if m and m.group(1).strip():
        return [_call("notify", title="Lumen", message=m.group(1).strip())]

    if re.search(r"\block (?:my |the )?(?:laptop|computer|pc|screen)\b", t):
        return [_call("lock_screen")]

    if re.search(r"\b(my devices|which devices|devices online|is my laptop (?:on|online))\b", t):
        return [_call("list_devices")]

    m = re.match(r"(?:please )?(?:(force) )?(?:close|quit|exit|kill) (?:the )?([\w\. ]+?)(?: app)?"
                 r"(?: on my (?:laptop|computer|pc))?$", t)
    if m and m.group(2) not in {"it", "this", "that", "window", "the window"}:
        name = m.group(2).strip()
        args = {"app": _APP_ALIASES.get(name, name)}
        if m.group(1):
            args["force"] = True
        return [_call("close_app", **args)]

    m = re.match(r"(?:please |can you )?uninstall (?:the )?([\w\. \-]+?)(?: app)?"
                 r"(?: on my (?:laptop|computer|pc))?$", t)
    if m and m.group(1).strip():
        return [_call("uninstall_app", app=m.group(1).strip())]

    m = re.match(r"(?:please |can you )?update (?:all (?:my |the )?apps|my apps|apps|"
                 r"(?:the )?([\w\. \-]+?)(?: app)?)(?: on my (?:laptop|computer|pc))?$", t)
    if m:
        args = {"app": m.group(1).strip()} if m.group(1) and m.group(1).strip() else {}
        return [_call("update_apps", **args)]

    m = re.match(r"(?:please |can you )?(?:download|install) (?:the )?([\w\. \-]+?)(?: app)?"
                 r"(?: from (?:the )?microsoft store)?(?: on my (?:laptop|computer|pc))?$", t)
    if m and not URL_RE.search(text):
        target = m.group(1).strip()
        if target and target not in {"it", "this", "that", "file", "the file"}:
            return [_call("install_app", app=target)]

    m = re.match(r"(?:please |can you )?(?:open|launch|start) (?:up )?(?:the )?([\w\. \-]+?)"
                 r"(?: on my (?:laptop|computer|pc))?$", t)
    if m:
        name = m.group(1).strip()
        if re.fullmatch(r"(?:a\s+)?new\s+(?:browser\s+)?(?:window|tab)", name):
            return [_call("open_app", app="browser")]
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
        # Built-in Q&A fallback when no local AI model is installed: search the web
        # for questions and display the top answers cleanly in chat.
        q = strip_voice_fillers(user_text)
        if q and "web_search" in allowed and _looks_like_question(q):
            return ModelReply(tool_calls=[_call("web_search", query=q[:200], limit=5)],
                              provider=self.name, model="rules")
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
            if r.get("name") == "web_search" and data.get("ok") and data.get("results"):
                lines = [f"Web results for '{data.get('query', '')}':"]
                for item in data["results"][:5]:
                    title = item.get("title") or item.get("url") or ""
                    snippet = item.get("snippet") or ""
                    url = item.get("url") or ""
                    entry = f"- {title}"
                    if snippet:
                        entry += f": {snippet[:220]}"
                    if url:
                        entry += f" ({url})"
                    lines.append(entry)
                parts.append("\n".join(lines))
                continue
            summary = data.get("summary") or data.get("error") or r.get("content", "")[:300]
            parts.append(str(summary))
        return self._reply("\n\n".join(parts) if parts else "Done.")


_QUESTION_RE = re.compile(
    r"^(who|what|when|where|why|how|which|is|are|was|were|do|does|did|can|could|should|"
    r"explain|define|tell me about)\b",
    re.IGNORECASE,
)


def _split_song_queue(raw: str) -> list[str]:
    """Split a multi-song queue request without breaking artist pairs like 'Dido and Eminem'."""
    if not raw:
        return []
    if "," in raw or ";" in raw:
        parts = [re.sub(r"^(?:and|then)\s+", "", p.strip(), flags=re.IGNORECASE)
                 for p in re.split(r"[,;]+", raw)]
        return [p for p in parts if p]
    # Split on ' and ' only when both sides look like separate '<song> by <artist>' entries,
    # or on explicit ' then ' / ' also '.
    parts = re.split(r"\s+(?:and then|then|also)\s+", raw, flags=re.IGNORECASE)
    out: list[str] = []
    for chunk in parts:
        # Look for '<song1> by <artist1> and <song2> by <artist2>'
        if chunk.lower().count(" by ") >= 2 and " and " in chunk.lower():
            # Split at each ' and ' that has a ' by ' before it and a ' by ' after it
            tokens = re.split(r"\s+and\s+", chunk, flags=re.IGNORECASE)
            cur = tokens[0].strip()
            for nxt in tokens[1:]:
                nxt = nxt.strip()
                if " by " in cur.lower() and " by " in nxt.lower():
                    out.append(cur)
                    cur = nxt
                else:
                    cur = f"{cur} and {nxt}"
            if cur:
                out.append(cur)
        elif chunk.strip():
            out.append(chunk.strip())
    return out


def _looks_like_question(text: str) -> bool:
    s = text.strip()
    return (s.endswith("?") or bool(_QUESTION_RE.match(s))) and len(s.split()) >= 2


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

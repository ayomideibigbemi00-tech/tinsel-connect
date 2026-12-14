"""HTTP + WebSocket API, and the web app (PWA) for the phone and laptop."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import html
import json
import logging
import secrets
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
from fastapi import Depends, FastAPI, Header, HTTPException, Request, WebSocket
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.websockets import WebSocketDisconnect

from .. import __version__
from ..common import protocol
from . import tools as tool_catalog
from .auth import AuthService, PairingError
from .config import HubConfig
from .db import Database
from .devices import AgentConnection, DeviceManager
from .engine import Engine, _public_tool_msg
from .events import EventBus
from .files import FileStore
from .hub_tools import HubTools
from .memory import CATEGORIES, MemoryStore
from .models import ModelProvider, build_provider
from .spotify import SpotifyClient, SpotifyError
from .tasks import TaskService
from .voice import Transcriber, VoiceUnavailable
from .web import WebClient

log = logging.getLogger(__name__)
STATIC_DIR = Path(__file__).parent / "static"
FILE_URL_TTL_S = 3600


class RedactQuery(logging.Filter):
    """Keep one-time codes (Spotify sign-in) out of the access log."""

    SENSITIVE = ("/api/spotify/callback", "/api/files/")

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple) and len(args) >= 3 and isinstance(args[2], str):
            path = args[2]
            if path.startswith(self.SENSITIVE) and "?" in path:
                record.args = (*args[:2], path.split("?", 1)[0] + "?[redacted]", *args[3:])
        return True


class Hub:
    """Wires the components together. Tests build one with a fake model."""

    def __init__(self, cfg: HubConfig, model: ModelProvider | None = None,
                 web: WebClient | None = None, db: Database | None = None):
        cfg.ensure_dirs()
        self.cfg = cfg
        self.db = db or Database(cfg.db_path)
        self.bus = EventBus()
        self.auth = AuthService(self.db, cfg.pairing_code_ttl_s)
        self.memory = MemoryStore(self.db)
        self.devices = DeviceManager(self.db, self.bus)
        self.files = FileStore(self.db, cfg.files_dir)
        self.web = web or WebClient(cfg.web_timeout_s, cfg.web_max_bytes, cfg.web_max_chars)
        self.spotify = SpotifyClient(self.db)
        self.hub_tools = HubTools(self.memory, self.web, self.devices, self.spotify)
        self.tasks = TaskService(self.db, self.bus, self.devices, self.files, self.hub_tools,
                                 cfg.default_task_timeout_s, cfg.offline_queue_s)
        self.model = model or build_provider(cfg)
        self.engine = Engine(cfg, self.db, self.memory, self.model, self.tasks, self.devices,
                             self.bus)
        self.voice = Transcriber(cfg.whisper_model, cfg.whisper_device)
        secret = self.db.get_setting("_file_url_secret")
        if not secret:
            secret = secrets.token_hex(32)
            self.db.set_setting("_file_url_secret", secret)
        self._file_secret = secret.encode()

    def sign_file(self, fid: str, expires: int | None = None) -> str:
        expires = expires or int(time.time()) + FILE_URL_TTL_S
        sig = hmac.new(self._file_secret, f"{fid}:{expires}".encode(), hashlib.sha256)
        return f"/api/files/{fid}/raw?exp={expires}&sig={sig.hexdigest()}"

    def check_file_sig(self, fid: str, exp: int, sig: str) -> bool:
        if exp < time.time():
            return False
        good = hmac.new(self._file_secret, f"{fid}:{exp}".encode(), hashlib.sha256).hexdigest()
        return hmac.compare_digest(good, sig)


# ---- request bodies -------------------------------------------------------------------
class PairBody(BaseModel):
    code: str = Field(max_length=20)
    platform: str = Field(default="", max_length=40)


class CodeBody(BaseModel):
    kind: str = Field(pattern="^(agent|client)$")
    name: str = Field(default="", max_length=60)


class TextBody(BaseModel):
    text: str = Field(min_length=1, max_length=8000)


class TitleBody(BaseModel):
    title: str = Field(min_length=1, max_length=120)


class NameBody(BaseModel):
    name: str = Field(min_length=1, max_length=60)


class MemoryBody(BaseModel):
    content: str = Field(min_length=1, max_length=2000)
    category: str = "personal"
    project: str | None = Field(default=None, max_length=80)


class MemoryPatch(BaseModel):
    content: str | None = Field(default=None, max_length=2000)
    category: str | None = None
    project: str | None = Field(default=None, max_length=80)


class SettingsBody(BaseModel):
    assistant_name: str | None = Field(default=None, max_length=30)
    user_name: str | None = Field(default=None, max_length=60)
    persona: str | None = Field(default=None, max_length=1000)
    trusted_tools: list[str] | None = None
    speak_replies: bool | None = None
    voice_engine: str | None = Field(default=None, pattern="^(laptop|phone)$")
    spotify_client_id: str | None = Field(default=None, pattern="^([0-9a-f]{32})?$")


class OriginBody(BaseModel):
    origin: str = Field(max_length=200)


SETTING_KEYS = ("assistant_name", "user_name", "persona", "trusted_tools", "speak_replies",
                "voice_engine", "spotify_client_id")


def create_app(cfg: HubConfig | None = None, hub: Hub | None = None) -> FastAPI:
    from .config import load_config

    hub = hub or Hub(cfg or load_config())

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        access = logging.getLogger("uvicorn.access")
        if not any(isinstance(f, RedactQuery) for f in access.filters):
            access.addFilter(RedactQuery())
        interrupted = hub.tasks.recover_after_restart()
        if interrupted:
            log.warning("Marked %d interrupted tasks as failed after restart", len(interrupted))
            hub.engine.fail_interrupted(interrupted)
        stop = asyncio.Event()

        async def housekeeping():
            while not stop.is_set():
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(stop.wait(), 60)
                hub.voice.unload_if_idle()

        hk = asyncio.create_task(housekeeping())
        yield
        stop.set()
        hk.cancel()

    app = FastAPI(title="Tinsel Connect hub", version=__version__, lifespan=lifespan,
                  docs_url=None, redoc_url=None, openapi_url=None)
    app.state.hub = hub

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        response.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; img-src 'self' blob: data:; media-src 'self' blob:; "
            "style-src 'self'; script-src 'self'; connect-src 'self'; frame-ancestors 'none'",
        )
        if request.url.path.startswith("/api/"):
            response.headers.setdefault("Cache-Control", "no-store")
        return response

    # ---- auth dependency -------------------------------------------------------------
    def client(authorization: str = Header(default="")) -> dict:
        token = authorization.removeprefix("Bearer ").strip()
        device = hub.auth.verify(token, kind="client")
        if not device:
            raise HTTPException(401, "Not paired or token revoked")
        return device

    # ---- public ------------------------------------------------------------------------
    @app.get("/api/health")
    async def health():
        return {"ok": True, "product": hub.cfg.product_name, "version": __version__}

    @app.post("/api/pair")
    async def pair(body: PairBody):
        try:
            return hub.auth.redeem(body.code, body.platform)
        except PairingError as exc:
            raise HTTPException(400, str(exc)) from exc

    # ---- me / settings -------------------------------------------------------------------
    @app.get("/api/me")
    async def me(dev: dict = Depends(client)):
        return {"device": {"id": dev["id"], "name": dev["name"]},
                "product_name": hub.cfg.product_name, "settings": _settings(hub)}

    @app.get("/api/settings")
    async def get_settings(dev: dict = Depends(client)):
        return _settings(hub)

    @app.put("/api/settings")
    async def put_settings(body: SettingsBody, dev: dict = Depends(client)):
        data = body.model_dump(exclude_none=True)
        if "trusted_tools" in data:
            allowed = {t.name for t in tool_catalog.TOOLS if t.risk == tool_catalog.CONFIRM}
            bad = set(data["trusted_tools"]) - allowed
            if bad:
                raise HTTPException(400, f"These actions cannot be trusted: {sorted(bad)}")
        for key, value in data.items():
            hub.db.set_setting(key, value.strip() if isinstance(value, str) else value)
        hub.db.audit(dev["id"], "settings_changed", keys=sorted(data))
        settings = _settings(hub)
        hub.bus.publish("settings", settings=settings)
        return settings

    # ---- devices -----------------------------------------------------------------------
    @app.get("/api/devices")
    async def devices(dev: dict = Depends(client)):
        out = []
        for d in hub.auth.list_devices():
            if d["revoked"]:
                continue
            d["online"] = hub.devices.is_online(d["id"]) if d["kind"] == "agent" else None
            d["this_device"] = d["id"] == dev["id"]
            out.append(d)
        return out

    @app.post("/api/pairing-codes")
    async def new_code(body: CodeBody, dev: dict = Depends(client)):
        code = hub.auth.create_pairing_code(body.kind, body.name, actor=dev["id"])
        return {"code": code, "expires_in_s": hub.cfg.pairing_code_ttl_s}

    @app.patch("/api/devices/{device_id}")
    async def rename_device(device_id: str, body: NameBody, dev: dict = Depends(client)):
        if not hub.auth.rename(device_id, body.name, dev["id"]):
            raise HTTPException(404, "No such device")
        return {"ok": True}

    @app.delete("/api/devices/{device_id}")
    async def revoke_device(device_id: str, dev: dict = Depends(client)):
        if not hub.auth.revoke(device_id, dev["id"]):
            raise HTTPException(404, "No such device")
        conn = hub.devices.connections.get(device_id)
        if conn:
            await conn.close(protocol.CLOSE_UNAUTHORISED)
        return {"ok": True}

    # ---- conversations ----------------------------------------------------------------
    @app.get("/api/conversations")
    async def list_conversations(dev: dict = Depends(client)):
        return hub.memory.list_conversations()

    @app.post("/api/conversations")
    async def create_conversation(dev: dict = Depends(client)):
        return hub.memory.create_conversation()

    @app.get("/api/conversations/{cid}")
    async def get_conversation(cid: str, dev: dict = Depends(client)):
        conv = hub.memory.get_conversation(cid)
        if not conv:
            raise HTTPException(404, "No such conversation")
        msgs = [_public_tool_msg(m) if m["role"] == "tool" else m
                for m in hub.memory.messages(cid)]
        tasks = hub.tasks.list(limit=200, conversation_id=cid)
        return {**conv, "messages": msgs, "tasks": [_task_out(hub, t) for t in tasks]}

    @app.patch("/api/conversations/{cid}")
    async def rename_conversation(cid: str, body: TitleBody, dev: dict = Depends(client)):
        hub.memory.rename_conversation(cid, body.title)
        return {"ok": True}

    @app.delete("/api/conversations/{cid}")
    async def delete_conversation(cid: str, dev: dict = Depends(client)):
        await hub.engine.stop(cid)
        if not hub.memory.delete_conversation(cid):
            raise HTTPException(404, "No such conversation")
        hub.db.audit(dev["id"], "conversation_deleted", conversation_id=cid)
        return {"ok": True}

    @app.post("/api/conversations/{cid}/messages", status_code=202)
    async def post_message(cid: str, body: TextBody, dev: dict = Depends(client)):
        if not hub.memory.get_conversation(cid):
            raise HTTPException(404, "No such conversation")
        return await hub.engine.post_user_message(cid, body.text, dev["id"])

    @app.post("/api/conversations/{cid}/stop")
    async def stop_turn(cid: str, dev: dict = Depends(client)):
        return {"stopped": await hub.engine.stop(cid)}

    # ---- tasks and approvals --------------------------------------------------------------
    @app.get("/api/tasks")
    async def list_tasks(status: str | None = None, limit: int = 100,
                         dev: dict = Depends(client)):
        return [_task_out(hub, t) for t in hub.tasks.list(max(1, min(limit, 500)), status)]

    @app.get("/api/tasks/{tid}")
    async def get_task(tid: str, dev: dict = Depends(client)):
        task = hub.tasks.get(tid)
        if not task:
            raise HTTPException(404, "No such task")
        return {**_task_out(hub, task), "events": hub.tasks.events(tid)}

    @app.post("/api/tasks/{tid}/approve")
    async def approve(tid: str, dev: dict = Depends(client)):
        try:
            return _task_out(hub, await hub.engine.decide(tid, True, dev["id"]))
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.post("/api/tasks/{tid}/reject")
    async def reject(tid: str, dev: dict = Depends(client)):
        try:
            return _task_out(hub, await hub.engine.decide(tid, False, dev["id"]))
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.post("/api/tasks/{tid}/cancel")
    async def cancel(tid: str, dev: dict = Depends(client)):
        task = hub.tasks.get(tid)
        if task and task["status"] == "awaiting_approval":
            await hub.engine.decide(tid, False, dev["id"])  # cancelling a request = declining
            return {"ok": True}
        if not await hub.tasks.cancel(tid, dev["id"]):
            raise HTTPException(409, "That task has already finished.")
        return {"ok": True}

    @app.get("/api/tools")
    async def list_tools(dev: dict = Depends(client)):
        return [{"name": t.name, "description": t.description, "where": t.where,
                 "risk": t.risk} for t in tool_catalog.TOOLS]

    # ---- memory -------------------------------------------------------------------------
    @app.get("/api/memories")
    async def list_memories(category: str | None = None, q: str | None = None,
                            dev: dict = Depends(client)):
        if q:
            return hub.memory.search_memories(q, 50)
        return hub.memory.list_memories(category)

    @app.post("/api/memories")
    async def add_memory(body: MemoryBody, dev: dict = Depends(client)):
        try:
            return hub.memory.add_memory(body.content, body.category, body.project)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    @app.patch("/api/memories/{mid}")
    async def edit_memory(mid: str, body: MemoryPatch, dev: dict = Depends(client)):
        if body.category and body.category not in CATEGORIES:
            raise HTTPException(400, "Unknown category")
        try:
            mem = hub.memory.update_memory(mid, body.content, body.category, body.project)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        if not mem:
            raise HTTPException(404, "No such memory")
        return mem

    @app.delete("/api/memories/{mid}")
    async def delete_memory(mid: str, dev: dict = Depends(client)):
        if not hub.memory.delete_memory(mid):
            raise HTTPException(404, "No such memory")
        hub.db.audit(dev["id"], "memory_deleted", memory_id=mid)
        return {"ok": True}

    @app.get("/api/documents")
    async def list_documents(q: str | None = None, dev: dict = Depends(client)):
        return hub.memory.search_documents(q, 30) if q else hub.memory.list_documents()

    @app.delete("/api/documents/{did}")
    async def delete_document(did: str, dev: dict = Depends(client)):
        if not hub.memory.delete_document(did):
            raise HTTPException(404, "No such document")
        return {"ok": True}

    # ---- files -----------------------------------------------------------------------------
    @app.get("/api/files")
    async def list_files(dev: dict = Depends(client)):
        return [{**f, "url": hub.sign_file(f["id"])} for f in hub.files.list()]

    @app.get("/api/files/{fid}/raw")
    async def raw_file(fid: str, exp: int = 0, sig: str = "", download: int = 0):
        # Signed, expiring links so <img> tags work without exposing the bearer token.
        if not hub.check_file_sig(fid, exp, sig):
            raise HTTPException(403, "Link expired")
        row = hub.files.get(fid)
        if not row or not hub.files.path(row).exists():
            raise HTTPException(404, "No such file")
        inline = row["mime"].startswith("image/") and row["mime"] != "image/svg+xml"
        return FileResponse(hub.files.path(row), media_type=row["mime"], filename=row["name"],
                            content_disposition_type="inline" if inline and not download
                            else "attachment")

    @app.delete("/api/files/{fid}")
    async def delete_file(fid: str, dev: dict = Depends(client)):
        if not hub.files.delete(fid):
            raise HTTPException(404, "No such file")
        return {"ok": True}

    # ---- voice -------------------------------------------------------------------------------
    @app.post("/api/voice/transcribe")
    async def transcribe(request: Request, dev: dict = Depends(client)):
        if not Transcriber.available():
            raise HTTPException(501, "Speech-to-text isn't installed on the laptop; using the "
                                     "phone's recognition instead.")
        body = await request.body()
        if not body:
            raise HTTPException(400, "No audio received")
        if len(body) > hub.cfg.max_upload_bytes:
            raise HTTPException(413, "Recording too long")
        try:
            return await hub.voice.transcribe(body, request.headers.get("content-type", ""))
        except VoiceUnavailable as exc:
            raise HTTPException(501, str(exc)) from exc
        except Exception as exc:  # report it; the app then falls back to the phone
            log.exception("speech-to-text failed")
            raise HTTPException(503, f"Laptop speech-to-text failed ({exc.__class__.__name__}). "
                                     "Using the phone's recognition instead.") from exc

    # ---- Spotify -------------------------------------------------------------------------
    @app.post("/api/spotify/login")
    async def spotify_login(body: OriginBody, dev: dict = Depends(client)):
        try:
            return {"url": hub.spotify.login_url(body.origin)}
        except SpotifyError as exc:
            raise HTTPException(400, str(exc)) from exc

    @app.post("/api/spotify/disconnect")
    async def spotify_disconnect(dev: dict = Depends(client)):
        hub.spotify.disconnect()
        hub.db.audit(dev["id"], "spotify_disconnected")
        return hub.spotify.status()

    @app.get("/api/spotify/callback", response_class=HTMLResponse)
    async def spotify_callback(state: str = "", code: str = "", error: str = ""):
        # Public: Spotify redirects the browser here. The one-time state ties it to a
        # sign-in a paired device started in the last 10 minutes.
        if error or not code or not state:
            message = "Spotify sign-in was cancelled."
        else:
            try:
                await hub.spotify.finish_login(code[:2000], state[:200])
                hub.db.audit("spotify", "spotify_connected")
                message = "Spotify is connected. You can go back to the app."
            except SpotifyError as exc:
                message = str(exc)
            except httpx.HTTPError:
                message = "Couldn't reach Spotify. Try again."
        return HTMLResponse(
            "<!doctype html><meta name=viewport content='width=device-width'>"
            "<title>Spotify</title><body>"
            f"<p>{html.escape(message)}</p><p><a href='/'>Back to the app</a></p>")

    # ---- status and audit ----------------------------------------------------------------
    @app.get("/api/status")
    async def status(dev: dict = Depends(client)):
        return {"model": await hub.model.health(), "voice_installed": Transcriber.available(),
                "devices_online": len(hub.devices.connections), "resources": _resources(),
                "provider": hub.model.name}

    @app.get("/api/audit")
    async def audit(limit: int = 100, dev: dict = Depends(client)):
        rows = hub.db.all("SELECT * FROM audit_log ORDER BY id DESC LIMIT ?",
                          (max(1, min(limit, 500)),))
        for r in rows:
            r["detail"] = json.loads(r.pop("detail_json") or "{}")
        return rows

    # ---- websockets -------------------------------------------------------------------------
    @app.websocket("/ws/client")
    async def ws_client(ws: WebSocket):
        await ws.accept()
        try:
            first = await asyncio.wait_for(ws.receive_json(), 10)
        except (TimeoutError, WebSocketDisconnect, ValueError):
            await ws.close(protocol.CLOSE_PROTOCOL)
            return
        dev = hub.auth.verify(first.get("token") if isinstance(first, dict) else None, "client")
        if not dev:
            await ws.close(protocol.CLOSE_UNAUTHORISED)
            return
        queue = hub.bus.subscribe()
        await ws.send_json({"type": "ready", "device_id": dev["id"]})

        async def pump():
            while True:
                event = await queue.get()
                if event.get("type") in {"task", "approval"} and event.get("task"):
                    event = {**event, "task": _task_out(hub, event["task"])}
                await ws.send_json(_jsonable(event))

        sender = asyncio.create_task(pump())
        try:
            while True:
                msg = await ws.receive_json()
                if isinstance(msg, dict) and msg.get("type") == "ping":
                    await ws.send_json({"type": "pong"})
        except (WebSocketDisconnect, ValueError, RuntimeError):
            pass
        finally:
            sender.cancel()
            hub.bus.unsubscribe(queue)

    @app.websocket("/ws/agent")
    async def ws_agent(ws: WebSocket):
        await ws.accept()
        try:
            hello = await asyncio.wait_for(ws.receive_json(), 10)
        except (TimeoutError, WebSocketDisconnect, ValueError):
            await ws.close(protocol.CLOSE_PROTOCOL)
            return
        if not isinstance(hello, dict) or hello.get("type") != "hello":
            await ws.close(protocol.CLOSE_PROTOCOL)
            return
        dev = hub.auth.verify(hello.get("token"), "agent")
        if not dev:
            await ws.close(protocol.CLOSE_UNAUTHORISED)
            return
        info = hello.get("info") if isinstance(hello.get("info"), dict) else {}
        if len(json.dumps(info, default=str)) > 20_000:
            info = {}
        caps = [c for c in hello.get("capabilities", []) if isinstance(c, str)][:100]
        send_lock = asyncio.Lock()

        async def send_json(data: dict) -> None:
            async with send_lock:
                await ws.send_json(data)

        conn = AgentConnection(device_id=dev["id"], name=dev["name"], send_json=send_json,
                               close=ws.close, capabilities=caps, info=info)
        await hub.devices.register(conn)
        await send_json({"type": "welcome", "device_id": dev["id"], "device_name": dev["name"],
                         "protocol": protocol.PROTOCOL_VERSION})
        try:
            while True:
                frame = await ws.receive_json()
                if isinstance(frame, dict):
                    hub.devices.handle_frame(conn, frame)
        except (WebSocketDisconnect, ValueError, RuntimeError):
            pass
        finally:
            await hub.devices.unregister(conn)

    # ---- the web app --------------------------------------------------------------------
    @app.get("/")
    async def index():
        return FileResponse(STATIC_DIR / "index.html", headers={"Cache-Control": "no-cache"})

    @app.get("/sw.js")
    async def service_worker():
        return FileResponse(STATIC_DIR / "sw.js", media_type="text/javascript",
                            headers={"Cache-Control": "no-cache"})

    @app.get("/manifest.webmanifest")
    async def manifest():
        name = hub.db.get_setting("assistant_name") or hub.cfg.assistant_name
        data = json.loads((STATIC_DIR / "manifest.webmanifest").read_text(encoding="utf-8"))
        data["short_name"] = name
        return Response(json.dumps(data), media_type="application/manifest+json")

    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

    @app.exception_handler(Exception)
    async def unhandled(request: Request, exc: Exception):
        log.exception("unhandled error on %s", request.url.path)
        return JSONResponse({"detail": "Internal error"}, status_code=500)

    return app


def _settings(hub: Hub) -> dict[str, Any]:
    out = {k: hub.db.get_setting(k) for k in SETTING_KEYS}
    out["assistant_name"] = out["assistant_name"] or hub.cfg.assistant_name
    out["trusted_tools"] = out["trusted_tools"] or []
    out["speak_replies"] = bool(out["speak_replies"])
    out["voice_engine"] = out["voice_engine"] or "laptop"
    out["spotify_client_id"] = out["spotify_client_id"] or ""
    out["spotify"] = hub.spotify.status()
    out["trustable_tools"] = [{"name": t.name, "description": t.description}
                              for t in tool_catalog.TOOLS if t.risk == tool_catalog.CONFIRM]
    return out


def _task_out(hub: Hub, task: dict) -> dict:
    task = dict(task)
    result = task.get("result") or {}
    if isinstance(result, dict) and result.get("shared_files"):
        task["result"] = {**result, "shared_files": [
            {**f, "url": hub.sign_file(f["file_id"])} for f in result["shared_files"]]}
    return task


def _jsonable(event: dict) -> dict:
    return json.loads(json.dumps(event, default=str))


def _resources() -> dict:
    try:
        import psutil
    except ImportError:
        return {}
    proc = psutil.Process()
    return {"hub_rss_mb": round(proc.memory_info().rss / 1e6, 1),
            "system_cpu_percent": psutil.cpu_percent(interval=None),
            "system_ram_percent": psutil.virtual_memory().percent}

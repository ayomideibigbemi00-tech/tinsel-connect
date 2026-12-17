"""HTTP + WebSocket API, and the web app (PWA) for the phone and laptop."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import hmac
import html
import json
import logging
import secrets
import sqlite3
import tempfile
import time
from contextlib import asynccontextmanager
from datetime import datetime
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
from .devices import AgentConnection, DeviceManager, DeviceOffline
from .engine import Engine, _public_tool_msg
from .events import EventBus
from .files import FileStore
from .hub_tools import HubTools
from .memory import CATEGORIES, MemoryStore
from .models import ModelProvider, build_provider
from .push import PushService, PushUnavailable
from .scheduler import ScheduleService
from .spotify import SpotifyClient, SpotifyError
from .tasks import TaskService
from .voice import Transcriber, VoiceUnavailable
from .web import WebClient

log = logging.getLogger(__name__)
STATIC_DIR = Path(__file__).parent / "static"
STATIC_BETA_DIR = Path(__file__).parent / "static_beta"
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
        self.push = PushService(self.db)
        self.schedules = ScheduleService(self.db, self.memory, self.bus, self.push)
        self.model = model or build_provider(cfg)
        self.hub_tools = HubTools(self.memory, self.web, self.devices, self.spotify,
                                  self.schedules, model=self.model, files=self.files)
        self.tasks = TaskService(self.db, self.bus, self.devices, self.files, self.hub_tools,
                                 cfg.default_task_timeout_s, cfg.offline_queue_s)
        self.engine = Engine(cfg, self.db, self.memory, self.model, self.tasks, self.devices,
                             self.bus, self.push)
        self.schedules.bind_engine(self.engine)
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


class ScheduleBody(BaseModel):
    prompt: str = Field(min_length=1, max_length=1000)
    kind: str = Field(default="reminder", pattern="^(reminder|command)$")
    delay_minutes: float | None = None
    at_time: str | None = Field(default=None, max_length=40)
    daily_time: str | None = Field(default=None, max_length=10)
    interval_minutes: float | None = None
    conversation_id: str | None = Field(default=None, max_length=60)


class AskBody(BaseModel):
    text: str = Field(min_length=1, max_length=8000)
    conversation_id: str | None = Field(default=None, max_length=60)
    timeout_s: float = Field(default=45.0, ge=5.0, le=180.0)


class PushSubBody(BaseModel):
    endpoint: str = Field(min_length=10, max_length=2000)
    p256dh: str = Field(min_length=1, max_length=500)
    auth: str = Field(min_length=1, max_length=500)


class PushUnsubBody(BaseModel):
    endpoint: str = Field(min_length=10, max_length=2000)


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
                    await asyncio.wait_for(stop.wait(), 15)
                if stop.is_set():
                    break
                hub.voice.unload_if_idle()
                try:
                    await hub.schedules.tick()
                except Exception:
                    log.exception("scheduler tick failed")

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
        out: dict[str, Any] = {"ok": True, "product": hub.cfg.product_name, "version": __version__}
        rc = getattr(app.state, "relay_client", None)
        if rc is not None:
            out["relay_connected"] = bool(rc.connected)
        return out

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

    # ---- one-call shortcut endpoint ("Hey Siri, ask Lumen") -------------------------------
    @app.post("/api/ask")
    async def ask(body: AskBody, request: Request, dev: dict = Depends(client)):
        """Single-request Q&A for Apple Shortcuts, Siri, or CLI scripts."""
        cid = body.conversation_id
        if cid:
            if not hub.memory.get_conversation(cid):
                raise HTTPException(404, "No such conversation")
        else:
            convs = hub.memory.list_conversations()
            cid = convs[0]["id"] if convs else hub.memory.create_conversation("Shortcuts")["id"]
        before_ids = {m["id"] for m in hub.memory.messages(cid, 50)}
        before_tasks = {t["id"] for t in hub.tasks.list(limit=30, conversation_id=cid)}
        await hub.engine.post_user_message(cid, body.text, dev["id"])
        timed_out = False
        try:
            await asyncio.wait_for(hub.engine.wait_idle(cid), body.timeout_s)
        except TimeoutError:
            timed_out = True
        msgs = [m for m in hub.memory.messages(cid, 50)
                if m["id"] not in before_ids and m["role"] == "assistant" and m.get("content")]
        turn_tasks = [t for t in hub.tasks.list(limit=30, conversation_id=cid)
                      if t["id"] not in before_tasks]
        pending = [t for t in turn_tasks if t["status"] == "awaiting_approval"]
        proto = request.headers.get("x-forwarded-proto") or request.url.scheme
        host = (request.headers.get("x-forwarded-host")
                or request.headers.get("host") or request.url.netloc)
        origin = f"{proto}://{host}".rstrip("/")
        turn_files = []
        image_url = ""
        for t in turn_tasks:
            res = t.get("result") or {}
            for f in res.get("shared_files") or []:
                full_url = origin + hub.sign_file(f["file_id"])
                turn_files.append({"name": f["name"], "mime": f["mime"], "url": full_url})
                if not image_url and str(f.get("mime", "")).startswith("image/"):
                    image_url = full_url
        if pending:
            reply = (msgs[-1]["content"] if msgs else
                     f"Needs your approval in the app: {pending[0]['summary']}")
            status_str = "waiting_approval"
        elif msgs:
            reply = msgs[-1]["content"]
            status_str = "idle"
        elif timed_out:
            reply = "Still working on that—check the Tinsel Connect app for the result."
            status_str = "timeout"
        else:
            reply = "Done."
            status_str = "idle"
        payload = {
            "conversation_id": cid,
            "reply": reply,
            "status": status_str,
            "files": turn_files,
            "pending_approvals": [{"id": t["id"], "summary": t["summary"]} for t in pending],
        }
        if image_url:
            payload["image_url"] = image_url
        return payload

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
        if not await hub.engine.cancel_task(tid, dev["id"]):
            raise HTTPException(409, "That task has already finished.")
        return {"ok": True}

    # ---- schedules ------------------------------------------------------------------------
    @app.get("/api/schedules")
    async def list_schedules(include_disabled: bool = False, dev: dict = Depends(client)):
        return hub.schedules.list(include_disabled=include_disabled)

    @app.post("/api/schedules")
    async def create_schedule(body: ScheduleBody, dev: dict = Depends(client)):
        try:
            sched = hub.schedules.create(
                body.prompt,
                kind=body.kind,
                delay_minutes=body.delay_minutes,
                at_iso=body.at_time,
                daily_time=body.daily_time,
                interval_minutes=body.interval_minutes,
                conversation_id=body.conversation_id,
            )
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        hub.db.audit(dev["id"], "schedule_created", schedule_id=sched["id"])
        return sched

    @app.delete("/api/schedules/{sid}")
    async def delete_schedule(sid: str, dev: dict = Depends(client)):
        if not hub.schedules.delete(sid):
            raise HTTPException(404, "No such schedule")
        hub.db.audit(dev["id"], "schedule_deleted", schedule_id=sid)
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
            vec = await hub.model.embed(q) if hasattr(hub.model, "embed") else None
            return hub.memory.search_memories(q, 50, query_vector=vec)
        return hub.memory.list_memories(category)

    @app.post("/api/memories/reindex")
    async def reindex_memories(dev: dict = Depends(client)):
        if not hasattr(hub.model, "embed"):
            return {"indexed": 0, "documents_indexed": 0, "available": False}
        indexed = 0
        for mem in hub.memory.list_memories():
            vec = await hub.model.embed(mem["content"])
            if vec is None:
                return {"indexed": indexed, "documents_indexed": 0, "available": False}
            hub.memory.save_embedding(mem["id"], "nomic-embed-text", vec)
            indexed += 1
        docs_indexed = 0
        for d in hub.memory.list_documents():
            full = hub.memory.get_document(d["id"])
            if not full:
                continue
            vec = await hub.model.embed(f"{full['title']}\n{full['content'][:3500]}")
            if vec is None:
                break
            hub.memory.save_document_embedding(full["id"], "nomic-embed-text", vec)
            docs_indexed += 1
        return {"indexed": indexed, "documents_indexed": docs_indexed, "available": True}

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

    @app.post("/api/files/upload")
    async def upload_file(request: Request, filename: str, folder: str = "Downloads",
                          device: str | None = None, send_to_device: bool = True,
                          dev: dict = Depends(client)):
        """Upload a file from the phone and optionally save it onto the laptop."""
        data = await request.body()
        if not data:
            raise HTTPException(400, "No file data received")
        if len(data) > hub.cfg.max_upload_bytes:
            raise HTTPException(413, "File too large")
        mime = request.headers.get("content-type", "application/octet-stream").split(";")[0].strip()
        row = hub.files.save(filename, data, mime or "application/octet-stream",
                             source_device=dev["id"])
        saved_on_device = None
        if send_to_device:
            try:
                target = hub.devices.select_device("receive_file", device)
            except DeviceOffline as exc:
                return {**row, "url": hub.sign_file(row["id"]),
                        "device_saved": False, "device_error": str(exc)}
            if not hub.devices.is_online(target["id"]):
                return {**row, "url": hub.sign_file(row["id"]),
                        "device_saved": False, "device_error": f"{target['name']} is offline."}
            frame = await hub.devices.dispatch(
                target["id"], f"upload_{row['id']}", "receive_file",
                {"filename": row["name"], "folder": folder,
                 "data_b64": base64.b64encode(data).decode("ascii")},
                timeout_s=60.0,
            )
            if not frame.get("ok"):
                raise HTTPException(400, frame.get("error") or "Laptop refused the file.")
            saved_on_device = frame.get("output") or {}
        hub.db.audit(dev["id"], "file_uploaded", file_id=row["id"], name=row["name"])
        return {**row, "url": hub.sign_file(row["id"]),
                "device_saved": saved_on_device is not None, "device_result": saved_on_device}

    # ---- Web Push (iOS 16.4+ Home-Screen PWA & desktop) -----------------------------------
    @app.get("/api/push/vapid-key")
    async def push_vapid_key(dev: dict = Depends(client)):
        try:
            return {"public_key": hub.push.public_key(), **hub.push.status()}
        except PushUnavailable as exc:
            raise HTTPException(501, str(exc)) from exc

    @app.post("/api/push/subscribe")
    async def push_subscribe(body: PushSubBody, dev: dict = Depends(client)):
        try:
            res = hub.push.subscribe(body.endpoint, body.p256dh, body.auth, dev["id"])
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        hub.db.audit(dev["id"], "push_subscribed")
        return res

    @app.post("/api/push/unsubscribe")
    async def push_unsubscribe(body: PushUnsubBody, dev: dict = Depends(client)):
        return {"ok": hub.push.unsubscribe(body.endpoint)}

    @app.post("/api/push/test")
    async def push_test(dev: dict = Depends(client)):
        if not hub.push.status()["available"]:
            raise HTTPException(501, "Install Web Push support first: pip install -e '.[push]'")
        subs = len(hub.push.subscriptions())
        if not subs:
            return {"sent": 0, "subscriptions": 0}
        sent = await hub.push.notify(hub.engine.assistant_name,
                                     "Push notifications are working!", url="/", tag="test")
        return {"sent": sent, "subscriptions": subs}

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

    @app.get("/api/media/status")
    async def media_status(dev: dict = Depends(client)):
        """Check whether a music app is currently open or playing on the connected computer."""
        try:
            target = hub.devices.select_device("media_status")
        except DeviceOffline:
            return {"active": False, "playing": None, "app": None}
        if not target.get("online"):
            return {"active": False, "playing": None, "app": None}
        with contextlib.suppress(Exception):
            res = await hub.devices.dispatch(
                target["id"], f"ms_{secrets.token_hex(6)}", "media_status", {}, timeout_s=5
            )
            if isinstance(res, dict) and res.get("ok") and isinstance(res.get("output"), dict):
                return res["output"]
        return {"active": False, "playing": None, "app": None}

    @app.get("/api/spotify/queue")
    async def spotify_get_queue(dev: dict = Depends(client)):
        try:
            return await hub.spotify.get_queue()
        except SpotifyError as exc:
            raise HTTPException(400, str(exc)) from exc
        except httpx.HTTPError as exc:
            raise HTTPException(502, f"Couldn't reach Spotify ({exc.__class__.__name__}).") from exc

    @app.post("/api/spotify/queue")
    async def spotify_add_queue(body: TextBody, dev: dict = Depends(client)):
        try:
            return await hub.spotify.queue(body.text)
        except SpotifyError as exc:
            raise HTTPException(400, str(exc)) from exc
        except httpx.HTTPError as exc:
            raise HTTPException(502, f"Couldn't reach Spotify ({exc.__class__.__name__}).") from exc

    @app.post("/api/spotify/play")
    async def spotify_play_direct(body: TextBody, dev: dict = Depends(client)):
        try:
            return await hub.spotify.play(body.text, "track")
        except SpotifyError as exc:
            raise HTTPException(400, str(exc)) from exc
        except httpx.HTTPError as exc:
            raise HTTPException(502, f"Couldn't reach Spotify ({exc.__class__.__name__}).") from exc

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
                "push": hub.push.status(), "devices_online": len(hub.devices.connections),
                "resources": _resources(), "provider": hub.model.name}

    @app.get("/api/audit")
    async def audit(limit: int = 100, dev: dict = Depends(client)):
        rows = hub.db.all("SELECT * FROM audit_log ORDER BY id DESC LIMIT ?",
                          (max(1, min(limit, 500)),))
        for r in rows:
            r["detail"] = json.loads(r.pop("detail_json") or "{}")
        return rows

    @app.get("/api/backup")
    async def backup_db(dev: dict = Depends(client)):
        """Download a consistent online SQLite snapshot of the hub database."""
        stamp = datetime.now().strftime("%Y%m%d-%H%M")
        with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as tf:
            tmp_path = Path(tf.name)
        try:
            with hub.db._lock:
                dst = sqlite3.connect(str(tmp_path))
                try:
                    hub.db._conn.backup(dst)
                finally:
                    dst.close()
            data = tmp_path.read_bytes()
        finally:
            tmp_path.unlink(missing_ok=True)
        hub.db.audit(dev["id"], "database_backup")
        return Response(
            content=data,
            media_type="application/x-sqlite3",
            headers={"Content-Disposition": f'attachment; filename="tinsel-backup-{stamp}.db"'},
        )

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
        target = (STATIC_BETA_DIR / "index.html" if STATIC_BETA_DIR.is_dir()
                  else STATIC_DIR / "index.html")
        return FileResponse(target, headers={"Cache-Control": "no-cache"})

    @app.get("/sw.js")
    async def service_worker():
        return FileResponse(STATIC_DIR / "sw.js", media_type="text/javascript",
                            headers={"Cache-Control": "no-cache"})

    @app.get("/manifest.webmanifest")
    async def manifest():
        name = hub.db.get_setting("assistant_name") or hub.cfg.assistant_name
        data = json.loads((STATIC_DIR / "manifest.webmanifest").read_text(encoding="utf-8"))
        data["short_name"] = name
        if name.strip().lower() == "nova":
            data["theme_color"] = "#1a1118"
            data["background_color"] = "#0f0a0e"
        return Response(json.dumps(data), media_type="application/manifest+json")

    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
    if STATIC_BETA_DIR.is_dir():
        @app.get("/beta")
        @app.get("/beta/")
        async def beta_index():
            return FileResponse(STATIC_BETA_DIR / "index.html",
                                headers={"Cache-Control": "no-cache"})

        @app.get("/beta/pair", response_class=HTMLResponse)
        async def beta_pair_page(request: Request):
            """Desktop-only local onboarding page showing a one-time QR code for phone pairing."""
            if request.headers.get("x-tinsel-relay") or (
                request.client and request.client.host not in {"127.0.0.1", "::1", "testclient"}
            ):
                raise HTTPException(403, "Open this pairing page directly on your computer.")
            from .crypto import ensure_e2ee_key

            code = hub.auth.create_pairing_code("client", "Phone", actor="desktop")
            relay_url = getattr(app.state, "relay_public_url", "") or ""
            e2ee_key = ensure_e2ee_key(hub.db)
            base = (relay_url.rstrip("/") if relay_url
                    else str(request.base_url).rstrip("/") + "/beta")
            sep = "?" if base.endswith("/") else "/?"
            pair_url = f"{base}{sep}pair={code}#k={e2ee_key}"
            qr_svg = _qr_svg_or_empty(pair_url)
            qr_block = (f'<div class="qr">{qr_svg}</div>' if qr_svg else "")
            m_health = await hub.model.health()
            primary_ok = bool((m_health.get("primary") or m_health).get("ok"))
            relay_badge = ("Relay: Connected" if relay_url else "Mode: Local")
            ai_badge = ("Local AI: Ready" if primary_ok else "AI: Web-Search Q&A")
            return HTMLResponse(
                "<!doctype html><html lang='en'><head><meta charset='utf-8'>"
                "<meta name='viewport' content='width=device-width,initial-scale=1'>"
                "<title>Pair Phone — Tinsel Connect</title>"
                "<style>body{margin:0;min-height:100vh;display:grid;place-items:center;"
                "background:#09090b;color:#fafafa;font-family:-apple-system,Inter,sans-serif}"
                ".card{max-width:420px;width:90%;background:#111114;border:1px solid #27272a;"
                "border-radius:16px;padding:28px;text-align:center}"
                "h1{font-size:19px;margin:0 0 8px}p{font-size:13px;color:#a1a1aa;margin:0 0 14px}"
                ".badges{display:flex;gap:8px;justify-content:center;margin-bottom:16px;flex-wrap:wrap}"
                ".b{font-size:11.5px;padding:3px 10px;border-radius:999px;background:#18181b;"
                "border:1px solid #27272a;color:#d4d4d8}"
                ".qr{background:#fff;padding:14px;border-radius:12px;display:inline-block;"
                "margin-bottom:14px}.qr svg{display:block;width:200px;height:200px}"
                ".code{font:600 22px ui-monospace,monospace;letter-spacing:.12em;padding:10px;"
                "background:#18181b;border:1px solid #27272a;border-radius:10px;margin:10px 0}"
                ".url{font-size:11px;color:#71717a;word-break:break-all;margin-bottom:12px}"
                "button{background:#27272a;color:#fafafa;border:1px solid #3f3f46;"
                "border-radius:8px;padding:8px 14px;font-size:12.5px;cursor:pointer;margin:4px}"
                "button:hover{background:#3f3f46}</style></head><body>"
                "<div class='card'><h1>Pair your phone</h1>"
                f"<div class='badges'><span class='b'>{html.escape(relay_badge)}</span>"
                f"<span class='b'>{html.escape(ai_badge)}</span>"
                "<span class='b'>E2E Key Ready</span></div>"
                "<p>Scan this QR code with your phone's camera to connect instantly.</p>"
                f"{qr_block}<div class='code'>{html.escape(code)}</div>"
                f"<div class='url' id='u'>{html.escape(pair_url)}</div>"
                "<div><button onclick=\"navigator.clipboard.writeText(document.getElementById('u')"
                ".textContent);this.textContent='Copied!'\">Copy pairing link</button>"
                "<button id='ai' onclick=\"fetch('/beta/install-ai',{method:'POST'})"
                ".then(r=>r.json()).then(d=>{this.textContent=d.message;this.disabled=true})\">"
                "Install Local AI (Ollama)</button></div></div></body></html>"
            )

        @app.post("/beta/install-ai")
        async def beta_install_ai(request: Request):
            if request.headers.get("x-tinsel-relay") or (
                request.client and request.client.host not in {"127.0.0.1", "::1", "testclient"}
            ):
                raise HTTPException(403, "Desktop only.")
            from ..beta_app import install_ollama_background

            msg = install_ollama_background()
            return {"ok": True, "message": msg}

        app.mount("/static-beta", StaticFiles(directory=STATIC_BETA_DIR), name="static-beta")
        app.mount("/beta/static-beta", StaticFiles(directory=STATIC_BETA_DIR),
                  name="beta-static-beta")
        app.mount("/beta/static", StaticFiles(directory=STATIC_DIR), name="beta-static")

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


def _qr_svg_or_empty(text: str) -> str:
    """Render an inline SVG QR code if optional 'segno' is installed, else empty string."""
    try:
        import io

        import segno

        buf = io.BytesIO()
        segno.make(text, error="m").save(buf, kind="svg", xmldecl=False, scale=5, border=2)
        return buf.getvalue().decode("utf-8")
    except Exception:  # noqa: BLE001
        return ""


def _resources() -> dict:
    try:
        import psutil
    except ImportError:
        return {}
    proc = psutil.Process()
    return {"hub_rss_mb": round(proc.memory_info().rss / 1e6, 1),
            "system_cpu_percent": psutil.cpu_percent(interval=None),
            "system_ram_percent": psutil.virtual_memory().percent}

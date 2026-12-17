"""Outbound relay tunnel client for Phase 1 zero-setup beta.

Connects the local Hub outbound over a single WebSocket to the Cloudflare Workers
relay (``wss://<relay>/ws/hub?room=<room>&secret=<secret>``). Incoming HTTP requests
and ``/ws/client`` WebSockets from the user's phone are executed locally against the
FastAPI app and EventBus—no port forwarding, no Tailscale, and all user data stays
strictly on the laptop.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import logging
import random
import secrets
import ssl
from typing import Any

import httpx
import websockets

log = logging.getLogger("tinsel.relay")


def _build_ssl_context() -> ssl.SSLContext:
    """Use certifi's CA bundle when available (critical for PyInstaller macOS .app bundles)."""
    try:
        import certifi

        return ssl.create_default_context(cafile=certifi.where())
    except Exception:  # noqa: BLE001
        return ssl.create_default_context()


def ensure_relay_identity(db) -> tuple[str, str]:
    """Return persistent (room_id, secret) for this hub, generating once if missing."""
    room = db.get_setting("_relay_room_id")
    secret = db.get_setting("_relay_secret")
    if not room or not secret:
        room = secrets.token_urlsafe(12).replace("-", "").replace("_", "")[:16].lower()
        secret = secrets.token_hex(24)
        db.set_setting("_relay_room_id", room)
        db.set_setting("_relay_secret", secret)
    return room, secret


def public_room_url(relay_base_url: str, room_id: str) -> str:
    base = relay_base_url.rstrip("/")
    if base.startswith("wss://"):
        base = "https://" + base[6:]
    elif base.startswith("ws://"):
        base = "http://" + base[5:]
    return f"{base}/r/{room_id}/"


class RelayClient:
    def __init__(self, relay_url: str, app: Any, hub: Any):
        self.relay_url = relay_url.rstrip("/")
        self.app = app
        self.hub = hub
        self.room_id, self.secret = ensure_relay_identity(hub.db)
        self._stop = asyncio.Event()
        self.connected = False

    @property
    def public_url(self) -> str:
        return public_room_url(self.relay_url, self.room_id)

    def _ws_url(self) -> str:
        base = self.relay_url
        if base.startswith("https://"):
            base = "wss://" + base[8:]
        elif base.startswith("http://"):
            base = "ws://" + base[7:]
        return f"{base}/ws/hub?room={self.room_id}&secret={self.secret}"

    def stop(self) -> None:
        self._stop.set()

    async def run_forever(self) -> None:
        delay = 1.0
        while not self._stop.is_set():
            try:
                await self.connect_once()
                delay = 1.0
            except (OSError, websockets.WebSocketException, TimeoutError) as exc:
                log.warning("Relay connection lost (%s); retrying in %.0fs", exc, delay)
            finally:
                self.connected = False
            if self._stop.is_set():
                break
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._stop.wait(), delay + random.uniform(0, 1))  # noqa: S311
            delay = min(delay * 2, 60.0)

    async def connect_once(self) -> None:
        url = self._ws_url()
        ssl_ctx = _build_ssl_context() if url.startswith("wss://") else None
        async with websockets.connect(url, ssl=ssl_ctx, max_size=25 * 1024 * 1024,
                                      ping_interval=25, ping_timeout=20,
                                      open_timeout=15) as ws:
            self.connected = True
            log.info("Connected to relay room %s (%s)", self.room_id, self.public_url)
            send_lock = asyncio.Lock()
            clients: dict[str, dict[str, Any]] = {}
            transport = httpx.ASGITransport(app=self.app)

            async def send_frame(frame: dict) -> None:
                async with send_lock:
                    await ws.send(json.dumps(frame))

            async def handle_http(frame: dict) -> None:
                req_id = str(frame.get("id") or "")
                method = str(frame.get("method") or "GET").upper()
                path = str(frame.get("path") or "/")
                # Serve the Phase 1 Beta UI at root when accessed via relay
                if path == "/" or path.startswith("/?"):
                    path = "/beta/" + path[1:]
                headers = dict(frame.get("headers") or {})
                body = base64.b64decode(frame["body_b64"]) if frame.get("body_b64") else b""
                try:
                    async with httpx.AsyncClient(transport=transport,
                                                 base_url="http://tinsel.local") as client:
                        resp = await client.request(method, path, headers=headers, content=body)
                    out_headers = {}
                    for k, v in resp.headers.items():
                        if k.lower() in {"content-type", "cache-control", "content-disposition"}:
                            out_headers[k] = v
                    await send_frame({
                        "type": "http_resp",
                        "id": req_id,
                        "status": resp.status_code,
                        "headers": out_headers,
                        "body_b64": base64.b64encode(resp.content).decode("ascii"),
                    })
                except Exception as exc:  # noqa: BLE001
                    log.exception("Tunneled HTTP %s %s failed", method, path)
                    await send_frame({
                        "type": "http_resp",
                        "id": req_id,
                        "status": 502,
                        "headers": {"content-type": "text/plain"},
                        "body_b64": base64.b64encode(str(exc).encode()).decode("ascii"),
                    })

            async def pump_client(cid: str, queue: asyncio.Queue) -> None:
                from .api import _jsonable, _task_out

                try:
                    while True:
                        ev = await queue.get()
                        if ev.get("type") in {"task", "approval"} and ev.get("task"):
                            ev = {**ev, "task": _task_out(self.hub, ev["task"])}
                        await send_frame({
                            "type": "ws_msg",
                            "cid": cid,
                            "data": json.dumps(_jsonable(ev)),
                        })
                except asyncio.CancelledError:
                    return

            def close_client(cid: str) -> None:
                slot = clients.pop(cid, None)
                if not slot:
                    return
                if slot.get("task"):
                    slot["task"].cancel()
                if slot.get("queue"):
                    self.hub.bus.unsubscribe(slot["queue"])

            async def handle_ws_msg(cid: str, raw: str) -> None:
                slot = clients.get(cid)
                if not slot:
                    return
                try:
                    msg = json.loads(raw)
                except json.JSONDecodeError:
                    return
                if not isinstance(msg, dict):
                    return
                if not slot["authed"]:
                    dev = self.hub.auth.verify(msg.get("token"), "client")
                    if not dev:
                        close_client(cid)
                        await send_frame({"type": "ws_close", "cid": cid, "code": 4401})
                        return
                    slot["authed"] = True
                    q = self.hub.bus.subscribe()
                    slot["queue"] = q
                    slot["task"] = asyncio.create_task(pump_client(cid, q))
                    await send_frame({
                        "type": "ws_msg",
                        "cid": cid,
                        "data": json.dumps({"type": "ready", "device_id": dev["id"]}),
                    })
                elif msg.get("type") == "ping":
                    await send_frame({"type": "ws_msg", "cid": cid,
                                      "data": json.dumps({"type": "pong"})})

            async def close_on_stop() -> None:
                await self._stop.wait()
                await ws.close()

            stopper = asyncio.create_task(close_on_stop())
            bg: set[asyncio.Task] = set()
            try:
                async for raw in ws:
                    if not isinstance(raw, str):
                        continue
                    try:
                        frame = json.loads(raw)
                    except json.JSONDecodeError:
                        continue
                    kind = frame.get("type")
                    if kind == "http_req":
                        t = asyncio.create_task(handle_http(frame))
                        bg.add(t)
                        t.add_done_callback(bg.discard)
                    elif kind == "ws_open":
                        cid = str(frame.get("cid") or "")
                        if cid:
                            clients[cid] = {"authed": False, "queue": None, "task": None}
                    elif kind == "ws_msg":
                        await handle_ws_msg(str(frame.get("cid") or ""),
                                            str(frame.get("data") or ""))
                    elif kind == "ws_close":
                        close_client(str(frame.get("cid") or ""))
            finally:
                stopper.cancel()
                for t in list(bg):
                    t.cancel()
                for cid in list(clients):
                    close_client(cid)

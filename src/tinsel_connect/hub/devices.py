"""Live connections to device agents, and dispatch of actions to them."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from dataclasses import dataclass, field
from typing import Any

from .db import Database, now
from .events import EventBus

log = logging.getLogger(__name__)


class DeviceOffline(Exception):
    pass


class DeviceDisconnected(Exception):
    pass


@dataclass
class AgentConnection:
    device_id: str
    name: str
    send_json: Any  # async callable(dict)
    close: Any  # async callable(code)
    capabilities: list[str] = field(default_factory=list)
    info: dict = field(default_factory=dict)
    pending: dict[str, asyncio.Future] = field(default_factory=dict)
    progress: dict[str, Any] = field(default_factory=dict)  # task_id -> callback


class DeviceManager:
    def __init__(self, db: Database, bus: EventBus):
        self.db = db
        self.bus = bus
        self.connections: dict[str, AgentConnection] = {}
        self._online_events: dict[str, asyncio.Event] = {}

    # -- connection lifecycle ---------------------------------------------------------
    async def register(self, conn: AgentConnection) -> None:
        old = self.connections.get(conn.device_id)
        if old:
            with contextlib.suppress(Exception):
                await old.close(4409)
            self._fail_pending(old, DeviceDisconnected("replaced by a new connection"))
        self.connections[conn.device_id] = conn
        self.db.execute(
            "UPDATE devices SET last_seen = ?, info_json = ?, capabilities_json = ?, "
            "platform = COALESCE(NULLIF(?, ''), platform) WHERE id = ?",
            (now(), json.dumps(conn.info), json.dumps(conn.capabilities),
             conn.info.get("platform", ""), conn.device_id),
        )
        self._online_event(conn.device_id).set()
        self.db.audit(conn.device_id, "agent_connected", name=conn.name)
        self.bus.publish("device", device_id=conn.device_id, name=conn.name, online=True)

    async def unregister(self, conn: AgentConnection) -> None:
        if self.connections.get(conn.device_id) is conn:
            del self.connections[conn.device_id]
            self._online_event(conn.device_id).clear()
            self.db.execute("UPDATE devices SET last_seen = ? WHERE id = ?",
                            (now(), conn.device_id))
            self.bus.publish("device", device_id=conn.device_id, name=conn.name, online=False)
        self._fail_pending(conn, DeviceDisconnected("the device disconnected"))

    def _fail_pending(self, conn: AgentConnection, exc: Exception) -> None:
        for fut in conn.pending.values():
            if not fut.done():
                fut.set_exception(exc)
        conn.pending.clear()

    def _online_event(self, device_id: str) -> asyncio.Event:
        if device_id not in self._online_events:
            self._online_events[device_id] = asyncio.Event()
        return self._online_events[device_id]

    def is_online(self, device_id: str) -> bool:
        return device_id in self.connections

    async def wait_online(self, device_id: str, timeout_s: float) -> bool:
        if self.is_online(device_id):
            return True
        if timeout_s <= 0:
            return False
        try:
            await asyncio.wait_for(self._online_event(device_id).wait(), timeout_s)
        except TimeoutError:
            return False
        return self.is_online(device_id)

    # -- messages from agents ------------------------------------------------------
    def handle_frame(self, conn: AgentConnection, frame: dict) -> None:
        kind = frame.get("type")
        task_id = frame.get("task_id")
        if kind == "result" and task_id in conn.pending:
            fut = conn.pending.pop(task_id)
            if not fut.done():
                fut.set_result(frame)
        elif kind == "progress" and task_id in conn.progress:
            with contextlib.suppress(Exception):
                conn.progress[task_id](str(frame.get("message", ""))[:500])

    # -- selection and dispatch -------------------------------------------------------
    def agents(self) -> list[dict]:
        rows = self.db.all(
            "SELECT id, name, platform, last_seen, capabilities_json, info_json FROM devices "
            "WHERE kind = 'agent' AND revoked = 0 ORDER BY last_seen DESC"
        )
        for r in rows:
            r["capabilities"] = json.loads(r.pop("capabilities_json") or "[]")
            r["info"] = json.loads(r.pop("info_json") or "{}")
            r["online"] = self.is_online(r["id"])
        return rows

    def select_device(self, action: str, requested: str | None = None) -> dict:
        """Pick the device for an action: the named one, else the best online agent."""
        agents = self.agents()
        if not agents:
            raise DeviceOffline("No laptop or computer is paired yet. Pair the Windows agent "
                                "first (see SETUP.md).")
        if requested:
            r = requested.strip().lower()
            named = [a for a in agents if a["name"].lower() == r or r in a["name"].lower()
                     or a["id"] == requested]
            if not named and r in {"laptop", "computer", "pc", "my laptop", "windows"}:
                named = agents
            if not named:
                raise DeviceOffline(f"I don't know a device called '{requested}'.")
            agents = named
        capable = [a for a in agents if action in a["capabilities"] or not a["capabilities"]]
        if not capable:
            raise DeviceOffline(f"None of your devices can do '{action}'.")
        online = [a for a in capable if a["online"]]
        return (online or capable)[0]

    async def dispatch(self, device_id: str, task_id: str, action: str, params: dict,
                       timeout_s: float, on_progress=None) -> dict:
        conn = self.connections.get(device_id)
        if not conn:
            raise DeviceOffline("The device is offline.")
        loop = asyncio.get_running_loop()
        fut: asyncio.Future = loop.create_future()
        conn.pending[task_id] = fut
        if on_progress:
            conn.progress[task_id] = on_progress
        try:
            await conn.send_json({"type": "task", "task_id": task_id, "action": action,
                                  "params": params, "timeout_s": timeout_s})
            return await asyncio.wait_for(fut, timeout_s + 5)
        except TimeoutError:
            await self.cancel(device_id, task_id)
            raise
        finally:
            conn.pending.pop(task_id, None)
            conn.progress.pop(task_id, None)

    async def cancel(self, device_id: str, task_id: str) -> None:
        conn = self.connections.get(device_id)
        if conn:
            with contextlib.suppress(Exception):
                await conn.send_json({"type": "cancel", "task_id": task_id})

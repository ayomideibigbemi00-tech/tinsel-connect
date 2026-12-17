"""Tasks: every action the assistant takes is a task with a status and a log.

Statuses: awaiting_approval -> queued -> running -> succeeded | failed | cancelled |
timed_out | rejected. A task is only "succeeded" when the executor reported success.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import json
import logging
from typing import Any

from . import tools as tool_catalog
from .db import Database, new_id, now
from .devices import DeviceDisconnected, DeviceManager, DeviceOffline
from .events import EventBus
from .files import FileStore

log = logging.getLogger(__name__)

FINAL = {"succeeded", "failed", "cancelled", "timed_out", "rejected"}
_RETRYABLE = {"find_files", "list_folder", "read_file", "screenshot", "system_info",
              "open_project", "open_app", "send_file", "open_url",
              "list_open_windows", "get_clipboard"}


def describe(tool: str, params: dict) -> str:
    p = params
    match tool:
        case "open_project":
            app = {"vscode": "VS Code", None: "VS Code"}.get(p.get("app"), p.get("app"))
            return f"Open the {p.get('project')} project in {app}"
        case "open_app":
            return f"Open {p.get('app')}" + (f" with {p['path']}" if p.get("path") else "")
        case "install_app":
            return f"Download and install {p.get('app')}"
        case "uninstall_app":
            return f"Uninstall {p.get('app')}"
        case "update_apps":
            return f"Update {p['app']}" if p.get("app") else "Update installed apps"
        case "play_video":
            return (f"Find videos matching '{p['query']}'" if p.get("list_only") and p.get("query")
                    else "List playable videos" if p.get("list_only")
                    else f"Play video '{p['query']}'" if p.get("query")
                    else "Play latest video on laptop")
        case "play_youtube":
            return f"Play '{p.get('query')}' on YouTube"
        case "summarise_document":
            return f"Summarise {p.get('path')}"
        case "close_app":
            prefix = "Force close" if p.get("force") else "Close"
            return f"{prefix} {p.get('app')}"
        case "open_url":
            return f"Open {p.get('url')} in the browser"
        case "find_files":
            return f"Find files in {p.get('folder') or 'approved folders'}"
        case "list_folder":
            return f"List {p.get('path')}"
        case "read_file":
            return f"Read {p.get('path')}"
        case "write_file":
            verb = "Overwrite" if p.get("overwrite") else "Create"
            return f"{verb} {p.get('path')}"
        case "move_file":
            return f"Move {p.get('source')} to {p.get('destination')}"
        case "delete_file":
            return f"Delete {p.get('path')} (to the assistant's trash)"
        case "organise_folder":
            return ("Organise" if p.get("apply") else "Plan how to organise") + \
                f" {p.get('folder')}"
        case "undo_organise":
            return "Undo the last folder organisation"
        case "run_command":
            return f"Run '{p.get('name')}'" + (f" in {p['project']}" if p.get("project") else "")
        case "run_shell":
            where = f" in {p['folder']}" if p.get("folder") else ""
            return f"Run PowerShell{where}: {p.get('command')}"
        case "media_control":
            return f"Media key: {str(p.get('action', '')).replace('_', ' ')}"
        case "open_spotify":
            return "Open Spotify" + (f" on '{p['query']}'" if p.get("query") else "")
        case "spotify_play":
            verb = "Queue" if p.get("queue") else "Play"
            return f"{verb} {p.get('query')} on Spotify"
        case "spotify_queue":
            return (f"Check/skip '{p['query']}' in Spotify queue" if p.get("query")
                    else "Show Spotify queue")
        case "screenshot":
            return "Take a screenshot"
        case "system_info":
            return "Check system status"
        case "send_file":
            return f"Send {p.get('path')} to your devices"
        case "lock_screen":
            return "Lock the screen"
        case "sleep_device":
            return "Put the laptop to sleep"
        case "shutdown_device":
            return "Shut down the laptop"
        case "keep_awake":
            return ("Keep the laptop awake" if p.get("enabled", True)
                    else "Restore normal laptop sleep")
        case "list_open_windows":
            return "List open windows"
        case "window_control":
            return f"{str(p.get('action', 'focus')).capitalize()} {p.get('app')}"
        case "get_clipboard":
            return "Read the laptop clipboard"
        case "set_clipboard":
            return "Copy text to the laptop clipboard"
        case "set_volume":
            return f"Set volume to {p.get('level')}%"
        case "set_brightness":
            return f"Set screen brightness to {p.get('level')}%"
        case "receive_file":
            return f"Save {p.get('filename')} to {p.get('folder') or 'Downloads'}"
        case "notify":
            return f"Send notification: {p.get('message')}"
        case "system_toggle":
            state = "on" if p.get("enabled") else "off"
            return f"Turn {p.get('setting')} {state}"
        case "set_audio_output":
            return (f"Switch audio output to {p['device_name']}"
                    if p.get("device_name") else "List audio output devices")
        case "wake_device":
            return f"Wake {p.get('device') or p.get('mac') or 'device'} via Wake-on-LAN"
        case "create_schedule":
            return f"Schedule: {p.get('prompt')}"
        case "list_schedules":
            return "List schedules and reminders"
        case "delete_schedule":
            return f"Delete schedule {p.get('schedule_id')}"
        case "web_search":
            return f"Search the web for '{p.get('query')}'"
        case "image_search":
            return f"Find images of '{p.get('query')}'"
        case "web_fetch":
            return f"Read {p.get('url')}"
        case "remember":
            return "Save a memory"
        case "recall":
            return f"Search memory for '{p.get('query')}'"
        case "activity":
            return f"Look up activity for {p.get('day') or 'yesterday'}"
        case "list_devices":
            return "List devices"
    return tool


class TaskService:
    def __init__(self, db: Database, bus: EventBus, devices: DeviceManager, files: FileStore,
                 hub_tools, default_timeout_s: float = 120.0, offline_queue_s: float = 300.0):
        self.db = db
        self.bus = bus
        self.devices = devices
        self.files = files
        self.hub_tools = hub_tools
        self.default_timeout_s = default_timeout_s
        self.offline_queue_s = offline_queue_s
        self._running: dict[str, asyncio.Task] = {}

    # -- records ----------------------------------------------------------------------
    def create(self, *, tool: str, params: dict, risk: str, status: str,
               conversation_id: str | None = None, tool_call_id: str | None = None,
               device_id: str | None = None, timeout_s: float | None = None) -> dict:
        tid = new_id("task")
        t = now()
        timeout_s = timeout_s or {"run_command": 600.0, "install_app": 600.0,
                                  "uninstall_app": 600.0, "update_apps": 900.0,
                                  "run_shell": 1800.0}.get(tool, self.default_timeout_s)
        self.db.execute(
            "INSERT INTO tasks(id, conversation_id, tool_call_id, device_id, tool, params_json, "
            "risk, summary, status, timeout_s, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (tid, conversation_id, tool_call_id, device_id, tool, json.dumps(params), risk,
             describe(tool, params), status, timeout_s, t, t),
        )
        self.event(tid, "created", f"Task created ({status})")
        task = self.get(tid)
        self.bus.publish("task", task=task)
        return task

    def get(self, tid: str) -> dict | None:
        row = self.db.one(
            "SELECT t.*, d.name AS device_name FROM tasks t LEFT JOIN devices d "
            "ON d.id = t.device_id WHERE t.id = ?", (tid,))
        return _decode(row) if row else None

    def list(self, limit: int = 100, status: str | None = None,
             conversation_id: str | None = None) -> list[dict]:
        sql = ("SELECT t.*, d.name AS device_name FROM tasks t LEFT JOIN devices d "
               "ON d.id = t.device_id WHERE 1=1")
        args: list[Any] = []
        if status:
            sql += " AND t.status = ?"
            args.append(status)
        if conversation_id:
            sql += " AND t.conversation_id = ?"
            args.append(conversation_id)
        sql += " ORDER BY t.created_at DESC LIMIT ?"
        args.append(limit)
        return [_decode(r) for r in self.db.all(sql, tuple(args))]

    def events(self, tid: str) -> list[dict]:
        return self.db.all("SELECT ts, kind, message FROM task_events WHERE task_id = ? "
                           "ORDER BY id", (tid,))

    def event(self, tid: str, kind: str, message: str) -> None:
        self.db.execute("INSERT INTO task_events(task_id, ts, kind, message) VALUES (?, ?, ?, ?)",
                        (tid, now(), kind, message[:1000]))
        self.bus.publish("task_event", task_id=tid, kind=kind, message=message[:1000])

    def _set(self, tid: str, **fields: Any) -> dict:
        fields["updated_at"] = now()
        cols = ", ".join(f"{k} = ?" for k in fields)
        self.db.execute(f"UPDATE tasks SET {cols} WHERE id = ?",  # noqa: S608 - fixed keys
                        (*fields.values(), tid))
        task = self.get(tid)
        self.bus.publish("task", task=task)
        return task

    # -- execution --------------------------------------------------------------------
    async def run(self, tid: str) -> dict:
        """Run a task to a final state and return the tool result payload."""
        current = asyncio.current_task()
        if current:
            self._running[tid] = current
        try:
            return await self._run(tid)
        except asyncio.CancelledError:
            self._set(tid, status="cancelled", finished_at=now(), error="Cancelled by the user")
            self.event(tid, "cancelled", "Cancelled by the user")
            return {"ok": False, "error": "The user cancelled this action.",
                    "summary": "Cancelled."}
        finally:
            self._running.pop(tid, None)

    async def _run(self, tid: str) -> dict:
        task = self.get(tid)
        if not task or task["status"] in FINAL:
            return {"ok": False, "error": "Task is not runnable."}
        tool = tool_catalog.get(task["tool"])
        params = task["params"]
        if tool is None:
            return self.finish(tid, {"ok": False, "error": f"Unknown tool {task['tool']}"})
        if tool.where == "hub":
            self._set(tid, status="running", started_at=now(), attempts=task["attempts"] + 1)
            try:
                result = await asyncio.wait_for(
                    self.hub_tools.run(tool.name, params,
                                       conversation_id=task.get("conversation_id")),
                    task["timeout_s"],
                )
            except TimeoutError:
                return self.finish(tid, {"ok": False, "error": "Timed out."}, "timed_out")
            except Exception as exc:  # report honestly, never crash the turn
                log.exception("hub tool %s failed", tool.name)
                result = {"ok": False, "error": f"{exc.__class__.__name__}: {exc}"}
            return self.finish(tid, result)
        return await self._run_on_device(tid, task, params)

    async def _run_on_device(self, tid: str, task: dict, params: dict) -> dict:
        device_id = task["device_id"]
        action_params = {k: v for k, v in params.items() if k != "device"}
        attempts = task["attempts"]
        while True:
            if not self.devices.is_online(device_id):
                self._set(tid, status="queued")
                self.event(tid, "waiting", "Waiting for the device to come online")
                if not await self.devices.wait_online(device_id, self.offline_queue_s):
                    return self.finish(tid, {"ok": False, "error": (
                        "The device is offline, so nothing was done. Make sure the laptop is "
                        "on and the Tinsel agent is running.")})
            attempts += 1
            self._set(tid, status="running", started_at=now(), attempts=attempts)
            self.event(tid, "dispatched", f"Sent to the device (attempt {attempts})")
            try:
                frame = await self.devices.dispatch(
                    device_id, tid, task["tool"], action_params, task["timeout_s"],
                    on_progress=lambda msg: self.event(tid, "progress", msg))
            except DeviceDisconnected as exc:
                if task["tool"] in _RETRYABLE and attempts < 2:
                    self.event(tid, "retry", f"Device connection dropped ({exc}); retrying")
                    continue
                return self.finish(tid, {"ok": False, "error": (
                    f"The device disconnected before confirming ({exc}). The action may or may "
                    "not have happened; check the laptop.")})
            except DeviceOffline as exc:
                return self.finish(tid, {"ok": False, "error": str(exc)})
            except TimeoutError:
                return self.finish(tid, {"ok": False, "error": "The device did not answer in "
                                          "time; I asked it to stop."}, "timed_out")
            result = dict(frame.get("output") or {})
            result["ok"] = bool(frame.get("ok"))
            if frame.get("error"):
                result["error"] = str(frame["error"])[:2000]
            self._store_attachments(tid, device_id, result)
            return self.finish(tid, result)

    def _store_attachments(self, tid: str, device_id: str, result: dict) -> None:
        stored = []
        for att in result.pop("attachments", None) or []:
            try:
                data = base64.b64decode(att.get("data_b64", ""), validate=True)
            except (binascii.Error, ValueError):
                continue
            row = self.files.save(att.get("name", "file"), data, att.get("mime"),
                                  source_device=device_id, task_id=tid)
            stored.append({"file_id": row["id"], "name": row["name"], "mime": row["mime"],
                           "size": row["size"]})
        if stored:
            result["shared_files"] = stored

    def finish(self, tid: str, result: dict, status: str | None = None) -> dict:
        status = status or ("succeeded" if result.get("ok") else "failed")
        self._set(tid, status=status, finished_at=now(),
                  result_json=json.dumps(result, default=str)[:200_000],
                  error=(result.get("error") or None) if status != "succeeded" else None)
        self.event(tid, status, result.get("summary") or result.get("error") or status)
        self.db.audit("assistant", f"task_{status}", task_id=tid)
        return result

    async def cancel(self, tid: str, actor: str) -> bool:
        task = self.get(tid)
        if not task or task["status"] in FINAL:
            return False
        self.db.audit(actor, "task_cancel_requested", task_id=tid)
        if task["device_id"]:
            await self.devices.cancel(task["device_id"], tid)
        running = self._running.get(tid)
        if running:
            running.cancel()
        else:
            self._set(tid, status="cancelled", finished_at=now(), error="Cancelled by the user")
            self.event(tid, "cancelled", "Cancelled by the user")
        return True

    def mark_rejected(self, tid: str, actor: str) -> dict:
        self.db.audit(actor, "task_rejected", task_id=tid)
        task = self._set(tid, status="rejected", finished_at=now(), decided_by=actor,
                         error="Rejected by the user")
        self.event(tid, "rejected", f"Rejected by {actor}")
        return task

    def mark_approved(self, tid: str, actor: str) -> dict:
        self.db.audit(actor, "task_approved", task_id=tid)
        self.event(tid, "approved", f"Approved by {actor}")
        return self._set(tid, status="queued", decided_by=actor)

    def recover_after_restart(self) -> list[dict]:
        """Tasks interrupted by a hub restart are failed honestly, not left 'running'."""
        rows = self.db.all("SELECT id FROM tasks WHERE status IN ('queued', 'running')")
        error = ("The hub restarted while this was running, so I can't confirm it happened. "
                 "Please check.")
        self.db.execute(
            "UPDATE tasks SET status = 'failed', error = ?, finished_at = ?, updated_at = ? "
            "WHERE status IN ('queued', 'running')", (error, now(), now()))
        return [self.get(r["id"]) for r in rows]


def _decode(row: dict) -> dict:
    row = dict(row)
    row["params"] = json.loads(row.pop("params_json") or "{}")
    raw = row.pop("result_json", None)
    row["result"] = json.loads(raw) if raw else None
    return row

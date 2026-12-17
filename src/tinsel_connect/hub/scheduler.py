"""Scheduled actions and reminders (one-shot, interval, or daily HH:MM)."""

from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta
from typing import Any

from .db import Database, new_id, now
from .events import EventBus
from .memory import MemoryStore

log = logging.getLogger(__name__)
DAILY_RE = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")


def next_daily_ts(daily_time: str, after: float | None = None) -> float:
    """Compute the next local epoch timestamp matching HH:MM after ``after``."""
    m = DAILY_RE.match(daily_time.strip())
    if not m:
        raise ValueError("daily_time must be HH:MM in 24-hour format (e.g. '08:30').")
    hour, minute = int(m.group(1)), int(m.group(2))
    base = datetime.fromtimestamp(after if after is not None else now())
    target = base.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if target <= base:
        target += timedelta(days=1)
    return target.timestamp()


class ScheduleService:
    def __init__(self, db: Database, memory: MemoryStore, bus: EventBus, push: Any = None):
        self.db = db
        self.memory = memory
        self.bus = bus
        self.push = push
        self._engine: Any = None

    def bind_engine(self, engine: Any) -> None:
        self._engine = engine

    def create(
        self,
        prompt: str,
        *,
        delay_minutes: float | None = None,
        at_iso: str | None = None,
        daily_time: str | None = None,
        interval_minutes: float | None = None,
        kind: str = "reminder",
        conversation_id: str | None = None,
    ) -> dict:
        prompt = " ".join((prompt or "").split())
        if not prompt:
            raise ValueError("Schedule prompt cannot be empty.")
        if kind not in {"reminder", "command"}:
            raise ValueError("kind must be 'reminder' or 'command'.")
        t = now()
        interval_s: float | None = None
        norm_daily: str | None = None
        if daily_time:
            m = DAILY_RE.match(daily_time.strip())
            if not m:
                raise ValueError("daily_time must be HH:MM (24-hour), e.g. '08:00'.")
            norm_daily = f"{int(m.group(1)):02d}:{int(m.group(2)):02d}"
            run_at = next_daily_ts(norm_daily, after=t)
        elif at_iso:
            try:
                dt = datetime.fromisoformat(at_iso.strip())
            except ValueError as exc:
                raise ValueError("at_time must be ISO format like '2026-12-16T09:00'.") from exc
            run_at = dt.timestamp()
            if run_at <= t:
                raise ValueError("Scheduled time must be in the future.")
        elif delay_minutes is not None:
            mins = float(delay_minutes)
            if mins <= 0 or mins > 60 * 24 * 365:
                raise ValueError("delay_minutes must be between 0 and 525600.")
            run_at = t + mins * 60.0
        elif interval_minutes is not None:
            mins = float(interval_minutes)
            if mins < 1 or mins > 60 * 24 * 30:
                raise ValueError("interval_minutes must be between 1 and 43200.")
            interval_s = mins * 60.0
            run_at = t + interval_s
        else:
            raise ValueError("Provide delay_minutes, at_time, daily_time, or interval_minutes.")

        if interval_minutes is not None and interval_s is None:
            mins = float(interval_minutes)
            if mins < 1 or mins > 60 * 24 * 30:
                raise ValueError("interval_minutes must be between 1 and 43200.")
            interval_s = mins * 60.0

        sid = new_id("sched")
        self.db.execute(
            "INSERT INTO schedules(id, conversation_id, prompt, kind, run_at, interval_s, "
            "daily_time, enabled, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?)",
            (sid, conversation_id, prompt[:1000], kind, run_at, interval_s, norm_daily, t),
        )
        sched = self.get(sid)
        self.bus.publish("schedule", action="created", schedule=sched)
        return sched

    def get(self, sid: str) -> dict | None:
        row = self.db.one("SELECT * FROM schedules WHERE id = ?", (sid,))
        return _fmt(row) if row else None

    def list(self, include_disabled: bool = False) -> list[dict]:
        sql = "SELECT * FROM schedules"
        if not include_disabled:
            sql += " WHERE enabled = 1"
        sql += " ORDER BY run_at ASC LIMIT 100"
        return [_fmt(r) for r in self.db.all(sql)]

    def delete(self, sid: str) -> bool:
        cur = self.db.execute("DELETE FROM schedules WHERE id = ?", (sid,))
        if cur.rowcount:
            self.bus.publish("schedule", action="deleted", schedule_id=sid)
            return True
        return False

    async def tick(self, now_ts: float | None = None) -> list[dict]:
        """Fire all due schedules and advance recurring ones. Returns fired schedules."""
        t = now() if now_ts is None else now_ts
        due = self.db.all(
            "SELECT * FROM schedules WHERE enabled = 1 AND run_at <= ? ORDER BY run_at ASC",
            (t,),
        )
        fired: list[dict] = []
        for row in due:
            sid = row["id"]
            if row["daily_time"]:
                nxt = next_daily_ts(row["daily_time"], after=t)
                self.db.execute(
                    "UPDATE schedules SET last_run_at = ?, run_at = ? WHERE id = ?",
                    (t, nxt, sid),
                )
            elif row["interval_s"]:
                nxt = t + float(row["interval_s"])
                self.db.execute(
                    "UPDATE schedules SET last_run_at = ?, run_at = ? WHERE id = ?",
                    (t, nxt, sid),
                )
            else:
                self.db.execute(
                    "UPDATE schedules SET last_run_at = ?, enabled = 0 WHERE id = ?",
                    (t, sid),
                )
            await self._fire(row)
            fired.append(_fmt(row))
        return fired

    async def _fire(self, row: dict) -> None:
        cid = row.get("conversation_id")
        if not cid or not self.memory.get_conversation(cid):
            convs = self.memory.list_conversations()
            cid = convs[0]["id"] if convs else self.memory.create_conversation()["id"]
        prompt = row["prompt"]
        if row["kind"] == "command" and self._engine is not None:
            log.info("Firing scheduled command %s: %s", row["id"], prompt)
            await self._engine.post_user_message(cid, prompt, device_id="scheduler")
        else:
            log.info("Firing reminder %s: %s", row["id"], prompt)
            msg = self.memory.add_message(cid, "assistant", f"Reminder: {prompt}")
            self.bus.publish("message", conversation_id=cid, message=msg)
            self.bus.publish("reminder", schedule_id=row["id"], conversation_id=cid,
                             prompt=prompt)
            if self.push is not None:
                await self.push.notify("Reminder", prompt, url="/",
                                       tag=f"reminder-{row['id']}")


def _fmt(row: dict) -> dict:
    d = dict(row)
    d["enabled"] = bool(d["enabled"])
    d["run_at_iso"] = datetime.fromtimestamp(d["run_at"]).isoformat(timespec="minutes")
    return d

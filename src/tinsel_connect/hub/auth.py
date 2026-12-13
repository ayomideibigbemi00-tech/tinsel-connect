"""Device pairing and authentication.

Flow:
1. On the laptop, ``tinsel-hub pair --kind client`` (or a paired device in Settings)
   creates a short one-time code that expires in 10 minutes.
2. The new device sends the code to ``POST /api/pair`` and receives a long random
   bearer token. Only the token's SHA-256 hash is stored.
3. Every request carries ``Authorization: Bearer <token>``; WebSockets send the
   token in their first frame (browsers cannot set WebSocket headers).

Tokens can be revoked per device. Failed pairing attempts are rate limited.
"""

from __future__ import annotations

import json
import time
from collections import deque

from ..common.security import hash_token, new_pairing_code, new_token, normalise_code
from .db import Database, new_id, now


class PairingError(Exception):
    pass


class RateLimiter:
    """Allow at most ``limit`` failures in ``window_s`` seconds (global, in memory)."""

    def __init__(self, limit: int = 10, window_s: float = 600.0):
        self.limit = limit
        self.window_s = window_s
        self._fails: deque[float] = deque()

    def blocked(self) -> bool:
        cutoff = time.monotonic() - self.window_s
        while self._fails and self._fails[0] < cutoff:
            self._fails.popleft()
        return len(self._fails) >= self.limit

    def fail(self) -> None:
        self._fails.append(time.monotonic())


class AuthService:
    def __init__(self, db: Database, code_ttl_s: int = 600):
        self.db = db
        self.code_ttl_s = code_ttl_s
        self.limiter = RateLimiter()

    def create_pairing_code(self, kind: str, name: str, actor: str = "cli") -> str:
        if kind not in {"agent", "client"}:
            raise ValueError("kind must be 'agent' or 'client'")
        name = name.strip()[:60] or ("Laptop agent" if kind == "agent" else "Phone")
        code = new_pairing_code()
        self.db.execute(
            "INSERT INTO pairing_codes(code, kind, name, expires_at) VALUES (?, ?, ?, ?)",
            (code, kind, name, now() + self.code_ttl_s),
        )
        self.db.audit(actor, "pairing_code_created", kind=kind, name=name)
        return code

    def redeem(self, code: str, platform: str = "") -> dict:
        """Exchange a one-time code for a device record and a fresh token."""
        if self.limiter.blocked():
            raise PairingError("Too many failed attempts. Wait a few minutes and try again.")
        code = normalise_code(code)
        row = self.db.one("SELECT * FROM pairing_codes WHERE code = ?", (code,))
        if not row or row["used"] or row["expires_at"] < now():
            self.limiter.fail()
            self.db.audit("anonymous", "pairing_failed")
            raise PairingError("That pairing code is wrong or has expired.")
        self.db.execute("UPDATE pairing_codes SET used = 1 WHERE code = ?", (code,))
        token = new_token()
        device_id = new_id("dev")
        self.db.execute(
            "INSERT INTO devices(id, name, kind, platform, token_hash, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (device_id, row["name"], row["kind"], platform[:40], hash_token(token), now()),
        )
        self.db.audit(device_id, "device_paired", kind=row["kind"], name=row["name"])
        return {"device_id": device_id, "name": row["name"], "kind": row["kind"], "token": token}

    def verify(self, token: str | None, kind: str | None = None) -> dict | None:
        if not token:
            return None
        row = self.db.one(
            "SELECT * FROM devices WHERE token_hash = ? AND revoked = 0", (hash_token(token),)
        )
        if not row or (kind and row["kind"] != kind):
            return None
        self.db.execute("UPDATE devices SET last_seen = ? WHERE id = ?", (now(), row["id"]))
        return row

    def revoke(self, device_id: str, actor: str) -> bool:
        cur = self.db.execute("UPDATE devices SET revoked = 1 WHERE id = ?", (device_id,))
        if cur.rowcount:
            self.db.audit(actor, "device_revoked", device_id=device_id)
        return bool(cur.rowcount)

    def rename(self, device_id: str, name: str, actor: str) -> bool:
        name = name.strip()[:60]
        if not name:
            return False
        cur = self.db.execute("UPDATE devices SET name = ? WHERE id = ?", (name, device_id))
        if cur.rowcount:
            self.db.audit(actor, "device_renamed", device_id=device_id, name=name)
        return bool(cur.rowcount)

    def list_devices(self) -> list[dict]:
        rows = self.db.all(
            "SELECT id, name, kind, platform, created_at, last_seen, revoked, info_json, "
            "capabilities_json FROM devices ORDER BY created_at"
        )
        for r in rows:
            r["info"] = json.loads(r.pop("info_json") or "{}")
            r["capabilities"] = json.loads(r.pop("capabilities_json") or "[]")
            r["revoked"] = bool(r["revoked"])
        return rows

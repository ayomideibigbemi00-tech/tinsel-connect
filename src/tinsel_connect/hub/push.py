"""Web Push notifications (VAPID) for iOS 16.4+ Home-Screen PWA and desktop browsers."""

from __future__ import annotations

import asyncio
import base64
import importlib.util
import json
import logging
from typing import Any

from .db import Database, now

log = logging.getLogger(__name__)


class PushUnavailable(Exception):
    pass


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


class PushService:
    def __init__(self, db: Database, sender: Any = None):
        self.db = db
        self._sender = sender

    @staticmethod
    def available() -> bool:
        return importlib.util.find_spec("pywebpush") is not None

    def vapid_keys(self) -> tuple[str, str]:
        """Return (private_pem, public_b64url), generating and persisting them once."""
        priv = self.db.get_setting("_vapid_private_pem")
        pub = self.db.get_setting("_vapid_public_b64")
        if priv and pub:
            return priv, pub
        try:
            from cryptography.hazmat.primitives import serialization
            from cryptography.hazmat.primitives.asymmetric import ec
        except ImportError as exc:
            raise PushUnavailable(
                "Web Push requires 'pywebpush' (install with: pip install -e '.[push]')."
            ) from exc
        key = ec.generate_private_key(ec.SECP256R1())
        priv_pem = key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        ).decode("ascii")
        pub_raw = key.public_key().public_bytes(
            encoding=serialization.Encoding.X962,
            format=serialization.PublicFormat.UncompressedPoint,
        )
        pub_b64 = _b64url(pub_raw)
        self.db.set_setting("_vapid_private_pem", priv_pem)
        self.db.set_setting("_vapid_public_b64", pub_b64)
        return priv_pem, pub_b64

    def public_key(self) -> str:
        return self.vapid_keys()[1]

    def subscribe(self, endpoint: str, p256dh: str, auth: str,
                  device_id: str | None = None) -> dict:
        if not endpoint.startswith("https://"):
            raise ValueError("Push endpoint must be https://")
        if not p256dh or not auth:
            raise ValueError("Push keys p256dh and auth are required.")
        self.db.execute(
            "INSERT INTO push_subscriptions(endpoint, device_id, p256dh, auth, created_at) "
            "VALUES (?, ?, ?, ?, ?) ON CONFLICT(endpoint) DO UPDATE SET "
            "device_id = excluded.device_id, p256dh = excluded.p256dh, auth = excluded.auth",
            (endpoint, device_id, p256dh, auth, now()),
        )
        return {"endpoint": endpoint, "subscribed": True}

    def unsubscribe(self, endpoint: str) -> bool:
        cur = self.db.execute("DELETE FROM push_subscriptions WHERE endpoint = ?", (endpoint,))
        return bool(cur.rowcount)

    def subscriptions(self) -> list[dict]:
        return self.db.all("SELECT * FROM push_subscriptions ORDER BY created_at DESC")

    def status(self) -> dict:
        return {
            "available": self.available() or self._sender is not None,
            "subscriptions": len(self.subscriptions()),
        }

    async def notify(self, title: str, body: str, url: str = "/",
                     tag: str | None = None) -> int:
        """Send a Web Push notification to all subscribed devices. Never raises."""
        subs = self.subscriptions()
        if not subs:
            return 0
        if self._sender is None and not self.available():
            return 0
        payload = json.dumps({"title": title[:100], "body": body[:300], "url": url,
                              "tag": tag or "tinsel"})
        sent = 0
        for sub in subs:
            sub_info = {
                "endpoint": sub["endpoint"],
                "keys": {"p256dh": sub["p256dh"], "auth": sub["auth"]},
            }
            try:
                if self._sender is not None:
                    self._sender(sub_info, payload)
                else:
                    priv_pem, _ = self.vapid_keys()
                    await asyncio.to_thread(_default_send, sub_info, payload, priv_pem)
                sent += 1
            except _ExpiredSubscription:
                self.unsubscribe(sub["endpoint"])
            except Exception as exc:  # noqa: BLE001 - push is best effort
                log.warning("Web Push failed for %s: %s", sub["endpoint"][:50], exc)
        return sent


class _ExpiredSubscription(Exception):
    pass


def _default_send(sub_info: dict, payload: str, priv_pem: str) -> None:
    from py_vapid import Vapid
    from pywebpush import WebPushException, webpush

    vapid = Vapid.from_pem(priv_pem.encode("ascii"))
    try:
        webpush(
            subscription_info=sub_info,
            data=payload,
            vapid_private_key=vapid,
            vapid_claims={"sub": "mailto:tinsel-connect@users.noreply.github.com"},
            ttl=3600,
        )
    except WebPushException as exc:
        resp = getattr(exc, "response", None)
        if resp is not None and getattr(resp, "status_code", None) in {404, 410}:
            raise _ExpiredSubscription() from exc
        raise

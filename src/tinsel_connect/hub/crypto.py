"""End-to-end encryption (AES-256-GCM) for zero-knowledge relay envelopes.

The 32-byte room key is persisted locally in ``hub.db`` and delivered to the phone
via the QR code's URL fragment (``#k=<base64url>``). Because URL fragments are never
transmitted to HTTP servers, the Cloudflare Relay never sees the key.
"""

from __future__ import annotations

import base64
import json
import os
import secrets
from typing import Any


def _b64u_enc(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64u_dec(text: str) -> bytes:
    pad = "=" * ((4 - (len(text) % 4)) % 4)
    return base64.urlsafe_b64decode(text + pad)


def ensure_e2ee_key(db) -> str:
    """Return persistent base64url 256-bit E2EE key for this hub."""
    key = db.get_setting("_relay_e2ee_key")
    if not key:
        key = _b64u_enc(secrets.token_bytes(32))
        db.set_setting("_relay_e2ee_key", key)
    return key


def encrypt_json(key_b64u: str, payload: Any) -> dict[str, str]:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    raw_key = _b64u_dec(key_b64u)
    nonce = os.urandom(12)
    pt = json.dumps(payload, default=str).encode("utf-8")
    ct = AESGCM(raw_key).encrypt(nonce, pt, None)
    return {"iv": _b64u_enc(nonce), "ct": _b64u_enc(ct)}


def decrypt_json(key_b64u: str, envelope: dict[str, str]) -> Any:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    raw_key = _b64u_dec(key_b64u)
    nonce = _b64u_dec(envelope["iv"])
    ct = _b64u_dec(envelope["ct"])
    pt = AESGCM(raw_key).decrypt(nonce, ct, None)
    return json.loads(pt.decode("utf-8"))

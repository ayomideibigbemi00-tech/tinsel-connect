"""Store the agent's hub token encrypted at rest.

On Windows the token is encrypted with DPAPI (CryptProtectData), so only the same
Windows user on the same machine can decrypt it. Elsewhere it is a file readable
only by the owner (0600).
"""

from __future__ import annotations

import base64
import os
from pathlib import Path


def _dpapi(data: bytes, protect: bool) -> bytes:
    import ctypes
    from ctypes import wintypes

    class Blob(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    buf = ctypes.create_string_buffer(data, len(data))
    blob_in = Blob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    blob_out = Blob()
    fn = crypt32.CryptProtectData if protect else crypt32.CryptUnprotectData
    ok = fn(ctypes.byref(blob_in), None, None, None, None, 0x01, ctypes.byref(blob_out))
    if not ok:
        raise OSError("Windows could not encrypt/decrypt the agent token (DPAPI)")
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        kernel32.LocalFree(blob_out.pbData)


def save_token(path: Path, token: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = token.encode()
    if os.name == "nt":
        payload = b"dpapi:" + base64.b64encode(_dpapi(raw, True))
    else:
        payload = b"plain:" + base64.b64encode(raw)
    tmp = path.with_suffix(".tmp")
    tmp.write_bytes(payload)
    if os.name != "nt":
        os.chmod(tmp, 0o600)
    tmp.replace(path)


def load_token(path: Path) -> str | None:
    if not path.exists():
        return None
    payload = path.read_bytes()
    kind, _, body = payload.partition(b":")
    data = base64.b64decode(body)
    if kind == b"dpapi":
        return _dpapi(data, False).decode()
    return data.decode()

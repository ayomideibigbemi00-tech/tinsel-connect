"""Files sent between devices (screenshots, documents) live in the hub's data folder."""

from __future__ import annotations

import mimetypes
import re
from pathlib import Path

from .db import Database, new_id, now


def safe_name(name: str) -> str:
    name = Path(name.replace("\\", "/")).name
    name = re.sub(r"[^\w.\- ()]+", "_", name).strip(" .")
    return name[:120] or "file"


class FileStore:
    def __init__(self, db: Database, root: Path):
        self.db = db
        self.root = root

    def save(self, name: str, data: bytes, mime: str | None = None,
             source_device: str | None = None, task_id: str | None = None) -> dict:
        fid = new_id("file")
        name = safe_name(name)
        mime = mime or mimetypes.guess_type(name)[0] or "application/octet-stream"
        stored = f"{fid}{Path(name).suffix.lower()[:10]}"
        self.root.mkdir(parents=True, exist_ok=True)
        (self.root / stored).write_bytes(data)
        self.db.execute(
            "INSERT INTO files(id, name, mime, size, stored_name, source_device, task_id, "
            "created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (fid, name, mime, len(data), stored, source_device, task_id, now()),
        )
        return self.get(fid)

    def get(self, fid: str) -> dict | None:
        return self.db.one("SELECT * FROM files WHERE id = ?", (fid,))

    def path(self, row: dict) -> Path:
        return self.root / row["stored_name"]

    def list(self, limit: int = 100) -> list[dict]:
        return self.db.all("SELECT * FROM files ORDER BY created_at DESC LIMIT ?", (limit,))

    def delete(self, fid: str) -> bool:
        row = self.get(fid)
        if not row:
            return False
        self.path(row).unlink(missing_ok=True)
        self.db.execute("DELETE FROM files WHERE id = ?", (fid,))
        return True

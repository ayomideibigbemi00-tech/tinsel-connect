"""The memory system.

Five kinds of memory, one store:

1. Short-term context: the recent messages of a conversation (``messages``).
2. Long-term personal memory: ``memories`` with category ``personal`` / ``preference``.
3. Project memory: ``memories`` with category ``project`` and a ``project`` name.
4. Task and activity history: ``tasks`` and ``task_events`` (see tasks.py).
5. Searchable knowledge: ``documents`` (saved pages, research notes), FTS5-indexed.

Everything here is inspectable, editable and deletable through the API.
Search uses hybrid retrieval: SQLite FTS5 (BM25) combined with local vector
cosine similarity via Reciprocal Rank Fusion (RRF), falling back cleanly to
FTS5 keyword search whenever embeddings are unavailable.
"""

from __future__ import annotations

import json
import math
import re
from datetime import datetime, timedelta

from .db import Database, new_id, now

CATEGORIES = ("preference", "personal", "project", "knowledge")

# Things that should never be stored as memories even if asked by the model.
_SENSITIVE = re.compile(
    r"(password|passcode|pin code|api[_ -]?key|secret|private key|card number|cvv|"
    r"\b\d{13,19}\b|seed phrase|recovery phrase)",
    re.IGNORECASE,
)


def looks_sensitive(text: str) -> bool:
    return bool(_SENSITIVE.search(text))


def cosine_similarity(a: list[float], b: list[float]) -> float:
    if not a or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b, strict=True))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na > 0 and nb > 0 else 0.0


def reciprocal_rank_fusion(ranked_lists: list[list[str]], k: int = 60) -> dict[str, float]:
    """Fuse multiple ordered ID lists with Reciprocal Rank Fusion (RRF).

    Score(id) = sum(1 / (k + rank)) across every list where id appears (1-based rank).
    """
    scores: dict[str, float] = {}
    for ids in ranked_lists:
        for rank, item_id in enumerate(ids, start=1):
            scores[item_id] = scores.get(item_id, 0.0) + 1.0 / (k + rank)
    return scores


def _fts_query(text: str) -> str:
    """Turn free text into a safe FTS5 query (OR of quoted terms)."""
    words = re.findall(r"[\w']+", text.lower())
    words = [w for w in words if len(w) > 1][:12]
    return " OR ".join(f'"{w}"' for w in words)


class MemoryStore:
    def __init__(self, db: Database):
        self.db = db

    # -- conversations ------------------------------------------------------------
    def create_conversation(self, title: str = "New conversation") -> dict:
        cid = new_id("conv")
        t = now()
        self.db.execute(
            "INSERT INTO conversations(id, title, created_at, updated_at) VALUES (?, ?, ?, ?)",
            (cid, title[:120], t, t),
        )
        return self.get_conversation(cid)

    def get_conversation(self, cid: str) -> dict | None:
        return self.db.one("SELECT * FROM conversations WHERE id = ?", (cid,))

    def list_conversations(self, limit: int = 50) -> list[dict]:
        return self.db.all(
            "SELECT c.*, (SELECT content FROM messages m WHERE m.conversation_id = c.id "
            "AND m.role IN ('user','assistant') AND m.content != '' "
            "ORDER BY created_at DESC LIMIT 1) AS last_message "
            "FROM conversations c ORDER BY updated_at DESC LIMIT ?",
            (limit,),
        )

    def rename_conversation(self, cid: str, title: str) -> None:
        self.db.execute("UPDATE conversations SET title = ? WHERE id = ?", (title[:120], cid))

    def delete_conversation(self, cid: str) -> bool:
        return bool(self.db.execute("DELETE FROM conversations WHERE id = ?", (cid,)).rowcount)

    def add_message(
        self,
        cid: str,
        role: str,
        content: str = "",
        *,
        tool_calls: list | None = None,
        tool_call_id: str | None = None,
        name: str | None = None,
        device_id: str | None = None,
    ) -> dict:
        mid = new_id("msg")
        t = now()
        self.db.execute(
            "INSERT INTO messages(id, conversation_id, role, content, tool_calls_json, "
            "tool_call_id, name, device_id, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                mid,
                cid,
                role,
                content,
                json.dumps(tool_calls) if tool_calls else None,
                tool_call_id,
                name,
                device_id,
                t,
            ),
        )
        self.db.execute("UPDATE conversations SET updated_at = ? WHERE id = ?", (t, cid))
        conv = self.get_conversation(cid)
        if role == "user" and conv and conv["title"] == "New conversation" and content:
            self.rename_conversation(cid, content.strip().splitlines()[0][:60])
        return self.message(mid)

    def message(self, mid: str) -> dict | None:
        row = self.db.one("SELECT * FROM messages WHERE id = ?", (mid,))
        return _decode_message(row) if row else None

    def messages(self, cid: str, limit: int | None = None) -> list[dict]:
        if limit:
            rows = self.db.all(
                "SELECT * FROM (SELECT rowid AS seq, * FROM messages WHERE conversation_id = ? "
                "ORDER BY created_at DESC, rowid DESC LIMIT ?) ORDER BY created_at, seq",
                (cid, limit),
            )
        else:
            rows = self.db.all(
                "SELECT * FROM messages WHERE conversation_id = ? ORDER BY created_at, rowid",
                (cid,),
            )
        return [_decode_message(r) for r in rows]

    # -- long-term memories ---------------------------------------------------------
    def add_memory(
        self, content: str, category: str = "personal", project: str | None = None,
        source: str = "user",
    ) -> dict:
        content = content.strip()
        if category not in CATEGORIES:
            raise ValueError(f"category must be one of {CATEGORIES}")
        if not content:
            raise ValueError("memory is empty")
        if len(content) > 2000:
            raise ValueError("memory is too long (2000 characters max)")
        if looks_sensitive(content):
            raise ValueError("That looks like a secret (password, key or card number); not stored.")
        dup = self.db.one(
            "SELECT id FROM memories WHERE lower(content) = lower(?) AND category = ?",
            (content, category),
        )
        if dup:
            return self.get_memory(dup["id"])
        mid = new_id("mem")
        t = now()
        self.db.execute(
            "INSERT INTO memories(id, category, content, project, source, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (mid, category, content, project, source, t, t),
        )
        return self.get_memory(mid)

    def get_memory(self, mid: str) -> dict | None:
        return self.db.one("SELECT * FROM memories WHERE id = ?", (mid,))

    def update_memory(self, mid: str, content: str | None = None, category: str | None = None,
                      project: str | None = None) -> dict | None:
        mem = self.get_memory(mid)
        if not mem:
            return None
        content = (content if content is not None else mem["content"]).strip()
        category = category or mem["category"]
        if category not in CATEGORIES:
            raise ValueError(f"category must be one of {CATEGORIES}")
        if looks_sensitive(content):
            raise ValueError("That looks like a secret; not stored.")
        self.db.execute(
            "UPDATE memories SET content = ?, category = ?, project = ?, updated_at = ? "
            "WHERE id = ?",
            (content, category, project if project is not None else mem["project"], now(), mid),
        )
        return self.get_memory(mid)

    def delete_memory(self, mid: str) -> bool:
        return bool(self.db.execute("DELETE FROM memories WHERE id = ?", (mid,)).rowcount)

    def list_memories(self, category: str | None = None) -> list[dict]:
        if category:
            return self.db.all(
                "SELECT * FROM memories WHERE category = ? ORDER BY updated_at DESC", (category,)
            )
        return self.db.all("SELECT * FROM memories ORDER BY updated_at DESC")

    def save_embedding(self, mid: str, model: str, vector: list[float]) -> None:
        self.db.execute(
            "INSERT INTO memory_embeddings(memory_id, model, vector_json, updated_at) "
            "VALUES (?, ?, ?, ?) ON CONFLICT(memory_id) DO UPDATE SET "
            "model = excluded.model, vector_json = excluded.vector_json, "
            "updated_at = excluded.updated_at",
            (mid, model, json.dumps(vector), now()),
        )

    def search_memories(self, query: str, limit: int = 8,
                        query_vector: list[float] | None = None,
                        rrf_k: int = 60) -> list[dict]:
        """Hybrid search over memories using FTS5 (BM25) + cosine similarity via RRF."""
        by_id: dict[str, dict] = {}
        fts_ids: list[str] = []
        vec_ranked: list[tuple[float, str]] = []
        q = _fts_query(query)
        if q:
            rows = self.db.all(
                "SELECT m.* FROM memories_fts f JOIN memories m ON m.rowid = f.rowid "
                "WHERE memories_fts MATCH ? ORDER BY bm25(memories_fts) LIMIT ?",
                (q, max(limit * 3, 20)),
            )
            for row in rows:
                by_id[row["id"]] = row
                fts_ids.append(row["id"])
        if query_vector:
            emb_rows = self.db.all(
                "SELECT m.*, e.vector_json FROM memory_embeddings e "
                "JOIN memories m ON m.id = e.memory_id"
            )
            for row in emb_rows:
                try:
                    vec = json.loads(row.pop("vector_json"))
                except (json.JSONDecodeError, TypeError):
                    continue
                sim = cosine_similarity(query_vector, vec)
                if sim >= 0.35:
                    by_id[row["id"]] = row
                    vec_ranked.append((sim, row["id"]))
        vec_ranked.sort(key=lambda item: item[0], reverse=True)
        vec_ids = [item_id for _, item_id in vec_ranked[:max(limit * 3, 20)]]
        scores = reciprocal_rank_fusion([fts_ids, vec_ids], k=rrf_k)
        ranked = sorted(by_id.values(), key=lambda m: scores.get(m["id"], 0.0), reverse=True)
        return ranked[:limit]

    def context_memories(self, query: str, limit: int = 8,
                         query_vector: list[float] | None = None) -> list[dict]:
        """Memories to put in the model's context: preferences always, plus matches."""
        prefs = self.db.all(
            "SELECT * FROM memories WHERE category = 'preference' ORDER BY updated_at DESC LIMIT 5"
        )
        seen = {m["id"] for m in prefs}
        hits = [
            m for m in self.search_memories(query, limit, query_vector=query_vector)
            if m["id"] not in seen
        ]
        return (prefs + hits)[:limit]

    # -- documents (searchable knowledge) ----------------------------------------
    def add_document(self, title: str, source: str, content: str, trusted: bool = False) -> dict:
        did = new_id("doc")
        self.db.execute(
            "INSERT INTO documents(id, title, source, content, trusted, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (did, title[:200], source[:500], content[:200_000], int(trusted), now()),
        )
        return self.db.one("SELECT * FROM documents WHERE id = ?", (did,))

    def list_documents(self) -> list[dict]:
        return self.db.all(
            "SELECT id, title, source, trusted, created_at, length(content) AS chars "
            "FROM documents ORDER BY created_at DESC"
        )

    def get_document(self, did: str) -> dict | None:
        return self.db.one("SELECT * FROM documents WHERE id = ?", (did,))

    def delete_document(self, did: str) -> bool:
        return bool(self.db.execute("DELETE FROM documents WHERE id = ?", (did,)).rowcount)

    def save_document_embedding(self, did: str, model: str, vector: list[float]) -> None:
        self.db.execute(
            "INSERT INTO document_embeddings(document_id, model, vector_json, updated_at) "
            "VALUES (?, ?, ?, ?) ON CONFLICT(document_id) DO UPDATE SET "
            "model = excluded.model, vector_json = excluded.vector_json, "
            "updated_at = excluded.updated_at",
            (did, model, json.dumps(vector), now()),
        )

    def search_documents(self, query: str, limit: int = 5,
                         query_vector: list[float] | None = None,
                         rrf_k: int = 60) -> list[dict]:
        """Hybrid search over saved documents using FTS5 (BM25) + cosine similarity via RRF."""
        by_id: dict[str, dict] = {}
        fts_ids: list[str] = []
        vec_ranked: list[tuple[float, str]] = []
        q = _fts_query(query)
        if q:
            rows = self.db.all(
                "SELECT d.id, d.title, d.source, d.trusted, d.created_at, "
                "snippet(documents_fts, 1, '[', ']', ' … ', 24) AS snippet "
                "FROM documents_fts f JOIN documents d ON d.rowid = f.rowid "
                "WHERE documents_fts MATCH ? ORDER BY bm25(documents_fts) LIMIT ?",
                (q, max(limit * 3, 15)),
            )
            for row in rows:
                by_id[row["id"]] = row
                fts_ids.append(row["id"])
        if query_vector:
            emb_rows = self.db.all(
                "SELECT d.id, d.title, d.source, d.trusted, d.created_at, d.content, "
                "e.vector_json FROM document_embeddings e "
                "JOIN documents d ON d.id = e.document_id"
            )
            for row in emb_rows:
                try:
                    vec = json.loads(row.pop("vector_json"))
                except (json.JSONDecodeError, TypeError):
                    continue
                content = row.pop("content", "")
                sim = cosine_similarity(query_vector, vec)
                if sim >= 0.35:
                    if row["id"] not in by_id:
                        preview = " ".join(content.split())[:220]
                        row["snippet"] = preview + (" …" if len(content) > 220 else "")
                        by_id[row["id"]] = row
                    vec_ranked.append((sim, row["id"]))
        vec_ranked.sort(key=lambda item: item[0], reverse=True)
        vec_ids = [item_id for _, item_id in vec_ranked[:max(limit * 3, 15)]]
        scores = reciprocal_rank_fusion([fts_ids, vec_ids], k=rrf_k)
        ranked = sorted(by_id.values(), key=lambda d: scores.get(d["id"], 0.0), reverse=True)
        return ranked[:limit]

    # -- activity -------------------------------------------------------------------
    def activity(self, day: str = "yesterday", reference: datetime | None = None) -> dict:
        """What happened on a given day: conversations touched and tasks run."""
        ref = reference or datetime.now()
        if day == "today":
            start = ref.replace(hour=0, minute=0, second=0, microsecond=0)
        elif day == "yesterday":
            start = (ref - timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        else:
            start = datetime.fromisoformat(day)
        end = start + timedelta(days=1)
        a, b = start.timestamp(), end.timestamp()
        convs = self.db.all(
            "SELECT DISTINCT c.id, c.title FROM conversations c JOIN messages m "
            "ON m.conversation_id = c.id WHERE m.role = 'user' AND m.created_at >= ? "
            "AND m.created_at < ?",
            (a, b),
        )
        tasks = self.db.all(
            "SELECT tool, summary, status, created_at FROM tasks WHERE created_at >= ? "
            "AND created_at < ? ORDER BY created_at",
            (a, b),
        )
        return {"date": start.date().isoformat(), "conversations": convs, "tasks": tasks}


def _decode_message(row: dict) -> dict:
    row = dict(row)
    raw = row.pop("tool_calls_json", None)
    row["tool_calls"] = json.loads(raw) if raw else None
    return row

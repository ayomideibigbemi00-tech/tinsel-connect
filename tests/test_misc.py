import os
from datetime import datetime

from tinsel_connect.agent.secrets_store import load_token, save_token
from tinsel_connect.hub.db import Database
from tinsel_connect.hub.memory import MemoryStore


def test_token_round_trip_and_not_plaintext_on_disk(tmp_path):
    p = tmp_path / "token.bin"
    save_token(p, "super-secret-token")
    assert load_token(p) == "super-secret-token"
    raw = p.read_bytes()
    assert b"super-secret-token" not in raw
    if os.name == "nt":
        assert raw.startswith(b"dpapi:")
    else:
        assert oct(p.stat().st_mode)[-3:] == "600"


def test_memory_search_and_activity(tmp_path):
    mem = MemoryStore(Database(tmp_path / "m.db"))
    mem.add_memory("The Tinsel project lives in Documents/GitHub", "project", "tinsel")
    mem.add_memory("I like concise answers", "preference")
    assert mem.search_memories("where is tinsel")[0]["project"] == "tinsel"
    assert mem.add_memory("I like concise answers", "preference")["content"]  # deduplicated
    assert len(mem.list_memories()) == 2
    ctx = mem.context_memories("unrelated question")
    assert any(m["category"] == "preference" for m in ctx)
    conv = mem.create_conversation()
    mem.add_message(conv["id"], "user", "Fix the login bug")
    assert mem.get_conversation(conv["id"])["title"] == "Fix the login bug"
    today = mem.activity("today", datetime.now())
    assert today["conversations"][0]["title"] == "Fix the login bug"
    doc = mem.add_document("Ollama docs", "https://ollama.com", "Run models locally with ollama")
    assert mem.search_documents("ollama")[0]["id"] == doc["id"]

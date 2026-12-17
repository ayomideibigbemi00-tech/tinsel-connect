"""Tests for Phase 1 Beta: professional /beta UI, QR pairing page, and relay client."""

from __future__ import annotations

from fastapi.testclient import TestClient

from tests.conftest import make_hub
from tinsel_connect.beta_app import _auto_pair_local_agent
from tinsel_connect.hub.api import create_app
from tinsel_connect.hub.relay_client import ensure_relay_identity, public_room_url


def test_beta_ui_and_pair_page_security(tmp_path):
    hub = make_hub(tmp_path)
    app = create_app(hub=hub)
    app.state.relay_public_url = "https://relay.example.com/r/room1234/"
    with TestClient(app) as client:
        # Main / route now serves the clean new UI too
        r_orig = client.get("/")
        assert r_orig.status_code == 200
        assert "static-beta/app.js" in r_orig.text

        # New Phase 1 Beta UI at /beta/
        r_beta = client.get("/beta/")
        assert r_beta.status_code == 200
        assert "static-beta/app.js" in r_beta.text

        # Desktop-only QR pairing page works locally
        r_pair = client.get("/beta/pair")
        assert r_pair.status_code == 200
        assert "https://relay.example.com/r/room1234/?pair=" in r_pair.text

        # Refused if accessed through the public relay
        r_blocked = client.get("/beta/pair", headers={"x-tinsel-relay": "1"})
        assert r_blocked.status_code == 403


def test_relay_identity_persists_and_auto_pair_local_agent(tmp_path):
    hub = make_hub(tmp_path)
    room1, sec1 = ensure_relay_identity(hub.db)
    room2, sec2 = ensure_relay_identity(hub.db)
    assert room1 == room2 and sec1 == sec2
    assert len(room1) >= 8 and len(sec1) >= 24
    assert public_room_url("wss://relay.example.com", room1) == (
        f"https://relay.example.com/r/{room1}/"
    )

    tok1 = _auto_pair_local_agent(hub)
    tok2 = _auto_pair_local_agent(hub)
    assert tok1 == tok2
    assert hub.auth.verify(tok1, "agent") is not None


async def test_rules_provider_falls_back_to_web_search_for_questions():
    from tinsel_connect.hub.models.rules import RulesProvider

    rp = RulesProvider("Tinsel")
    tools = [{"name": "web_search"}, {"name": "open_app"}]
    reply = await rp.chat([{"role": "user", "content": "Who is the president of Uganda?"}], tools)
    assert len(reply.tool_calls) == 1
    assert reply.tool_calls[0].name == "web_search"
    assert "president of Uganda" in reply.tool_calls[0].arguments["query"]


def test_e2ee_roundtrip_and_qr_fragment(tmp_path):
    from tinsel_connect.hub.crypto import decrypt_json, encrypt_json, ensure_e2ee_key

    hub = make_hub(tmp_path)
    k1 = ensure_e2ee_key(hub.db)
    k2 = ensure_e2ee_key(hub.db)
    assert k1 == k2 and len(k1) >= 40
    env = encrypt_json(k1, {"msg": "secret laptop command", "n": 42})
    assert "secret" not in env["ct"]
    assert decrypt_json(k1, env) == {"msg": "secret laptop command", "n": 42}

    app = create_app(hub=hub)
    with TestClient(app) as client:
        r = client.get("/beta/pair")
        assert r.status_code == 200
        assert f"#k={k1}" in r.text
        assert "Copy pairing link" in r.text

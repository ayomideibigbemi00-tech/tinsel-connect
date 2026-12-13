import time

from fastapi.testclient import TestClient

from tests.conftest import attach_fake_agent, client_token
from tinsel_connect.hub.api import create_app


def test_health_is_public_but_everything_else_needs_a_token(hub):
    with TestClient(create_app(hub=hub)) as c:
        assert c.get("/api/health").json()["ok"]
        for path in ("/api/me", "/api/devices", "/api/conversations", "/api/tasks",
                     "/api/memories", "/api/files", "/api/audit", "/api/status"):
            assert c.get(path).status_code == 401, path
        assert c.get("/api/me", headers={"Authorization": "Bearer nope"}).status_code == 401


def test_agent_token_cannot_use_client_api(hub):
    agent = hub.auth.redeem(hub.auth.create_pairing_code("agent", "Laptop"))
    with TestClient(create_app(hub=hub)) as c:
        r = c.get("/api/me", headers={"Authorization": f"Bearer {agent['token']}"})
        assert r.status_code == 401


def test_pair_via_api(hub):
    code = hub.auth.create_pairing_code("client", "iPhone")
    with TestClient(create_app(hub=hub)) as c:
        out = c.post("/api/pair", json={"code": code, "platform": "iOS"}).json()
        assert out["kind"] == "client"
        me = c.get("/api/me", headers={"Authorization": f"Bearer {out['token']}"}).json()
        assert me["device"]["name"] == "iPhone" and me["settings"]["assistant_name"] == "Lumen"
        assert c.post("/api/pair", json={"code": code}).status_code == 400


def test_security_headers(app_client):
    r = app_client.get("/")
    assert r.headers["x-frame-options"] == "DENY"
    assert "script-src 'self'" in r.headers["content-security-policy"]
    assert app_client.get("/api/me").headers["cache-control"] == "no-store"


def test_settings_and_trust_rules(app_client):
    s = app_client.put("/api/settings", json={"assistant_name": "Nova",
                                              "trusted_tools": ["run_command"]}).json()
    assert s["assistant_name"] == "Nova" and s["trusted_tools"] == ["run_command"]
    r = app_client.put("/api/settings", json={"trusted_tools": ["delete_file"]})
    assert r.status_code == 400
    assert app_client.get("/manifest.webmanifest").json()["short_name"] == "Nova"


def test_memory_crud(app_client):
    m = app_client.post("/api/memories", json={"content": "Tinsel is my main project",
                                               "category": "project"}).json()
    assert app_client.get("/api/memories?q=tinsel").json()[0]["id"] == m["id"]
    app_client.patch(f"/api/memories/{m['id']}", json={"content": "Tinsel Connect too"})
    assert app_client.get("/api/memories").json()[0]["content"] == "Tinsel Connect too"
    bad = app_client.post("/api/memories", json={"content": "my api key is sk-123"})
    assert bad.status_code == 400
    assert app_client.delete(f"/api/memories/{m['id']}").json()["ok"]
    assert app_client.get("/api/memories").json() == []


def test_chat_flow_with_agent_and_approval(hub, app_client, actions, launched):
    # TestClient runs the app in its own event loop; attach the fake agent there.
    app_client.portal.call(attach_fake_agent, hub, actions)
    conv = app_client.post("/api/conversations").json()
    app_client.post(f"/api/conversations/{conv['id']}/messages",
                    json={"text": "Open VS Code on my laptop and open the Tinsel project."})
    data = _wait(app_client, conv["id"], lambda d: any(
        m["role"] == "assistant" and m["content"] for m in d["messages"]))
    assert data["tasks"][0]["status"] == "succeeded"
    assert launched, "the editor was launched"
    devices = app_client.get("/api/devices").json()
    assert any(d["kind"] == "agent" and d["online"] for d in devices)

    app_client.post(f"/api/conversations/{conv['id']}/messages",
                    json={"text": "run tests in tinsel"})
    pending = _wait_tasks(app_client, "awaiting_approval")
    tid = pending[0]["id"]
    assert app_client.post(f"/api/tasks/{tid}/approve").status_code == 200
    assert app_client.post(f"/api/tasks/{tid}/approve").status_code == 409
    done = _wait(app_client, conv["id"], lambda d: any(
        m["role"] == "assistant" and "passed" in m["content"] for m in d["messages"]))
    assert any(t["id"] == tid and t["status"] == "succeeded" for t in done["tasks"])
    events = app_client.get(f"/api/tasks/{tid}").json()["events"]
    assert [e["kind"] for e in events][:2] == ["created", "approved"]
    audit = [a["event"] for a in app_client.get("/api/audit").json()]
    assert "task_approved" in audit


def test_files_use_signed_expiring_links(hub, app_client):
    row = hub.files.save("shot.png", b"\x89PNG fake", "image/png")
    url = app_client.get("/api/files").json()[0]["url"]
    with TestClient(create_app(hub=hub)) as anon:
        assert anon.get(url).status_code == 200
        assert anon.get(url.replace("sig=", "sig=0")).status_code == 403
        expired = hub.sign_file(row["id"], int(time.time()) - 1)
        assert anon.get(expired).status_code == 403


def test_revoked_phone_loses_access(hub, app_client):
    other = client_token(hub, "Old phone")
    devices = app_client.get("/api/devices").json()
    old = next(d for d in devices if d["name"] == "Old phone")
    app_client.delete(f"/api/devices/{old['id']}")
    with TestClient(create_app(hub=hub)) as c:
        assert c.get("/api/me", headers={"Authorization": f"Bearer {other}"}).status_code == 401


def test_client_websocket_requires_auth_and_streams_events(hub, app_client):
    with TestClient(create_app(hub=hub)) as c:
        with c.websocket_connect("/ws/client") as ws:
            ws.send_json({"type": "auth", "token": "wrong"})
            try:
                ws.receive_json()
                raise AssertionError("should have closed")
            except Exception:
                pass
        with c.websocket_connect("/ws/client") as ws:
            ws.send_json({"type": "auth", "token": app_client.token})
            assert ws.receive_json()["type"] == "ready"
            c.post("/api/memories", json={"content": "x"},
                   headers={"Authorization": f"Bearer {app_client.token}"})
            conv = c.post("/api/conversations",
                          headers={"Authorization": f"Bearer {app_client.token}"}).json()
            c.post(f"/api/conversations/{conv['id']}/messages", json={"text": "hello"},
                   headers={"Authorization": f"Bearer {app_client.token}"})
            kinds = set()
            for _ in range(6):
                ev = ws.receive_json()
                kinds.add(ev["type"])
                if ev["type"] == "message" and ev["message"]["role"] == "assistant":
                    break
            assert "message" in kinds


def test_voice_endpoint_reports_missing_engine(app_client):
    from tinsel_connect.hub.voice import Transcriber

    if Transcriber.available():
        return
    r = app_client.post("/api/voice/transcribe", content=b"abc",
                        headers={"Content-Type": "audio/mp4"})
    assert r.status_code == 501


def _wait(client, cid, pred, timeout=5):
    end = time.time() + timeout
    while time.time() < end:
        d = client.get(f"/api/conversations/{cid}").json()
        if pred(d):
            return d
        time.sleep(0.05)
    raise AssertionError(f"timed out: {d}")


def _wait_tasks(client, status, timeout=5):
    end = time.time() + timeout
    while time.time() < end:
        tasks = client.get(f"/api/tasks?status={status}").json()
        if tasks:
            return tasks
        time.sleep(0.05)
    raise AssertionError("no task")


def test_cancelling_an_approval_request_declines_it(hub, app_client, actions):
    app_client.portal.call(attach_fake_agent, hub, actions)
    conv = app_client.post("/api/conversations").json()
    app_client.post(f"/api/conversations/{conv['id']}/messages",
                    json={"text": "run tests in tinsel"})
    tid = _wait_tasks(app_client, "awaiting_approval")[0]["id"]
    assert app_client.post(f"/api/tasks/{tid}/cancel").json()["ok"]
    assert app_client.get(f"/api/tasks/{tid}").json()["status"] == "rejected"

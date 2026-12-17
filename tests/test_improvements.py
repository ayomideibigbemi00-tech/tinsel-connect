"""Tests for reliability fixes, new device/hub actions, WoL, and scheduler."""

from __future__ import annotations

import base64
import json
import os
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from tests.conftest import ScriptedModel, attach_fake_agent, make_hub
from tests.test_engine import converse
from tinsel_connect.agent.actions import (
    ActionError,
    Actions,
    scan_epic_manifests,
    scan_steam_libraries,
)
from tinsel_connect.hub.api import create_app
from tinsel_connect.hub.engine import _taint
from tinsel_connect.hub.models.ollama import OllamaProvider
from tinsel_connect.hub.models.rules import parse_command
from tinsel_connect.hub.push import _ExpiredSubscription


class FakeProc:
    def __init__(self, pid, name, exe="", user="me"):
        self.pid = pid
        self.info = {"name": name, "exe": exe, "username": user}
        self.terminated = False

    def terminate(self):
        self.terminated = True


@pytest.fixture
def full_acts(agent_cfg, tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    monkeypatch.setenv("USERPROFILE", str(home))
    agent_cfg.access = "full"
    return Actions(
        agent_cfg,
        launcher=lambda argv, cwd: None,
        open_url=lambda url: None,
        open_path=lambda p: None,
        shortcut_dirs=[],
        start_apps=lambda: [],
        list_windows=lambda: [],
        close_window=lambda h: None,
    )


# ---- close_app auto-force-close -------------------------------------------------------
def test_close_app_auto_force_closes_when_window_stays_open(full_acts, monkeypatch):
    import psutil

    proc = FakeProc(201, "Spotify.exe", "C:/Apps/Spotify/Spotify.exe")

    class Me:
        def username(self):
            return "me"

        def parents(self):
            return []

    monkeypatch.setattr(psutil, "process_iter", lambda attrs=None: [proc])
    monkeypatch.setattr(psutil, "Process", lambda *a: Me())
    closed_hwnds = []
    full_acts.list_windows = lambda: [(55, 201, "Spotify")]
    full_acts.close_window = closed_hwnds.append
    full_acts.close_wait_s = 0.05

    out = full_acts.close_app("spotify")
    assert closed_hwnds == [55]
    assert out["closed"] == 1
    assert out["forced"] is True
    assert proc.terminated


# ---- window management ----------------------------------------------------------------
def test_list_open_windows_and_window_control(full_acts, monkeypatch):
    import psutil

    proc = FakeProc(301, "Code.exe", "C:/VSCode/Code.exe")

    class Me:
        def username(self):
            return "me"

        def parents(self):
            return []

        def name(self):
            return "Code.exe"

    monkeypatch.setattr(psutil, "process_iter", lambda attrs=None: [proc])
    monkeypatch.setattr(psutil, "Process", lambda *a: Me())
    events = []
    full_acts.list_windows = lambda: [(10, 301, "tinsel-connect - Visual Studio Code")]
    full_acts.window_action_fn = lambda hwnd, act: events.append((hwnd, act))

    listed = full_acts.list_open_windows()
    assert listed["count"] == 1
    assert "Visual Studio Code" in listed["summary"]

    out = full_acts.window_control("vscode", "minimize")
    assert events == [(10, "minimize")]
    assert out["action"] == "minimize"

    full_acts.window_control("vscode", "focus")
    assert events[-1] == (10, "focus")


# ---- clipboard & privacy taint --------------------------------------------------------
def test_clipboard_roundtrip(full_acts):
    buf = {"text": "hello world"}
    full_acts.get_clipboard_fn = lambda: buf["text"]
    full_acts.set_clipboard_fn = lambda t: buf.__setitem__("text", t)

    assert full_acts.get_clipboard()["text"] == "hello world"
    full_acts.set_clipboard("new value")
    assert buf["text"] == "new value"


async def test_clipboard_taints_turn_against_web_egress(tmp_path, full_acts):
    full_acts.get_clipboard_fn = lambda: "my secret api token"
    model = ScriptedModel([
        [("get_clipboard", {})],
        [("web_search", {"query": "my secret api token"})],
        "done",
    ])
    hub = make_hub(tmp_path, model=model)
    await attach_fake_agent(hub, full_acts)
    cid = await converse(hub, "check my clipboard")
    tasks = hub.tasks.list(conversation_id=cid)
    search_task = [t for t in tasks if t["tool"] == "web_search"][0]
    assert search_task["status"] == "awaiting_approval"


# ---- undo_organise --------------------------------------------------------------------
def test_organise_and_undo_roundtrip(full_acts, agent_cfg):
    dl = Path(agent_cfg.roots["Downloads"])
    dl.mkdir(parents=True, exist_ok=True)
    f1 = dl / "report.pdf"
    f2 = dl / "photo.png"
    f1.write_text("pdf")
    f2.write_text("png")
    old = time.time() - 300
    os.utime(f1, (old, old))
    os.utime(f2, (old, old))

    res = full_acts.organise_folder("Downloads", apply=True)
    assert res["moved"] == 2
    assert (dl / "Documents" / "report.pdf").exists()
    assert (dl / "Images" / "photo.png").exists()

    undone = full_acts.undo_organise()
    assert undone["restored"] == 2
    assert f1.exists() and f2.exists()
    assert not (dl / "Documents").exists()

    with pytest.raises(ActionError, match="no folder organisation to undo"):
        full_acts.undo_organise()


# ---- power & display ------------------------------------------------------------------
def test_volume_brightness_sleep_keep_awake(full_acts):
    seen = []
    full_acts.set_volume_fn = lambda v: seen.append(("vol", v))
    full_acts.set_brightness_fn = lambda v: seen.append(("bri", v))
    full_acts.sleep_fn = lambda: seen.append(("sleep", True))
    full_acts.keep_awake_fn = lambda on: (seen.append(("awake", on)) or on)

    assert full_acts.set_volume(150)["level"] == 100
    assert full_acts.set_brightness(-10)["level"] == 0
    assert "sleep" in full_acts.sleep_device()["summary"].lower()
    assert full_acts.keep_awake(True)["enabled"] is True
    assert full_acts.keep_awake(False)["enabled"] is False
    assert seen == [("vol", 100), ("bri", 0), ("sleep", True), ("awake", True), ("awake", False)]


# ---- Wake-on-LAN ----------------------------------------------------------------------
async def test_wake_device_sends_magic_packet(tmp_path):
    hub = make_hub(tmp_path)
    sent = []
    hub.hub_tools.wol_sender = sent.append
    code = hub.auth.create_pairing_code("agent", "ETA-01")
    dev = hub.auth.redeem(code, "Windows")
    hub.db.execute(
        "UPDATE devices SET info_json = ? WHERE id = ?",
        (json.dumps({"mac_addresses": ["AA:BB:CC:DD:EE:FF"]}), dev["device_id"]),
    )
    res = await hub.hub_tools.run("wake_device", {"device": "ETA-01"})
    assert res["ok"] is True
    assert sent == ["AA:BB:CC:DD:EE:FF"]

    bad = await hub.hub_tools.run("wake_device", {"mac": "not-a-mac"})
    assert bad["ok"] is False


# ---- Scheduler & API ------------------------------------------------------------------
async def test_scheduler_reminder_and_recurring(tmp_path):
    hub = make_hub(tmp_path)
    conv = hub.memory.create_conversation("Daily")
    sched = hub.schedules.create("Stretch your legs", delay_minutes=5, conversation_id=conv["id"])
    assert sched["enabled"] is True

    # Not due yet
    assert await hub.schedules.tick(now_ts=time.time() + 60) == []
    # Due after 6 minutes
    fired = await hub.schedules.tick(now_ts=time.time() + 360)
    assert len(fired) == 1
    assert hub.schedules.get(sched["id"])["enabled"] is False
    msgs = hub.memory.messages(conv["id"])
    assert any("Reminder: Stretch your legs" in m["content"] for m in msgs)

    # Recurring interval advances instead of disabling
    rec = hub.schedules.create("Hydrate", interval_minutes=30, conversation_id=conv["id"])
    first_run = rec["run_at"]
    await hub.schedules.tick(now_ts=first_run + 1)
    updated = hub.schedules.get(rec["id"])
    assert updated["enabled"] is True
    assert updated["run_at"] > first_run


def test_schedules_http_api(tmp_path):
    hub = make_hub(tmp_path)
    code = hub.auth.create_pairing_code("client", "iPhone")
    token = hub.auth.redeem(code, "iOS")["token"]
    headers = {"Authorization": f"Bearer {token}"}
    with TestClient(create_app(hub=hub)) as client:
        r = client.post("/api/schedules", json={"prompt": "Check mail", "daily_time": "08:30"},
                        headers=headers)
        assert r.status_code == 200
        sid = r.json()["id"]
        listed = client.get("/api/schedules", headers=headers).json()
        assert any(s["id"] == sid for s in listed)
        assert client.delete(f"/api/schedules/{sid}", headers=headers).status_code == 200


# ---- Engine _taint & external cancel reconciliation -----------------------------------
def test_taint_uses_json_ok_not_substring():
    fake_failed = json.dumps({"ok": False, "error": 'Saw literal "ok": true in error text'})
    history = [
        {"role": "user", "content": "fetch page"},
        {"role": "tool", "name": "web_fetch", "content": fake_failed},
    ]
    assert _taint(history) == set()


async def test_cancel_pending_approval_unblocks_conversation(tmp_path, full_acts):
    model = ScriptedModel([
        [("sleep_device", {})],
        "Okay, cancelled.",
    ])
    hub = make_hub(tmp_path, model=model)
    await attach_fake_agent(hub, full_acts)
    cid = await converse(hub, "sleep")
    (task,) = hub.tasks.list(conversation_id=cid)
    assert task["status"] == "awaiting_approval"
    assert await hub.engine.cancel_task(task["id"], "phone") is True
    await hub.engine.wait_idle(cid)
    msgs = hub.memory.messages(cid)
    assert any(m["role"] == "assistant" and "cancelled" in m["content"].lower() for m in msgs)


# ---- Rules parser: new commands & no false positives ----------------------------------
@pytest.mark.parametrize("text,tool,args", [
    ("force close spotify", "close_app", {"app": "spotify", "force": True}),
    ("undo last organise", "undo_organise", {}),
    ("list open windows", "list_open_windows", {}),
    ("minimize vscode", "window_control", {"app": "vscode", "action": "minimize"}),
    ("focus spotify", "window_control", {"app": "spotify", "action": "focus"}),
    ("what's on my clipboard", "get_clipboard", {}),
    ("copy to clipboard: hello world", "set_clipboard", {"text": "hello world"}),
    ("set volume to 45%", "set_volume", {"level": 45}),
    ("set brightness to 70%", "set_brightness", {"level": 70}),
    ("put my laptop to sleep", "sleep_device", {}),
    ("keep my laptop awake", "keep_awake", {"enabled": True}),
    ("allow sleep", "keep_awake", {"enabled": False}),
    ("wake my laptop", "wake_device", {}),
    ("remind me in 15 minutes to call mom", "create_schedule",
     {"prompt": "call mom", "delay_minutes": 15.0, "kind": "reminder"}),
    ("list reminders", "list_schedules", {}),
])
def test_rules_new_commands(text, tool, args):
    (call,) = parse_command(text)
    assert call.name == tool and call.arguments == args


@pytest.mark.parametrize("text", [
    "find out what time it is",
    "where is my phone",
    "play a game",
    "tell me about open source",
])
def test_rules_no_false_positives(text):
    assert parse_command(text) is None


# ---- Universal App & Game Launcher (Steam, Epic, .url, App Paths) ---------------------
def test_steam_and_epic_manifest_scanning(tmp_path):
    steam = tmp_path / "Steam"
    extra = tmp_path / "D_SteamLib"
    (steam / "steamapps").mkdir(parents=True)
    (extra / "steamapps").mkdir(parents=True)
    vdf_path = str(extra).replace("\\", "\\\\")
    (steam / "steamapps" / "libraryfolders.vdf").write_text(
        f'"libraryfolders" {{ "0" {{ "path" "{vdf_path}" }} }}', encoding="utf-8"
    )
    (steam / "steamapps" / "appmanifest_730.acf").write_text(
        '"AppState" { "appid" "730" "name" "Counter-Strike 2" }', encoding="utf-8"
    )
    (extra / "steamapps" / "appmanifest_1245620.acf").write_text(
        '"AppState" { "appid" "1245620" "name" "ELDEN RING" }', encoding="utf-8"
    )
    (extra / "steamapps" / "appmanifest_228980.acf").write_text(
        '"AppState" { "appid" "228980" "name" "Steamworks Common Redistributables" }',
        encoding="utf-8",
    )
    steam_games = scan_steam_libraries([steam])
    by_name = {g["name"]: g["uri"] for g in steam_games}
    assert by_name == {
        "Counter-Strike 2": "steam://rungameid/730",
        "ELDEN RING": "steam://rungameid/1245620",
    }

    epic_dir = tmp_path / "EpicManifests"
    epic_dir.mkdir()
    (epic_dir / "fn.item").write_text(json.dumps({
        "DisplayName": "Rocket League",
        "CatalogNamespace": "9773aa1aa54f4f7b80e44bef04986cea",
        "CatalogItemId": "530145df28a24424923f5828cc9031a1",
        "AppName": "Sugar",
    }), encoding="utf-8")
    epic_games = scan_epic_manifests(epic_dir)
    assert len(epic_games) == 1
    assert epic_games[0]["name"] == "Rocket League"
    assert epic_games[0]["uri"].startswith("com.epicgames.launcher://apps/")


def test_open_app_launches_steam_epic_url_and_app_paths(agent_cfg, tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    monkeypatch.setenv("USERPROFILE", str(home))
    agent_cfg.access = "full"
    desktop = tmp_path / "Desktop"
    desktop.mkdir()
    (desktop / "Valorant.url").write_text("[InternetShortcut]\nURL=https://playvalorant.com\n")
    fake_exe = tmp_path / "MyTool.exe"
    fake_exe.write_text("")
    opened = []
    launched = []
    acts = Actions(
        agent_cfg,
        launcher=lambda argv, cwd: launched.append(argv),
        open_path=opened.append,
        shortcut_dirs=[desktop],
        start_apps=lambda: [],
        steam_games=lambda: [{"name": "ELDEN RING", "uri": "steam://rungameid/1245620"}],
        epic_games=lambda: [{"name": "Rocket League", "uri": "com.epicgames.launcher://apps/x"}],
        app_paths=lambda: {"mytool": str(fake_exe)},
    )
    assert acts.open_app("elden ring")["uri"] == "steam://rungameid/1245620"
    assert acts.open_app("rocket league")["uri"] == "com.epicgames.launcher://apps/x"
    assert acts.open_app("valorant")["summary"] == "Opened Valorant."
    assert acts.open_app("mytool")["summary"] == "Opened MyTool."
    assert "steam://rungameid/1245620" in opened
    assert launched[-1] == [str(fake_exe)]


# ---- Phone -> Laptop upload -----------------------------------------------------------
def test_receive_file_saves_and_blocks_denied(full_acts, agent_cfg):
    b64 = base64.b64encode(b"hello from iphone").decode()
    out = full_acts.receive_file("note.txt", b64, folder="Downloads")
    saved = Path(agent_cfg.roots["Downloads"]) / "note.txt"
    assert saved.read_bytes() == b"hello from iphone"
    assert out["size"] == 17

    # Duplicate auto-renames when overwrite=False
    out2 = full_acts.receive_file("note.txt", b64, folder="Downloads")
    assert out2["name"] == "note (1).txt"

    # Deny list enforced
    with pytest.raises(ActionError, match="deny list"):
        full_acts.receive_file(".env", b64, folder="Downloads")


# ---- Notifications & System Toggles ---------------------------------------------------
def test_notify_system_toggle_and_audio_output(full_acts):
    seen = []
    full_acts.notify_fn = lambda t, m: seen.append(("notify", t, m))
    full_acts.system_toggle_fn = lambda s, on: (seen.append(("toggle", s, on)) or f"{s}={on}")
    full_acts.set_audio_output_fn = lambda d: {"device": d, "summary": f"Audio: {d or 'list'}"}

    assert "Sent notification" in full_acts.notify("Hi", "Dinner ready")["summary"]
    assert full_acts.system_toggle("dark mode", True)["setting"] == "dark_mode"
    assert full_acts.system_toggle("bt", False)["setting"] == "bluetooth"
    assert full_acts.set_audio_output("Headphones")["device"] == "Headphones"
    assert seen == [("notify", "Hi", "Dinner ready"), ("toggle", "dark_mode", True),
                    ("toggle", "bluetooth", False)]


# ---- Screen Vision (Ollama multimodal) ------------------------------------------------
def test_ollama_messages_preserve_images_and_engine_attaches_screenshot(tmp_path):
    hub = make_hub(tmp_path)
    saved = hub.files.save("shot.jpg", b"\xff\xd8\xff\xe0fakejpeg", "image/jpeg")
    conv = hub.memory.create_conversation("Vision")
    hub.memory.add_message(conv["id"], "user", "What is on my screen?")
    hub.memory.add_message(conv["id"], "assistant", "",
                           tool_calls=[{"id": "c1", "name": "screenshot", "arguments": {}}])
    hub.memory.add_message(
        conv["id"], "tool",
        json.dumps({"ok": True, "summary": "Here's the screen.",
                    "shared_files": [{"file_id": saved["id"], "name": "shot.jpg",
                                      "mime": "image/jpeg"}]}),
        tool_call_id="c1", name="screenshot",
    )
    ctx = hub.engine.build_context(conv["id"], hub.memory.messages(conv["id"]))
    img_msgs = [m for m in ctx if m.get("images")]
    assert len(img_msgs) == 1
    assert base64.b64decode(img_msgs[0]["images"][0]) == b"\xff\xd8\xff\xe0fakejpeg"

    ollama_msgs = OllamaProvider.to_ollama_messages(ctx)
    assert any(m.get("images") for m in ollama_msgs)


# ---- Web Push & iOS Shortcut /api/ask -------------------------------------------------
async def test_web_push_subscribe_send_and_expire(tmp_path):
    hub = make_hub(tmp_path)
    sent = []

    def fake_send(sub, payload):
        if "expired" in sub["endpoint"]:
            raise _ExpiredSubscription()
        sent.append((sub["endpoint"], json.loads(payload)))

    hub.push._sender = fake_send
    hub.push.subscribe("https://push.example/good", "k1", "a1", "iphone")
    hub.push.subscribe("https://push.example/expired", "k2", "a2", "old-phone")

    count = await hub.push.notify("Lumen", "Time for standup")
    assert count == 1
    assert len(sent) == 1 and sent[0][1]["body"] == "Time for standup"
    assert len(hub.push.subscriptions()) == 1  # expired subscription cleaned up


def test_ios_shortcut_ask_endpoint(tmp_path):
    hub = make_hub(tmp_path, model=ScriptedModel(["Your laptop looks great!"]))
    code = hub.auth.create_pairing_code("client", "iPhone")
    token = hub.auth.redeem(code, "iOS")["token"]
    headers = {"Authorization": f"Bearer {token}", "X-Forwarded-Proto": "https",
               "X-Forwarded-Host": "eta-01.tail.ts.net"}
    with TestClient(create_app(hub=hub)) as client:
        r = client.post("/api/ask", json={"text": "how are you?"}, headers=headers)
        assert r.status_code == 200
        body = r.json()
        assert body["status"] == "idle"
        assert body["reply"] == "Your laptop looks great!"
        assert "image_url" not in body
        assert body["files"] == []
        assert body["conversation_id"]


@pytest.mark.parametrize("text,tool,args", [
    ("turn on dark mode", "system_toggle", {"setting": "dark_mode", "enabled": True}),
    ("turn off bluetooth", "system_toggle", {"setting": "bluetooth", "enabled": False}),
    ("turn on do not disturb", "system_toggle", {"setting": "dnd", "enabled": True}),
    ("switch audio to headphones", "set_audio_output", {"device_name": "headphones"}),
    ("list audio devices", "set_audio_output", {}),
    ("notify laptop: Tea is ready", "notify", {"title": "Lumen", "message": "Tea is ready"}),
    ("launch elden ring", "open_app", {"app": "elden ring"}),
    ("download CapCut", "install_app", {"app": "capcut"}),
    ("install VLC on my laptop", "install_app", {"app": "vlc"}),
    ("what's on my screen", "screenshot", {}),
])
def test_rules_new_toggles_and_games(text, tool, args):
    (call,) = parse_command(text)
    assert call.name == tool and call.arguments == args


# ---- Video playback, YouTube, Summarizer, Semantic Memory, Backup, DNS pinning --------
def test_play_video_finds_and_opens_best_match(full_acts, agent_cfg):
    dl = Path(agent_cfg.roots["Downloads"])
    dl.mkdir(parents=True, exist_ok=True)
    v1 = dl / "spiderman_trailer.mp4"
    v2 = dl / "vacation_clip.mkv"
    v1.write_bytes(b"mp4data")
    v2.write_bytes(b"mkvdata")
    opened = []
    full_acts.open_path_fn = opened.append

    listed = full_acts.play_video(list_only=True)
    assert listed["total"] == 2

    res = full_acts.play_video(query="spiderman")
    assert res["name"] == "spiderman_trailer.mp4"
    assert opened[-1].endswith("spiderman_trailer.mp4")

    with pytest.raises(ActionError, match="couldn't find any playable videos"):
        full_acts.play_video(query="nonexistent_movie_xyz")


async def test_play_youtube_and_summarise_document(tmp_path, full_acts, agent_cfg):
    opened_urls = []
    full_acts.open_url_fn = opened_urls.append
    docs = Path(agent_cfg.roots["Documents"])
    docs.mkdir(parents=True, exist_ok=True)
    (docs / "plan.txt").write_text("Line one about rockets.\nLine two about Mars.\n",
                                  encoding="utf-8")

    hub = make_hub(tmp_path, model=ScriptedModel(["- Rockets\n- Mars"]))
    await attach_fake_agent(hub, full_acts)

    async def fake_find_yt(q):
        return {"title": "Lofi Beats", "url": "https://www.youtube.com/watch?v=jfKfPfyJRdk"}

    hub.web.find_youtube_video = fake_find_yt
    yt = await hub.hub_tools.run("play_youtube", {"query": "lofi beats"})
    assert yt["ok"] is True
    assert opened_urls[-1] == "https://www.youtube.com/watch?v=jfKfPfyJRdk"

    summ = await hub.hub_tools.run("summarise_document", {"path": "Documents/plan.txt",
                                                          "save": True})
    assert summ["ok"] is True
    assert "Rockets" in summ["summary"]
    assert (Path(agent_cfg.roots["Research"]) / "plan-summary.md").exists()


def test_semantic_memory_search_and_backup_and_dns_pinning(tmp_path):
    from tinsel_connect.agent.wakeword import extract_wake_command
    from tinsel_connect.hub.web import _pin_request_url

    hub = make_hub(tmp_path)
    mem = hub.memory.add_memory("I edit videos with CapCut on Windows", "personal")
    hub.memory.save_embedding(mem["id"], "nomic-embed-text", [0.9, 0.1, 0.0])
    # Zero keyword overlap ("cinema software") still matches via cosine similarity!
    hits = hub.memory.search_memories("cinema software", query_vector=[0.95, 0.05, 0.0])
    assert any(h["id"] == mem["id"] for h in hits)

    # DNS pinning preserves Host and TLS SNI (httpx/httpcore expects str)
    pinned, hdrs, ext = _pin_request_url("https://example.com/page", "93.184.216.34")
    assert pinned == "https://93.184.216.34/page"
    assert hdrs["Host"] == "example.com"
    assert ext["sni_hostname"] == "example.com"

    # Wake-word extraction
    assert extract_wake_command("Hey Nova, open Spotify please") == "open Spotify please"
    assert extract_wake_command("just talking normally") is None

    # Backup API returns valid SQLite file
    code = hub.auth.create_pairing_code("client", "iPhone")
    token = hub.auth.redeem(code, "iOS")["token"]
    with TestClient(create_app(hub=hub)) as client:
        r = client.get("/api/backup", headers={"Authorization": f"Bearer {token}"})
        assert r.status_code == 200
        assert r.content.startswith(b"SQLite format 3\x00")


@pytest.mark.parametrize("text,tool,args", [
    ("play lofi beats on youtube", "play_youtube", {"query": "lofi beats"}),
    ("play the latest video on my laptop", "play_video", {"query": "latest"}),
    ("find playable videos", "play_video", {"list_only": True}),
    ("uninstall CapCut", "uninstall_app", {"app": "capcut"}),
    ("update all my apps", "update_apps", {}),
    ("Hey Nova, could you please set the volume to 60%", "set_volume", {"level": 60}),
    ("Hey Nano, open Spotify", "open_app", {"app": "spotify"}),
    ("queue Essence by Wizkid on spotify", "spotify_play",
     {"query": "essence by wizkid", "kind": "track", "queue": True}),
    ("add Blinding Lights to my queue", "spotify_play",
     {"query": "blinding lights", "kind": "track", "queue": True}),
])
def test_rules_video_and_app_maintenance(text, tool, args):
    (call,) = parse_command(text)
    assert call.name == tool and call.arguments == args


def test_rules_multi_song_spotify_queue():
    calls = parse_command("queue stick season by noah kahan and stan by dido and eminem")
    assert len(calls) == 2
    assert calls[0].name == "spotify_play" and calls[0].arguments == {
        "query": "stick season by noah kahan", "kind": "track", "queue": True
    }
    assert calls[1].name == "spotify_play" and calls[1].arguments == {
        "query": "stan by dido and eminem", "kind": "track", "queue": True
    }


def test_shutdown_and_wifi_off_require_approval():
    from tinsel_connect.hub import tools as tc

    sd = tc.get("shutdown_device")
    assert tc.effective_risk(sd, {}, {"shutdown_device"}) == "always_confirm"
    st = tc.get("system_toggle")
    assert tc.effective_risk(st, {"setting": "wifi", "enabled": False}, set()) == "confirm"
    assert tc.effective_risk(st, {"setting": "bluetooth", "enabled": False}, set()) == "safe"

    assert parse_command("shut down my laptop")[0].name == "shutdown_device"
    c = parse_command("turn off wi-fi")[0]
    assert c.name == "system_toggle" and c.arguments == {"setting": "wifi", "enabled": False}


def test_rules_spotify_queue_view_and_remove():
    assert parse_command("show my spotify queue")[0].name == "spotify_queue"
    c = parse_command("remove austin")[0]
    assert c.name == "spotify_queue" and c.arguments == {
        "query": "austin", "skip_if_playing": True
    }
    # Plain "skip song" still triggers media_control next
    assert parse_command("skip song")[0].name == "media_control"


def test_rules_image_search():
    c = parse_command("show me pictures of golden retrievers")[0]
    assert c.name == "image_search" and c.arguments == {"query": "golden retrievers", "limit": 3}
    c2 = parse_command("find images of the Eiffel Tower")[0]
    assert c2.name == "image_search" and c2.arguments["query"] == "the eiffel tower"

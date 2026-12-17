"""Comprehensive tests for every macOS agent command and app launcher."""

from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from tinsel_connect.agent import actions as act_mod
from tinsel_connect.agent.actions import ActionError, Actions
from tinsel_connect.agent.config import AgentConfig
from tinsel_connect.hub.models.rules import parse_command


def _mac_actions(tmp_path: Path, apps: list[dict] | None = None, launched: list | None = None):
    cfg = AgentConfig(device_name="MacBook-Pro", access="full", roots={"Home": str(tmp_path)})
    launch_log = launched if launched is not None else []
    urls: list[str] = []
    act = Actions(
        cfg,
        launcher=lambda argv, cwd: launch_log.append((argv, cwd)),
        open_url=lambda url: urls.append(url),
        start_apps=lambda: apps or [],
        steam_games=lambda: [],
        epic_games=lambda: [],
        app_paths=lambda: {},
    )
    return act, launch_log, urls


def test_macos_open_app_from_applications_bundle(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(act_mod.sys, "platform", "darwin")
    safari_app = "/System/Volumes/Preboot/Cryptexes/App/System/Applications/Safari.app"
    apps = [
        {"name": "WhatsApp", "appid": "/Applications/WhatsApp.app"},
        {"name": "Spotify", "appid": "/Applications/Spotify.app"},
        {"name": "Safari", "appid": safari_app},
    ]
    act, launched, _ = _mac_actions(tmp_path, apps=apps)

    out_wa = act.open_app("whatsapp")
    assert out_wa["app"] == "WhatsApp"
    assert launched[-1][0] == ["open", "-a", "/Applications/WhatsApp.app"]

    out_sp = act.open_app("Spotify")
    assert out_sp["app"] == "Spotify"
    assert launched[-1][0] == ["open", "-a", "/Applications/Spotify.app"]

    out_sf = act.open_app("safari")
    assert out_sf["app"] == "Safari"
    assert launched[-1][0] == [
        "open", "-a", "/System/Volumes/Preboot/Cryptexes/App/System/Applications/Safari.app"
    ]


def test_macos_open_app_launch_services_fallback(tmp_path: Path, monkeypatch):
    """Apps not in standard folders (e.g. App Store / iOS-on-Mac) resolve via `open -Ra`."""
    monkeypatch.setattr(act_mod.sys, "platform", "darwin")
    act, launched, _ = _mac_actions(tmp_path, apps=[])

    def fake_run(argv, **kwargs):
        if argv[:2] == ["open", "-Ra"] and argv[2].lower() == "whatsapp":
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        return SimpleNamespace(returncode=1, stdout="", stderr="Unable to find application")

    monkeypatch.setattr(act_mod.subprocess, "run", fake_run)

    out = act.open_app("WhatsApp")
    assert out["app"] == "WhatsApp"
    assert launched[-1][0] == ["open", "-a", "WhatsApp"]

    with pytest.raises(ActionError) as exc:
        act.open_app("DefinitelyNotAnAppXYZ")
    assert "App Store or Homebrew" in str(exc.value)
    assert "winget" not in str(exc.value)


def test_macos_open_new_window_routes_to_browser(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(act_mod.sys, "platform", "darwin")
    for phrase in ("Open a new window", "open new browser window", "open a new tab"):
        calls = parse_command(phrase)
        assert calls and calls[0].name == "open_app" and calls[0].arguments["app"] == "browser"

    act, _, urls = _mac_actions(tmp_path, apps=[])
    out = act.open_app("browser")
    assert out["app"] == "Default browser"
    assert urls == ["about:blank"]


def test_macos_close_app_and_focus_window(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(act_mod.sys, "platform", "darwin")
    scripts: list[list[str]] = []

    def fake_run(argv, **kwargs):
        scripts.append(argv)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(act_mod.subprocess, "run", fake_run)
    act, _, _ = _mac_actions(
        tmp_path, apps=[{"name": "WhatsApp", "appid": "/Applications/WhatsApp.app"}]
    )

    closed = act.close_app("WhatsApp")
    assert closed["closed"] == 1
    assert any('tell application "WhatsApp" to quit' in " ".join(c) for c in scripts)

    focused = act.window_control("WhatsApp", "focus")
    assert focused["action"] == "focus"
    assert any('tell application "WhatsApp" to activate' in " ".join(c) for c in scripts)


def test_macos_media_controls_and_status(monkeypatch):
    monkeypatch.setattr(act_mod.sys, "platform", "darwin")
    seen: list[str] = []

    def fake_run(argv, **kwargs):
        seen.append(" ".join(argv))
        return SimpleNamespace(returncode=0, stdout="playing\n", stderr="")

    monkeypatch.setattr(act_mod.subprocess, "run", fake_run)

    assert act_mod.default_media_status() == "playing"
    for key in ("play_pause", "next", "previous", "stop", "volume_up", "volume_down", "mute"):
        act_mod.default_press_key(act_mod.MEDIA_KEYS[key])
    assert any("playpause" in s for s in seen)
    assert any("next track" in s for s in seen)
    assert any("output muted" in s for s in seen)


def test_macos_volume_clipboard_notify_toggles_and_open_path(monkeypatch):
    monkeypatch.setattr(act_mod.sys, "platform", "darwin")
    monkeypatch.setattr(act_mod.os, "name", "posix")
    ran: list[list[str]] = []
    popens: list[list[str]] = []

    def fake_run(argv, **kwargs):
        ran.append(argv)
        return SimpleNamespace(returncode=0, stdout="hello mac\n", stderr="")

    monkeypatch.setattr(act_mod.subprocess, "run", fake_run)
    monkeypatch.setattr(act_mod.subprocess, "Popen", lambda argv, **kw: popens.append(argv))

    act_mod.default_set_volume(0)
    assert any("output muted true" in " ".join(c) for c in ran)
    act_mod.default_set_volume(65)
    assert any("output volume 65 output muted false" in " ".join(c) for c in ran)

    act_mod.default_set_clipboard("copied text")
    assert act_mod.default_get_clipboard() == "hello mac\n"
    assert any(c[0] == "pbcopy" for c in ran)
    assert any(c[0] == "pbpaste" for c in ran)

    act_mod.default_notify("Tinsel", "Build ready")
    assert any("display notification" in " ".join(c) for c in ran)

    assert "Dark mode" in act_mod.default_system_toggle("dark_mode", True)
    assert "Wi-Fi" in act_mod.default_system_toggle("wifi", True)
    assert any(c[0] == "networksetup" for c in ran)

    act_mod.default_open_path("spotify:search:noah")
    assert popens[-1] == ["open", "spotify:search:noah"]


def test_macos_list_windows_and_lock_screen(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(act_mod.sys, "platform", "darwin")

    def fake_run(argv, **kwargs):
        if "System Events" in " ".join(argv) and "unix id" in " ".join(argv):
            return SimpleNamespace(returncode=0, stdout="101|Safari\n202|WhatsApp\n", stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(act_mod.subprocess, "run", fake_run)
    wins = act_mod.default_list_windows()
    assert [(p, t) for _, p, t in wins] == [(101, "Safari"), (202, "WhatsApp")]

    # lock_screen falls back cleanly to osascript Control+Cmd+Q when login.framework is absent
    act, _, _ = _mac_actions(tmp_path)
    out = act.lock_screen()
    assert out["summary"] == "Locked the Mac."


def test_macos_screenshot_uses_screencapture(tmp_path: Path, monkeypatch):
    from PIL import Image

    monkeypatch.setattr(act_mod.sys, "platform", "darwin")

    def fake_run(argv, **kwargs):
        assert argv[0] == "screencapture"
        img = Image.new("RGB", (64, 48), (10, 20, 30))
        img.save(argv[-1], format="JPEG")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(act_mod.subprocess, "run", fake_run)
    act, _, _ = _mac_actions(tmp_path)
    shot = act.screenshot()
    assert shot["width"] == 64 and shot["height"] == 48
    assert shot["attachments"][0]["mime"] == "image/jpeg"


@pytest.mark.skipif(act_mod.sys.platform != "darwin", reason="Runs on real macOS runners only")
def test_real_macos_hardware_commands(tmp_path: Path):
    """Executed on GitHub Actions macos-latest (real Apple Silicon Mac)."""
    apps = act_mod.default_start_apps()
    names = {a["name"].lower() for a in apps}
    assert any(n in names for n in ("safari", "calculator", "notes", "terminal", "finder"))

    act = Actions(AgentConfig(device_name="CI-Mac", access="full", roots={"Home": str(tmp_path)}))
    info = act.system_info()
    assert info["ram_total_gb"] > 0 and "Darwin" in info["os"]

    # Verify `open -Ra` works on a built-in macOS app
    res = subprocess.run(["open", "-Ra", "Calculator"], capture_output=True, timeout=5)
    assert res.returncode == 0

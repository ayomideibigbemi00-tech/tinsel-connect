"""Spotify Web API client: PKCE sign-in, search + play, device wake-up, errors."""

from __future__ import annotations

import json
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from tests.conftest import client_token, make_hub
from tinsel_connect.hub.spotify import SpotifyClient, SpotifyError, redirect_uri_for

CID = "0123456789abcdef0123456789abcdef"


class FakeSpotify:
    def __init__(self):
        self.calls = []
        self.active_device = False
        self.devices = [{"id": "dev1", "name": "ETA-01", "type": "Computer", "is_active": False}]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        path = request.url.path
        if path == "/api/token":
            form = parse_qs(request.content.decode())
            assert form["client_id"] == [CID]
            if form["grant_type"] == ["authorization_code"]:
                assert form["code_verifier"][0]
            return httpx.Response(200, json={"access_token": "AT", "refresh_token": "RT",
                                             "expires_in": 3600})
        assert request.headers["authorization"] == "Bearer AT"
        if path == "/v1/search":
            kind = request.url.params["type"]
            item = {"uri": f"spotify:{kind}:abc1234567", "name": "Essence",
                    "artists": [{"name": "Wizkid"}]}
            return httpx.Response(200, json={f"{kind}s": {"items": [item]}})
        if path == "/v1/me/player/devices":
            return httpx.Response(200, json={"devices": self.devices})
        if path == "/v1/me/player/play":
            if not self.active_device and "device_id" not in request.url.params:
                return httpx.Response(404, json={"error": {"status": 404, "message": "No active",
                                                           "reason": "NO_ACTIVE_DEVICE"}})
            return httpx.Response(204)
        return httpx.Response(404)


@pytest.fixture
def fake():
    return FakeSpotify()


async def _connected(hub, fake):
    hub.db.set_setting("spotify_client_id", CID)
    sp = SpotifyClient(hub.db, transport=httpx.MockTransport(fake))
    url = sp.login_url("https://eta-01.tail48612b.ts.net")
    q = parse_qs(urlparse(url).query)
    assert q["redirect_uri"] == ["https://eta-01.tail48612b.ts.net/api/spotify/callback"]
    assert q["code_challenge_method"] == ["S256"]
    await sp.finish_login("CODE", q["state"][0])
    return sp


async def test_sign_in_and_play_wakes_the_laptop(tmp_path, fake):
    hub = make_hub(tmp_path)
    sp = await _connected(hub, fake)
    assert sp.status() == {"client_id_set": True, "connected": True}
    out = await sp.play("essence wizkid")
    assert out["summary"] == "Playing Essence by Wizkid on ETA-01 on Spotify."
    last = fake.calls[-1]
    assert last.url.params["device_id"] == "dev1"
    assert json.loads(last.content) == {"uris": ["spotify:track:abc1234567"]}


async def test_artist_plays_as_context(tmp_path, fake):
    hub = make_hub(tmp_path)
    sp = await _connected(hub, fake)
    fake.active_device = True
    await sp.play("burna boy", "artist")
    assert json.loads(fake.calls[-1].content) == {"context_uri": "spotify:artist:abc1234567"}


async def test_no_device_tells_model_to_open_spotify(tmp_path, fake):
    hub = make_hub(tmp_path)
    sp = await _connected(hub, fake)
    fake.devices = []
    with pytest.raises(SpotifyError, match="open_app 'spotify'"):
        await sp.play("essence")


async def test_state_is_single_use(tmp_path, fake):
    hub = make_hub(tmp_path)
    hub.db.set_setting("spotify_client_id", CID)
    sp = SpotifyClient(hub.db, transport=httpx.MockTransport(fake))
    state = parse_qs(urlparse(sp.login_url("http://127.0.0.1:8765")).query)["state"][0]
    await sp.finish_login("CODE", state)
    with pytest.raises(SpotifyError, match="expired"):
        await sp.finish_login("CODE", state)


def test_redirect_must_be_https_tailnet_or_loopback():
    assert redirect_uri_for("http://127.0.0.1:8765").endswith("/api/spotify/callback")
    for bad in ("http://eta-01.tail48612b.ts.net", "https://evil.example.com",
                "http://192.168.1.5:8765"):
        with pytest.raises(SpotifyError):
            redirect_uri_for(bad)


async def test_not_connected_message(tmp_path):
    hub = make_hub(tmp_path)
    out = await hub.hub_tools.run("spotify_play", {"query": "x"})
    assert out["ok"] is False and "Connect Spotify" in out["error"]


def test_api_settings_and_login(tmp_path):
    from fastapi.testclient import TestClient

    from tinsel_connect.hub.api import create_app

    hub = make_hub(tmp_path)
    with TestClient(create_app(hub=hub)) as c:
        c.headers["Authorization"] = f"Bearer {client_token(hub)}"
        assert c.put("/api/settings", json={"spotify_client_id": "nope"}).status_code == 422
        s = c.put("/api/settings", json={"spotify_client_id": CID}).json()
        assert s["spotify"] == {"client_id_set": True, "connected": False}
        r = c.post("/api/spotify/login", json={"origin": "https://eta-01.tail48612b.ts.net"})
        assert r.json()["url"].startswith("https://accounts.spotify.com/authorize?")
        bad = c.get("/api/spotify/callback?state=forged&code=x")
        assert "expired" in bad.text
        assert "_spotify_tokens" not in c.get("/api/settings").text


def test_access_log_redacts_callback_code():
    import logging

    from tinsel_connect.hub.api import RedactQuery

    rec = logging.LogRecord("uvicorn.access", logging.INFO, "", 0, '%s - "%s %s HTTP/%s" %d',
                            ("1.2.3.4", "GET", "/api/spotify/callback?code=SECRET&state=x",
                             "1.1", 200), None)
    RedactQuery().filter(rec)
    assert "SECRET" not in rec.getMessage() and "[redacted]" in rec.getMessage()

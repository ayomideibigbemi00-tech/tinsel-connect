"""Spotify playback through the Spotify Web API (needs Spotify Premium).

Free to use: you create your own Spotify developer app (Development Mode, up to five
users, Premium required since February 2026) and paste its Client ID into Settings.
Sign-in uses Authorization Code with PKCE, so there is no client secret to store. The
refresh token stays in the hub's local database and only talks to Spotify.
"""

from __future__ import annotations

import base64
import hashlib
import re
import secrets
import time
from urllib.parse import urlencode, urlparse

import httpx

from .db import Database

AUTH_URL = "https://accounts.spotify.com/authorize"
TOKEN_URL = "https://accounts.spotify.com/api/token"  # noqa: S105 - a URL, not a secret
API = "https://api.spotify.com/v1"
SCOPES = "user-read-playback-state user-modify-playback-state"
KINDS = ("track", "artist", "album", "playlist")
STATE_TTL_S = 600
_LINK_RE = re.compile(r"(?:https?://open\.spotify\.com/(?:intl-\w+/)?|spotify:)"
                      r"(track|album|artist|playlist)[/:]([A-Za-z0-9]{10,40})")
CLIENT_ID_RE = re.compile(r"^[0-9a-f]{32}$")


class SpotifyError(Exception):
    """User-facing failure."""


def redirect_uri_for(origin: str) -> str:
    """The callback address for the app's origin. Spotify accepts HTTPS, or plain HTTP
    only on a loopback address."""
    parsed = urlparse(origin.strip())
    host = parsed.hostname or ""
    ok = (parsed.scheme == "https" and host.endswith(".ts.net")) or (
        parsed.scheme == "http" and host in {"127.0.0.1", "[::1]", "::1"})
    if not ok or parsed.path not in {"", "/"}:
        raise SpotifyError("Open the app through your Tailscale address (https://….ts.net) "
                           "to connect Spotify.")
    return f"{parsed.scheme}://{parsed.netloc}/api/spotify/callback"


class SpotifyClient:
    def __init__(self, db: Database, transport: httpx.AsyncBaseTransport | None = None):
        self.db = db
        self._transport = transport
        self._pending: dict[str, dict] = {}

    # ---- setup -------------------------------------------------------------------
    @property
    def client_id(self) -> str:
        return (self.db.get_setting("spotify_client_id") or "").strip()

    def status(self) -> dict:
        tokens = self.db.get_setting("_spotify_tokens") or {}
        return {"client_id_set": bool(self.client_id), "connected": bool(tokens.get("refresh"))}

    def disconnect(self) -> None:
        self.db.set_setting("_spotify_tokens", {})

    def login_url(self, origin: str) -> str:
        if not self.client_id:
            raise SpotifyError("Paste your Spotify app's Client ID in Settings first.")
        redirect = redirect_uri_for(origin)
        verifier = secrets.token_urlsafe(64)
        challenge = base64.urlsafe_b64encode(
            hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        state = secrets.token_urlsafe(24)
        now = time.time()
        self._pending = {k: v for k, v in self._pending.items() if v["at"] > now - STATE_TTL_S}
        self._pending[state] = {"verifier": verifier, "redirect": redirect, "at": now}
        return AUTH_URL + "?" + urlencode({
            "client_id": self.client_id, "response_type": "code", "redirect_uri": redirect,
            "code_challenge_method": "S256", "code_challenge": challenge, "state": state,
            "scope": SCOPES})

    async def finish_login(self, code: str, state: str) -> None:
        pending = self._pending.pop(state, None)
        if not pending or pending["at"] < time.time() - STATE_TTL_S:
            raise SpotifyError("That sign-in link expired. Start again from Settings.")
        data = await self._token({"grant_type": "authorization_code", "code": code,
                                  "redirect_uri": pending["redirect"],
                                  "client_id": self.client_id,
                                  "code_verifier": pending["verifier"]})
        self._save(data)

    # ---- tokens ------------------------------------------------------------------
    async def _token(self, form: dict) -> dict:
        async with httpx.AsyncClient(timeout=15, transport=self._transport) as http:
            resp = await http.post(TOKEN_URL, data=form)
        if resp.status_code != 200:
            detail = _error_text(resp)
            raise SpotifyError(f"Spotify sign-in failed: {detail}")
        return resp.json()

    def _save(self, data: dict) -> None:
        old = self.db.get_setting("_spotify_tokens") or {}
        self.db.set_setting("_spotify_tokens", {
            "access": data["access_token"],
            "refresh": data.get("refresh_token") or old.get("refresh"),
            "expires": time.time() + int(data.get("expires_in", 3600)) - 60})

    async def _access_token(self) -> str:
        tokens = self.db.get_setting("_spotify_tokens") or {}
        if not tokens.get("refresh"):
            raise SpotifyError("Spotify isn't connected yet. Open Settings in the app and tap "
                               "Connect Spotify.")
        if tokens.get("access") and tokens.get("expires", 0) > time.time():
            return tokens["access"]
        data = await self._token({"grant_type": "refresh_token",
                                  "refresh_token": tokens["refresh"],
                                  "client_id": self.client_id})
        self._save(data)
        return data["access_token"]

    async def _api(self, method: str, path: str, **kwargs) -> httpx.Response:
        token = await self._access_token()
        async with httpx.AsyncClient(timeout=15, transport=self._transport) as http:
            return await http.request(method, API + path,
                                      headers={"Authorization": f"Bearer {token}"}, **kwargs)

    # ---- playback ----------------------------------------------------------------
    async def find(self, query: str, kind: str = "track") -> dict:
        link = _LINK_RE.search(query)
        if link:
            return {"uri": f"spotify:{link.group(1)}:{link.group(2)}", "name": query,
                    "kind": link.group(1)}
        kind = kind if kind in KINDS else "track"
        resp = await self._api("GET", "/search", params={"q": query[:200], "type": kind,
                                                        "limit": 5})
        if resp.status_code != 200:
            raise SpotifyError(f"Spotify search failed: {_error_text(resp)}")
        items = [i for i in (resp.json().get(f"{kind}s") or {}).get("items") or [] if i]
        if not items:
            raise SpotifyError(f"Spotify found no {kind} matching '{query}'.")
        item = items[0]
        by = ", ".join(a["name"] for a in item.get("artists") or [] if a.get("name"))
        if not by and kind == "playlist":
            by = (item.get("owner") or {}).get("display_name") or ""
        return {"uri": item["uri"], "kind": kind,
                "name": item.get("name", query) + (f" by {by}" if by else "")}

    async def play(self, query: str, kind: str = "track") -> dict:
        found = await self.find(query, kind)
        body = ({"uris": [found["uri"]]} if found["kind"] == "track"
                else {"context_uri": found["uri"]})
        resp = await self._api("PUT", "/me/player/play", json=body)
        device_name = None
        if resp.status_code == 404:  # no active device: wake the best one
            device = await self._pick_device()
            device_name = device["name"]
            resp = await self._api("PUT", "/me/player/play", params={"device_id": device["id"]},
                                   json=body)
        if resp.status_code not in (200, 202, 204):
            raise SpotifyError(f"Spotify couldn't start playback: {_error_text(resp)}")
        where = f" on {device_name}" if device_name else ""
        return {"uri": found["uri"], "playing": found["name"],
                "summary": f"Playing {found['name']}{where} on Spotify."}

    async def queue(self, query: str) -> dict:
        """Add a track to the user's Spotify playback queue."""
        found = await self.find(query, "track")
        if found["kind"] != "track":
            raise SpotifyError("Spotify can only queue individual tracks (not albums/playlists).")
        params = {"uri": found["uri"]}
        resp = await self._api("POST", "/me/player/queue", params=params)
        device_name = None
        if resp.status_code == 404:
            device = await self._pick_device()
            device_name = device["name"]
            resp = await self._api("POST", "/me/player/queue",
                                   params={**params, "device_id": device["id"]})
        if resp.status_code not in (200, 202, 204):
            raise SpotifyError(f"Spotify couldn't queue that track: {_error_text(resp)}")
        where = f" on {device_name}" if device_name else ""
        return {"uri": found["uri"], "queued": found["name"],
                "summary": f"Added {found['name']} to your Spotify queue{where}."}

    async def get_queue(self, query: str | None = None, skip_if_playing: bool = False) -> dict:
        """Inspect the user's current Spotify playback queue (and optionally skip a track)."""
        resp = await self._api("GET", "/me/player/queue")
        if resp.status_code != 200:
            raise SpotifyError(f"Couldn't read Spotify queue: {_error_text(resp)}")
        data = resp.json() or {}
        cur = data.get("currently_playing")
        raw_q = [i for i in (data.get("queue") or []) if isinstance(i, dict)]

        def _fmt_track(item: dict | None) -> str:
            if not isinstance(item, dict):
                return ""
            name = item.get("name") or ""
            by = ", ".join(a["name"] for a in item.get("artists") or [] if a.get("name"))
            return f"{name} by {by}" if by else name

        def _track_obj(item: dict | None) -> dict | None:
            if not isinstance(item, dict) or not item.get("name"):
                return None
            by = ", ".join(a["name"] for a in item.get("artists") or [] if a.get("name"))
            return {"name": item["name"], "artists": by, "uri": item.get("uri") or "",
                    "label": _fmt_track(item)}

        cur_obj = _track_obj(cur)
        q_objs = [t for t in (_track_obj(i) for i in raw_q[:20]) if t]
        cur_name = cur_obj["label"] if cur_obj else ""
        q_names = [t["label"] for t in q_objs]
        if query:
            needle = query.strip().lower()
            if cur_name and needle in cur_name.lower():
                if skip_if_playing:
                    s_resp = await self._api("POST", "/me/player/next")
                    if s_resp.status_code in (200, 202, 204):
                        return {"skipped": cur_name, "currently_playing": cur_name,
                                "summary": f"Skipped '{cur_name}' on Spotify."}
                return {"currently_playing": cur_name, "position": 0,
                        "summary": f"'{cur_name}' is currently playing on Spotify."}
            for idx, name in enumerate(q_names, start=1):
                if needle in name.lower():
                    return {
                        "currently_playing": cur_name, "found": name, "position": idx,
                        "summary": (f"'{name}' is #{idx} up next in your Spotify queue. "
                                    "Spotify's API doesn't allow deleting upcoming queue items, "
                                    "so remove it in the Spotify app or skip it when it plays."),
                    }
            return {"currently_playing": cur_name, "queue": q_names[:10],
                    "summary": f"I didn't find '{query}' in your current Spotify queue."}
        lines = []
        if cur_name:
            lines.append(f"Now playing: {cur_name}")
        if q_names:
            lines.append("Up next:\n" + "\n".join(f"{i + 1}. {n}"
                                                  for i, n in enumerate(q_names[:10])))
        else:
            lines.append("Your Spotify queue is empty.")
        return {"currently_playing": cur_name, "current": cur_obj,
                "queue": q_names[:10], "items": q_objs[:15],
                "summary": "\n".join(lines)}

    async def _pick_device(self) -> dict:
        resp = await self._api("GET", "/me/player/devices")
        devices = (resp.json().get("devices") or []) if resp.status_code == 200 else []
        if not devices:
            raise SpotifyError("Spotify isn't open on any device. Open Spotify on the laptop "
                               "(open_app 'spotify'), wait a few seconds, then try again.")
        devices.sort(key=lambda d: (not d.get("is_active"), d.get("type") != "Computer"))
        return devices[0]


def _error_text(resp: httpx.Response) -> str:
    try:
        data = resp.json()
    except ValueError:
        return f"HTTP {resp.status_code}"
    err = data.get("error")
    if isinstance(err, dict):
        if err.get("reason") == "PREMIUM_REQUIRED":
            return "this needs Spotify Premium"
        return err.get("message") or f"HTTP {resp.status_code}"
    return data.get("error_description") or str(err or f"HTTP {resp.status_code}")

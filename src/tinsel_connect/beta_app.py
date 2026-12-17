"""Phase 1 Beta: single-process desktop launcher (Hub + Agent + Relay + Tray / Menu Bar).

Designed for friends to double-click one app (``TinselConnectBeta.exe`` on Windows or
``TinselConnectBeta.app`` / ``.dmg`` on macOS) with zero Python, Tailscale, or terminal setup:
1. Starts the local Hub (127.0.0.1:8765) and auto-pairs the local Agent.
2. Connects outbound to the Cloudflare Workers Relay (if ``--relay`` or
   ``TINSEL_RELAY_URL`` is configured).
3. Opens ``http://127.0.0.1:8765/beta/pair`` showing a scannable QR code for the phone.
4. Sits quietly in the Windows System Tray or macOS Menu Bar (NSStatusBar, no Dock icon).
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import platform
import plistlib
import shutil
import socket
import subprocess
import sys
import threading
import time
import webbrowser
from pathlib import Path

import uvicorn

from .agent.client import AgentClient
from .agent.config import load_agent_config
from .hub.api import Hub, create_app
from .hub.config import load_config
from .hub.relay_client import RelayClient

log = logging.getLogger("tinsel.beta")

RUN_REG_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_REG_NAME = "TinselConnect"
MAC_LAUNCH_AGENT_LABEL = "com.tinselconnect.app"


def _mac_launch_agent_path() -> Path:
    return Path.home() / "Library" / "LaunchAgents" / f"{MAC_LAUNCH_AGENT_LABEL}.plist"


def _pick_free_port(preferred: int) -> int:
    """Return preferred port if nothing is listening on 127.0.0.1, else pick next free port."""
    for candidate in (preferred, *range(preferred + 1, preferred + 20), 0):
        if candidate > 0:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
                probe.settimeout(0.15)
                if probe.connect_ex(("127.0.0.1", candidate)) == 0:
                    continue  # Something is already listening here!
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            if os.name == "nt" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                s.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            try:
                s.bind(("127.0.0.1", candidate))
                return s.getsockname()[1]
            except OSError:
                continue
    return preferred


def _auto_pair_local_agent(hub: Hub) -> str:
    """Ensure the local computer has a valid agent token without manual pairing."""
    token = hub.db.get_setting("_beta_local_agent_token")
    if token and hub.auth.verify(token, "agent"):
        return token
    code = hub.auth.create_pairing_code("agent", socket.gethostname(), actor="beta")
    redeemed = hub.auth.redeem(code, f"{sys.platform}")
    hub.db.set_setting("_beta_local_agent_token", redeemed["token"])
    return redeemed["token"]


def install_ollama_background() -> str:
    """Install Ollama (winget on Windows, Homebrew/download on macOS) and pull a local model."""
    def _worker() -> None:
        ollama = _find_ollama_binary()
        if not ollama:
            if sys.platform == "darwin":
                brew = shutil.which("brew") or (
                    "/opt/homebrew/bin/brew" if os.path.exists("/opt/homebrew/bin/brew") else None
                )
                if brew:
                    log.info("Installing Ollama via Homebrew...")
                    subprocess.run([brew, "install", "--cask", "ollama"], check=False)
                    ollama = _find_ollama_binary()
                else:
                    log.info("Opening Ollama macOS download page...")
                    webbrowser.open("https://ollama.com/download/mac")
                    return
            elif os.name == "nt":
                winget = shutil.which("winget") or shutil.which("winget.exe")
                if not winget:
                    log.warning("winget not found; cannot auto-install Ollama.")
                    return
                log.info("Installing Ollama via winget...")
                subprocess.run(
                    [winget, "install", "--id", "Ollama.Ollama", "--exact",
                     "--accept-source-agreements", "--accept-package-agreements",
                     "--disable-interactivity"],
                    check=False, creationflags=0x08000000,
                )
                ollama = _find_ollama_binary()
        if not ollama:
            log.warning("Ollama binary not found after install.")
            return
        is_apple_silicon = sys.platform == "darwin" and platform.machine() == "arm64"
        has_gpu = is_apple_silicon or (shutil.which("nvidia-smi") is not None)
        model = "gemma4:e4b" if has_gpu else "llama3.2:3b"
        log.info("Pulling local AI model %s (GPU/AppleSilicon=%s)...", model, has_gpu)
        subprocess.run(
            [ollama, "pull", model],
            check=False, creationflags=0x08000000 if os.name == "nt" else 0,
        )
        log.info("Local AI model %s is ready.", model)

    threading.Thread(target=_worker, daemon=True).start()
    return "Installing Ollama and downloading a local AI model in the background..."


def _find_ollama_binary() -> str | None:
    found = shutil.which("ollama") or shutil.which("ollama.exe")
    if found:
        return found
    if sys.platform == "darwin":
        for cand in (
            "/opt/homebrew/bin/ollama",
            "/usr/local/bin/ollama",
            "/Applications/Ollama.app/Contents/Resources/ollama",
        ):
            if os.path.exists(cand):
                return cand
    elif os.name == "nt":
        local = os.environ.get("LOCALAPPDATA", "")
        cand = os.path.join(local, "Programs", "Ollama", "ollama.exe")
        if os.path.exists(cand):
            return cand
    return None


def is_autostart_enabled() -> bool:
    if sys.platform == "darwin":
        return _mac_launch_agent_path().is_file()
    if os.name == "nt":
        try:
            import winreg

            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_REG_KEY) as k:
                winreg.QueryValueEx(k, RUN_REG_NAME)
                return True
        except OSError:
            return False
    return False


def toggle_autostart() -> bool:
    """Toggle start-at-login (LaunchAgent plist on macOS, HKCU Run key on Windows)."""
    if sys.platform == "darwin":
        plist_path = _mac_launch_agent_path()
        if plist_path.is_file():
            plist_path.unlink(missing_ok=True)
            return False
        plist_path.parent.mkdir(parents=True, exist_ok=True)
        prog_args = (
            [sys.executable, "--no-browser"]
            if getattr(sys, "frozen", False)
            else [sys.executable, "-m", "tinsel_connect.beta_app", "--no-browser"]
        )
        payload = {
            "Label": MAC_LAUNCH_AGENT_LABEL,
            "ProgramArguments": prog_args,
            "RunAtLoad": True,
            "KeepAlive": False,
        }
        plist_path.write_bytes(plistlib.dumps(payload))
        return True

    if os.name == "nt":
        import winreg

        if is_autostart_enabled():
            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER, RUN_REG_KEY, 0, winreg.KEY_SET_VALUE
            ) as k:
                winreg.DeleteValue(k, RUN_REG_NAME)
            return False
        cmd = (
            f'"{sys.executable}"' if getattr(sys, "frozen", False)
            else f'"{sys.executable}" -m tinsel_connect.beta_app --no-browser'
        )
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, RUN_REG_KEY) as k:
            winreg.SetValueEx(k, RUN_REG_NAME, 0, winreg.REG_SZ, cmd)
        return True

    return False


def _build_tray_icon():
    """Create a crisp monochrome icon (template-friendly transparent glyph on macOS)."""
    from PIL import Image, ImageDraw

    if sys.platform == "darwin":
        # 44x44 (@2x Retina) transparent monochrome glyph for macOS Menu Bar
        img = Image.new("RGBA", (44, 44), (0, 0, 0, 0))
        draw = ImageDraw.Draw(img)
        draw.rounded_rectangle([4, 4, 40, 40], radius=9, outline=(255, 255, 255, 255), width=3)
        draw.rounded_rectangle([12, 13, 32, 18], radius=2, fill=(255, 255, 255, 255))
        draw.rounded_rectangle([19, 17, 25, 32], radius=2, fill=(255, 255, 255, 255))
        return img

    img = Image.new("RGB", (64, 64), "#09090b")
    draw = ImageDraw.Draw(img)
    draw.rounded_rectangle([8, 8, 56, 56], radius=12, fill="#fafafa")
    draw.rectangle([20, 20, 44, 27], fill="#09090b")
    draw.rectangle([28, 27, 36, 46], fill="#09090b")
    return img


def _create_tray(port: int, on_quit):
    try:
        import pystray
    except ImportError:
        log.info("pystray not installed; running without tray / menu bar icon.")
        return None

    autostart_label = "Start at Login" if sys.platform == "darwin" else "Start with Windows"
    menu = pystray.Menu(
        pystray.MenuItem("Pair Phone (QR Code)",
                         lambda: webbrowser.open(f"http://127.0.0.1:{port}/beta/pair")),
        pystray.MenuItem("Open Web App",
                         lambda: webbrowser.open(f"http://127.0.0.1:{port}/beta/")),
        pystray.MenuItem(autostart_label,
                         lambda: toggle_autostart(),
                         checked=lambda _: is_autostart_enabled()),
        pystray.MenuItem("Install Local AI (Ollama)",
                         lambda: install_ollama_background()),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Quit Tinsel Connect", lambda icon, _: (icon.stop(), on_quit())),
    )
    return pystray.Icon("TinselConnect", _build_tray_icon(), "Tinsel Connect", menu)


def main(argv: list[str] | None = None) -> None:
    # PyInstaller --windowed apps launched from Explorer/Finder have sys.stdout/stderr = None,
    # which crashes uvicorn's DefaultFormatter (sys.stdout.isatty()).
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")  # noqa: SIM115
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")  # noqa: SIM115

    parser = argparse.ArgumentParser(description="Tinsel Connect desktop app")
    parser.add_argument("--relay", default=os.environ.get("TINSEL_RELAY_URL", ""),
                        help="Cloudflare Relay URL, e.g. https://tinsel-connect-relay.workers.dev")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--no-browser", action="store_true",
                        help="Don't open the QR pairing page automatically on startup")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        import certifi

        os.environ.setdefault("SSL_CERT_FILE", certifi.where())
        os.environ.setdefault("REQUESTS_CA_BUNDLE", certifi.where())
    except Exception as exc:  # noqa: BLE001
        log.debug("certifi not available: %s", exc)
    cfg = load_config()
    cfg.port = _pick_free_port(args.port)
    if cfg.port != args.port:
        log.info("Port %d is already in use; using port %d instead.", args.port, cfg.port)
    hub = Hub(cfg)
    app = create_app(cfg, hub=hub)
    agent_token = _auto_pair_local_agent(hub)

    relay: RelayClient | None = None
    if args.relay:
        relay = RelayClient(args.relay, app, hub)
        app.state.relay_client = relay
        app.state.relay_public_url = relay.public_url
        log.info("Relay room URL: %s", relay.public_url)

    agent_cfg = load_agent_config()
    agent_cfg.hub_url = f"http://127.0.0.1:{cfg.port}"
    agent = AgentClient(agent_cfg, agent_token)

    server = uvicorn.Server(
        uvicorn.Config(
            app, host="127.0.0.1", port=cfg.port, log_level="warning", log_config=None,
        )
    )

    async def runner() -> None:
        tasks = [
            asyncio.create_task(server.serve()),
            asyncio.create_task(_delayed_agent(agent)),
        ]
        if relay is not None:
            tasks.append(asyncio.create_task(relay.run_forever()))
        if not args.no_browser:
            threading.Thread(
                target=lambda: (time.sleep(1.5),
                                webbrowser.open(f"http://127.0.0.1:{cfg.port}/beta/pair")),
                daemon=True,
            ).start()
        await asyncio.gather(*tasks, return_exceptions=True)

    tray = _create_tray(cfg.port, on_quit=lambda: _shutdown(server, agent, relay))

    if tray is not None and sys.platform == "darwin":
        # macOS AppKit / NSStatusBar MUST run on the main thread!
        bg = threading.Thread(target=lambda: asyncio.run(runner()), daemon=True)
        bg.start()
        try:
            tray.run()
        except KeyboardInterrupt:
            _shutdown(server, agent, relay)
        return

    if tray is not None:
        threading.Thread(target=tray.run, daemon=True).start()
    try:
        asyncio.run(runner())
    except KeyboardInterrupt:
        _shutdown(server, agent, relay)


async def _delayed_agent(agent: AgentClient) -> None:
    await asyncio.sleep(1.0)
    await agent.run_forever()


def _shutdown(server: uvicorn.Server, agent: AgentClient, relay: RelayClient | None) -> None:
    agent.stop()
    if relay:
        relay.stop()
    server.should_exit = True


if __name__ == "__main__":
    main()

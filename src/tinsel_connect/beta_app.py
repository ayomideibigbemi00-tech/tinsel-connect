"""Phase 1 Beta: single-process desktop launcher (Hub + Agent + Relay + System Tray).

Designed for friends to double-click one executable (``TinselConnectBeta.exe``) with
zero Python, Tailscale, or terminal setup:
1. Starts the local Hub (127.0.0.1:8765) and auto-pairs the local Windows Agent.
2. Connects outbound to the Cloudflare Workers Relay (if ``--relay`` or
   ``TINSEL_RELAY_URL`` is configured).
3. Opens ``http://127.0.0.1:8765/beta/pair`` showing a scannable QR code for the phone.
4. Sits quietly in the Windows System Tray with menu items to pair, open UI, or quit.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
import webbrowser

import uvicorn

from .agent.client import AgentClient
from .agent.config import load_agent_config
from .hub.api import Hub, create_app
from .hub.config import load_config
from .hub.relay_client import RelayClient

log = logging.getLogger("tinsel.beta")


def _auto_pair_local_agent(hub: Hub) -> str:
    """Ensure the local computer has a valid agent token without manual pairing."""
    token = hub.db.get_setting("_beta_local_agent_token")
    if token and hub.auth.verify(token, "agent"):
        return token
    code = hub.auth.create_pairing_code("agent", socket.gethostname(), actor="beta")
    redeemed = hub.auth.redeem(code, f"{os.name}")
    hub.db.set_setting("_beta_local_agent_token", redeemed["token"])
    return redeemed["token"]


def install_ollama_background() -> str:
    """Install Ollama via winget (if missing) and pull a right-sized local model."""
    def _worker() -> None:
        ollama = shutil.which("ollama") or shutil.which("ollama.exe")
        if not ollama:
            winget = shutil.which("winget") or shutil.which("winget.exe")
            if not winget:
                log.warning("winget not found; cannot auto-install Ollama.")
                return
            log.info("Installing Ollama via winget...")
            subprocess.run(
                [winget, "install", "--id", "Ollama.Ollama", "--exact",
                 "--accept-source-agreements", "--accept-package-agreements",
                 "--disable-interactivity"],
                check=False, creationflags=0x08000000 if os.name == "nt" else 0,
            )
            local = os.environ.get("LOCALAPPDATA", "")
            cand = os.path.join(local, "Programs", "Ollama", "ollama.exe")
            ollama = shutil.which("ollama") or (cand if os.path.exists(cand) else None)
        if not ollama:
            log.warning("Ollama binary not found after install.")
            return
        has_gpu = shutil.which("nvidia-smi") is not None
        model = "gemma4:e4b" if has_gpu else "llama3.2:3b"
        log.info("Pulling local AI model %s (GPU=%s)...", model, has_gpu)
        subprocess.run(
            [ollama, "pull", model],
            check=False, creationflags=0x08000000 if os.name == "nt" else 0,
        )
        log.info("Local AI model %s is ready.", model)

    threading.Thread(target=_worker, daemon=True).start()
    return "Installing Ollama and downloading a local AI model in the background..."


RUN_REG_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_REG_NAME = "TinselConnectBeta"


def is_autostart_enabled() -> bool:
    if os.name != "nt":
        return False
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_REG_KEY) as k:
            winreg.QueryValueEx(k, RUN_REG_NAME)
            return True
    except OSError:
        return False


def toggle_autostart() -> bool:
    """Toggle 'Start with Windows' in HKCU Run registry key."""
    if os.name != "nt":
        return False
    import winreg

    if is_autostart_enabled():
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_REG_KEY, 0, winreg.KEY_SET_VALUE) as k:
            winreg.DeleteValue(k, RUN_REG_NAME)
        return False
    cmd = (f'"{sys.executable}"' if getattr(sys, "frozen", False)
           else f'"{sys.executable}" -m tinsel_connect.beta_app --no-browser')
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, RUN_REG_KEY) as k:
        winreg.SetValueEx(k, RUN_REG_NAME, 0, winreg.REG_SZ, cmd)
    return True


def _start_tray(port: int, on_quit) -> None:
    try:
        import pystray
        from PIL import Image, ImageDraw
    except ImportError:
        log.info("pystray not installed; running without system tray icon.")
        return

    img = Image.new("RGB", (64, 64), "#09090b")
    draw = ImageDraw.Draw(img)
    draw.rounded_rectangle([8, 8, 56, 56], radius=12, fill="#fafafa")
    draw.rectangle([20, 20, 44, 27], fill="#09090b")
    draw.rectangle([28, 27, 36, 46], fill="#09090b")

    menu = pystray.Menu(
        pystray.MenuItem("Pair Phone (QR Code)",
                         lambda: webbrowser.open(f"http://127.0.0.1:{port}/beta/pair")),
        pystray.MenuItem("Open Web App",
                         lambda: webbrowser.open(f"http://127.0.0.1:{port}/beta/")),
        pystray.MenuItem("Start with Windows",
                         lambda: toggle_autostart(),
                         checked=lambda _: is_autostart_enabled()),
        pystray.MenuItem("Install Local AI (Ollama)",
                         lambda: install_ollama_background()),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Quit Tinsel Connect", lambda icon, _: (icon.stop(), on_quit())),
    )
    tray = pystray.Icon("TinselConnect", img, "Tinsel Connect", menu)
    threading.Thread(target=tray.run, daemon=True).start()


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Tinsel Connect Phase 1 Beta desktop app")
    parser.add_argument("--relay", default=os.environ.get("TINSEL_RELAY_URL", ""),
                        help="Cloudflare Relay URL, e.g. https://tinsel-connect-relay.workers.dev")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--no-browser", action="store_true",
                        help="Don't open the QR pairing page automatically on startup")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    cfg = load_config()
    cfg.port = args.port
    hub = Hub(cfg)
    app = create_app(cfg, hub=hub)
    agent_token = _auto_pair_local_agent(hub)

    relay: RelayClient | None = None
    if args.relay:
        relay = RelayClient(args.relay, app, hub)
        app.state.relay_public_url = relay.public_url
        log.info("Relay room URL: %s", relay.public_url)

    agent_cfg = load_agent_config()
    agent_cfg.hub_url = f"http://127.0.0.1:{cfg.port}"
    agent = AgentClient(agent_cfg, agent_token)

    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=cfg.port, log_level="warning")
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
        _start_tray(cfg.port, on_quit=lambda: _shutdown(server, agent, relay))
        await asyncio.gather(*tasks, return_exceptions=True)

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

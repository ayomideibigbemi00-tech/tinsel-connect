"""Agent configuration: what this computer allows the assistant to touch.

Stored as ``agent-config.json`` in the agent's data folder and meant to be edited by
you. The assistant can only use the folders, apps, projects and commands listed here.
"""

from __future__ import annotations

import json
import os
import platform
import socket
from dataclasses import asdict, dataclass, field
from pathlib import Path


def default_data_dir() -> Path:
    env = os.environ.get("TINSEL_AGENT_DIR")
    if env:
        return Path(env)
    if os.name == "nt" and os.environ.get("LOCALAPPDATA"):
        return Path(os.environ["LOCALAPPDATA"]) / "TinselConnect" / "agent"
    return Path.home() / ".tinsel-connect" / "agent"


def _home() -> Path:
    return Path(os.environ.get("USERPROFILE") or Path.home())


def default_roots() -> dict[str, str]:
    home = _home()
    docs = home / "Documents"
    roots = {
        "Downloads": home / "Downloads",
        "Documents": docs,
        "Desktop": home / "Desktop",
        "Pictures": home / "Pictures",
        "Research": docs / "Research",
        "Projects": home / "Projects",
    }
    return {k: str(v) for k, v in roots.items()}


def default_apps() -> dict[str, dict]:
    if os.name == "nt":
        local = os.environ.get("LOCALAPPDATA", "")
        pf = os.environ.get("ProgramFiles", r"C:\Program Files")
        pf86 = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
        return {
            "vscode": {"label": "VS Code", "candidates": [
                rf"{local}\Programs\Microsoft VS Code\Code.exe",
                rf"{pf}\Microsoft VS Code\Code.exe", "code"], "process": "Code.exe"},
            "notepad": {"label": "Notepad", "candidates": ["notepad.exe"],
                        "process": "notepad.exe"},
            "explorer": {"label": "File Explorer", "candidates": ["explorer.exe"]},
            "calculator": {"label": "Calculator", "candidates": ["calc.exe"],
                           "process": "CalculatorApp.exe"},
            "terminal": {"label": "Terminal", "candidates": ["wt.exe", "powershell.exe"],
                         "process": "WindowsTerminal.exe"},
            "edge": {"label": "Microsoft Edge", "candidates": [
                rf"{pf86}\Microsoft\Edge\Application\msedge.exe",
                rf"{pf}\Microsoft\Edge\Application\msedge.exe"], "process": "msedge.exe"},
            "chrome": {"label": "Google Chrome", "candidates": [
                rf"{pf}\Google\Chrome\Application\chrome.exe",
                rf"{local}\Google\Chrome\Application\chrome.exe"], "process": "chrome.exe"},
            "browser": {"label": "Default browser", "url": "about:blank"},
        }
    return {
        "vscode": {"label": "VS Code", "candidates": ["code"], "process": "code"},
        "browser": {"label": "Default browser", "url": "about:blank"},
    }


def default_commands() -> dict[str, dict]:
    return {
        "tests": {"label": "Run the test suite", "argv": ["python", "-m", "pytest", "-q"]},
        "lint": {"label": "Run Ruff lint", "argv": ["python", "-m", "ruff", "check", "."]},
        "git-status": {"label": "Show git status", "argv": ["git", "status", "--short",
                                                              "--branch"]},
        "git-log": {"label": "Show recent commits", "argv": ["git", "log", "--oneline", "-15"]},
    }


@dataclass
class AgentConfig:
    data_dir: Path = field(default_factory=default_data_dir)
    hub_url: str = "http://127.0.0.1:8765"
    device_name: str = field(default_factory=lambda: socket.gethostname())
    roots: dict[str, str] = field(default_factory=default_roots)
    projects: dict[str, str] = field(default_factory=dict)
    apps: dict[str, dict] = field(default_factory=default_apps)
    commands: dict[str, dict] = field(default_factory=default_commands)
    # Folders searched (two levels deep) for git projects by "discover-projects".
    project_search_dirs: list[str] = field(default_factory=lambda: [
        str(_home()), str(_home() / "Projects"), str(_home() / "Documents"),
        str(_home() / "Desktop"), str(_home() / "source" / "repos"),
        str(_home() / "Documents" / "GitHub")])
    # Files the assistant may never read or send, even inside approved folders.
    deny_patterns: list[str] = field(default_factory=lambda: [
        ".env", ".env.*", "*.pem", "*.key", "*.pfx", "*.p12", "id_rsa*", "id_ed25519*",
        "*.kdbx", "*.ovpn", "credentials*", ".git-credentials", ".netrc", "*.sqlite-wal"])
    max_read_bytes: int = 5_000_000
    max_send_bytes: int = 25_000_000
    screenshot_max_width: int = 1920

    @property
    def path(self) -> Path:
        return self.data_dir / "agent-config.json"

    @property
    def trash_dir(self) -> Path:
        return self.data_dir / "trash"

    @property
    def undo_dir(self) -> Path:
        return self.data_dir / "undo"

    def save(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        data = asdict(self)
        data.pop("data_dir")
        self.path.write_text(json.dumps(data, indent=2), encoding="utf-8")

    def ws_url(self) -> str:
        url = self.hub_url.rstrip("/")
        if url.startswith("https://"):
            return "wss://" + url[len("https://"):] + "/ws/agent"
        if url.startswith("http://"):
            return "ws://" + url[len("http://"):] + "/ws/agent"
        return url

    def public_info(self) -> dict:
        return {
            "platform": f"{platform.system()} {platform.release()}",
            "hostname": socket.gethostname(),
            "roots": sorted(self.roots),
            "projects": sorted(self.projects),
            "apps": sorted(self.apps),
            "commands": sorted(self.commands),
        }


def load_agent_config(data_dir: Path | None = None) -> AgentConfig:
    cfg = AgentConfig(data_dir=data_dir) if data_dir else AgentConfig()
    if cfg.path.exists():
        data = json.loads(cfg.path.read_text(encoding="utf-8"))
        for key, value in data.items():
            if hasattr(cfg, key) and key != "data_dir":
                setattr(cfg, key, value)
    return cfg

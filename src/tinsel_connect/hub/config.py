"""Hub configuration.

Values come from defaults, then an optional JSON file (``hub-config.json`` in the
data directory), then ``TINSEL_*`` environment variables. Nothing secret lives here:
device tokens are stored hashed in the database.
"""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path


def default_data_dir() -> Path:
    env = os.environ.get("TINSEL_DATA_DIR")
    if env:
        return Path(env)
    if os.name == "nt" and os.environ.get("LOCALAPPDATA"):
        return Path(os.environ["LOCALAPPDATA"]) / "TinselConnect"
    return Path.home() / ".tinsel-connect"


@dataclass
class HubConfig:
    data_dir: Path = field(default_factory=default_data_dir)
    # Bind to loopback only. Remote devices reach the hub through Tailscale Serve
    # (HTTPS inside your tailnet), never through an open port.
    host: str = "127.0.0.1"
    port: int = 8765
    assistant_name: str = "Lumen"
    product_name: str = "Tinsel Connect"
    # Model provider: "ollama" (local), or "rules" (no model; built-in command parser).
    model_provider: str = "ollama"
    ollama_url: str = "http://127.0.0.1:11434"
    ollama_model: str = "gemma4:e4b"
    ollama_num_ctx: int = 8192
    # Ollama unloads the model after this idle time, so it uses no RAM/VRAM when idle.
    ollama_keep_alive: str = "30m"
    model_timeout_s: float = 180.0
    max_tool_steps: int = 8
    default_task_timeout_s: float = 120.0
    # How long a task waits for an offline device before failing honestly.
    offline_queue_s: float = 300.0
    pairing_code_ttl_s: int = 600
    # Web scraping limits.
    web_timeout_s: float = 15.0
    web_max_bytes: int = 2_000_000
    web_max_chars: int = 12_000
    # Voice (speech-to-text) with faster-whisper, if installed.
    whisper_model: str = "base.en"
    # "cpu" by default: base.en is fast enough on the CPU for short commands, and GPU use
    # needs NVIDIA cuBLAS/cuDNN DLLs that pip does not install (and the GPU holds the LLM).
    whisper_device: str = "cpu"
    max_upload_bytes: int = 25_000_000

    @property
    def db_path(self) -> Path:
        return self.data_dir / "hub.db"

    @property
    def files_dir(self) -> Path:
        return self.data_dir / "files"

    def ensure_dirs(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.files_dir.mkdir(parents=True, exist_ok=True)

    def public_dict(self) -> dict:
        data = asdict(self)
        data["data_dir"] = str(self.data_dir)
        return data


def load_config(data_dir: Path | None = None) -> HubConfig:
    cfg = HubConfig(data_dir=data_dir) if data_dir else HubConfig()
    path = cfg.data_dir / "hub-config.json"
    overrides: dict = {}
    if path.exists():
        overrides.update(json.loads(path.read_text(encoding="utf-8")))
    for f in fields(HubConfig):
        env = os.environ.get(f"TINSEL_{f.name.upper()}")
        if env is not None:
            overrides[f.name] = env
    for f in fields(HubConfig):
        if f.name in overrides and f.name != "data_dir":
            current = getattr(cfg, f.name)
            value = overrides[f.name]
            if isinstance(current, bool):
                value = str(value).lower() in {"1", "true", "yes"}
            elif isinstance(current, int):
                value = int(value)
            elif isinstance(current, float):
                value = float(value)
            setattr(cfg, f.name, value)
    return cfg

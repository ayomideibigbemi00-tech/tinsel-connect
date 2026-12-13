"""Command line for the agent.

  tinsel-agent pair --code ABCD-EFGH [--hub http://127.0.0.1:8765] [--name ETA-01]
  tinsel-agent run
  tinsel-agent discover-projects
  tinsel-agent add-project NAME PATH
  tinsel-agent show-config
"""

from __future__ import annotations

import argparse
import asyncio
import json
import platform
import signal
from pathlib import Path

import httpx

from ..common.logs import setup_logging
from .actions import discover_projects
from .client import AgentClient
from .config import load_agent_config
from .secrets_store import load_token, save_token


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="tinsel-agent", description="Tinsel Connect agent")
    parser.add_argument("--data-dir", type=Path)
    sub = parser.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("pair", help="Pair this computer with the hub")
    p.add_argument("--code", required=True)
    p.add_argument("--hub")
    p.add_argument("--name")
    sub.add_parser("run", help="Connect to the hub and wait for tasks")
    sub.add_parser("discover-projects", help="Find git projects and register them")
    ap = sub.add_parser("add-project", help="Register a project folder")
    ap.add_argument("name")
    ap.add_argument("path", type=Path)
    sub.add_parser("show-config", help="Print the config file path and contents")
    args = parser.parse_args(argv)

    cfg = load_agent_config(args.data_dir)
    token_path = cfg.data_dir / "token.bin"

    if args.cmd == "pair":
        if args.hub:
            cfg.hub_url = args.hub.rstrip("/")
        if args.name:
            cfg.device_name = args.name
        resp = httpx.post(f"{cfg.hub_url}/api/pair",
                          json={"code": args.code, "platform": platform.system()}, timeout=15)
        if resp.status_code != 200:
            print(f"Pairing failed: {resp.json().get('detail', resp.text)}")
            return 1
        data = resp.json()
        if data["kind"] != "agent":
            print("That code was for a phone/browser, not an agent. Create one with "
                  "'tinsel-hub pair --kind agent'.")
            return 1
        save_token(token_path, data["token"])
        if not cfg.projects:
            cfg.projects = discover_projects(cfg.project_search_dirs)
        cfg.save()
        print(f"Paired as '{data['name']}'. Config: {cfg.path}")
        print(f"Projects found: {', '.join(sorted(cfg.projects)) or 'none'}")
        return 0

    if args.cmd == "discover-projects":
        found = discover_projects(cfg.project_search_dirs)
        cfg.projects.update({k: v for k, v in found.items() if k not in cfg.projects})
        cfg.save()
        for name, path in sorted(cfg.projects.items()):
            print(f"{name:30} {path}")
        return 0

    if args.cmd == "add-project":
        path = args.path.expanduser().resolve()
        if not path.is_dir():
            print(f"Not a folder: {path}")
            return 1
        cfg.projects[args.name.lower()] = str(path)
        cfg.save()
        print(f"Added project {args.name.lower()} -> {path}")
        return 0

    if args.cmd == "show-config":
        if not cfg.path.exists():
            cfg.save()
        print(cfg.path)
        print(json.dumps(json.loads(cfg.path.read_text(encoding="utf-8")), indent=2))
        return 0

    if args.cmd == "run":
        setup_logging(cfg.data_dir / "agent.log")
        token = load_token(token_path)
        if not token:
            print("Not paired yet. Run: tinsel-agent pair --code XXXX-XXXX")
            return 1
        if not cfg.path.exists():
            cfg.save()
        research = cfg.roots.get("Research")
        if research:
            Path(research).mkdir(parents=True, exist_ok=True)
        client = AgentClient(cfg, token)

        async def runner():
            loop = asyncio.get_running_loop()
            for sig in (signal.SIGINT, signal.SIGTERM):
                try:
                    loop.add_signal_handler(sig, client.stop)
                except (NotImplementedError, RuntimeError):
                    pass  # Windows: Ctrl+C raises KeyboardInterrupt instead
            await client.run_forever()

        try:
            asyncio.run(runner())
        except KeyboardInterrupt:
            pass
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())

"""Command line for the hub: ``tinsel-hub serve | pair | devices | revoke``."""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

from ..common.logs import setup_logging
from .auth import AuthService
from .config import load_config
from .db import Database


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="tinsel-hub", description="Tinsel Connect hub")
    parser.add_argument("--data-dir", type=Path, help="Where the database and files live")
    sub = parser.add_subparsers(dest="cmd", required=True)
    serve = sub.add_parser("serve", help="Run the hub")
    serve.add_argument("--host")
    serve.add_argument("--port", type=int)
    pair = sub.add_parser("pair", help="Create a one-time pairing code")
    pair.add_argument("--kind", choices=["client", "agent"], default="client")
    pair.add_argument("--name", default="")
    sub.add_parser("devices", help="List paired devices")
    revoke = sub.add_parser("revoke", help="Revoke a device's access")
    revoke.add_argument("device_id")
    args = parser.parse_args(argv)

    cfg = load_config(args.data_dir)
    cfg.ensure_dirs()

    if args.cmd == "serve":
        import uvicorn

        from .api import create_app

        has_console = setup_logging(cfg.data_dir / "hub.log")
        host = args.host or cfg.host
        if host not in {"127.0.0.1", "localhost", "::1"}:
            print(f"WARNING: binding to {host} exposes the hub beyond this computer. "
                  "Prefer 127.0.0.1 with Tailscale Serve.", file=sys.stderr)
        db = Database(cfg.db_path)
        if not db.one("SELECT 1 FROM devices WHERE kind = 'client' AND revoked = 0"):
            code = AuthService(db, cfg.pairing_code_ttl_s).create_pairing_code("client", "Phone")
            msg = (f"No phone or browser is paired yet. Pairing code: {code} "
                   f"(valid {cfg.pairing_code_ttl_s // 60} minutes)")
            logging.getLogger("tinsel.hub").warning(msg)
        db.close()
        uvicorn.run(create_app(cfg), host=host, port=args.port or cfg.port,
                    ws_max_size=40 * 1024 * 1024, proxy_headers=False, log_level="info",
                    log_config=None if not has_console else uvicorn.config.LOGGING_CONFIG)
        return 0

    db = Database(cfg.db_path)
    auth = AuthService(db, cfg.pairing_code_ttl_s)
    if args.cmd == "pair":
        code = auth.create_pairing_code(args.kind, args.name)
        print(f"Pairing code for a new {args.kind}: {code} "
              f"(valid {cfg.pairing_code_ttl_s // 60} minutes)")
    elif args.cmd == "devices":
        for d in auth.list_devices():
            state = "revoked" if d["revoked"] else "active"
            print(f"{d['id']}  {d['kind']:6}  {state:7}  {d['name']}")
    elif args.cmd == "revoke":
        print("Revoked." if auth.revoke(args.device_id, "cli") else "No such device.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

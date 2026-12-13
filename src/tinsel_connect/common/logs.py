"""Logging to a rotating file in the data folder, plus the console when there is one
(``pythonw.exe`` at logon has no console, so writing to it would crash)."""

from __future__ import annotations

import logging
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path


def setup_logging(log_path: Path) -> bool:
    """Configure logging. Returns True if a console is available."""
    log_path.parent.mkdir(parents=True, exist_ok=True)
    handlers: list[logging.Handler] = [
        RotatingFileHandler(log_path, maxBytes=2_000_000, backupCount=3, encoding="utf-8")]
    has_console = sys.stderr is not None
    if has_console:
        handlers.append(logging.StreamHandler())
    logging.basicConfig(level=logging.INFO, handlers=handlers, force=True,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    return has_console

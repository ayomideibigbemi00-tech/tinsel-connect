"""Folder boundaries: every path the assistant names must resolve inside an approved
folder, after following symlinks and junctions, and must not match the deny list."""

from __future__ import annotations

import fnmatch
import os
from pathlib import Path


class PathDenied(Exception):
    pass


class Sandbox:
    def __init__(self, roots: dict[str, str], deny_patterns: list[str]):
        self.roots = {name: Path(p).expanduser() for name, p in roots.items()}
        self.deny = [p.lower() for p in deny_patterns]

    def root_names(self) -> list[str]:
        return sorted(self.roots)

    def _match_root(self, first: str) -> Path | None:
        for name, root in self.roots.items():
            if name.lower() == first.lower():
                return root
        return None

    def resolve(self, path: str, must_exist: bool = False) -> Path:
        if not path or not path.strip():
            raise PathDenied("No path given.")
        raw = path.strip().strip('"').replace("\\", "/")
        if "\x00" in raw:
            raise PathDenied("Invalid path.")
        candidate = Path(raw).expanduser()
        if not candidate.is_absolute():
            first, _, rest = raw.partition("/")
            root = self._match_root(first)
            if root is None:
                raise PathDenied(f"'{first}' is not an approved folder. Approved folders: "
                                 f"{', '.join(self.root_names())}.")
            candidate = root / rest if rest else root
        resolved = Path(os.path.realpath(candidate))
        containing = [r for r in (Path(os.path.realpath(r)) for r in self.roots.values())
                      if self._inside(resolved, r)]
        if not containing:
            raise PathDenied("That location is outside the approved folders.")
        # Check the deny list below the root, so a root that itself sits under a denied
        # name (e.g. a folder inside AppData) still works, while Home/AppData does not.
        root = max(containing, key=lambda r: len(r.parts))
        for part in resolved.relative_to(root).parts:
            low = part.lower()
            if any(fnmatch.fnmatch(low, pat) for pat in self.deny):
                raise PathDenied("That file is on the private deny list (keys, passwords, "
                                 "credentials).")
        if must_exist and not resolved.exists():
            raise PathDenied(f"{self.display(resolved)} does not exist.")
        return resolved

    @staticmethod
    def _inside(path: Path, root: Path) -> bool:
        try:
            path.relative_to(root)
            return True
        except ValueError:
            return False

    def display(self, path: Path) -> str:
        """Show paths as 'Downloads/report.pdf' rather than full system paths."""
        real = Path(os.path.realpath(path))
        best = None
        for name, root in self.roots.items():
            r = Path(os.path.realpath(root))
            if self._inside(real, r):
                rel = real.relative_to(r)
                if best is None or len(r.parts) > best[0]:
                    best = (len(r.parts), name if str(rel) == "." else f"{name}/{rel.as_posix()}")
        return best[1] if best else str(path)

    def is_denied_name(self, name: str) -> bool:
        low = name.lower()
        return any(fnmatch.fnmatch(low, pat) for pat in self.deny)

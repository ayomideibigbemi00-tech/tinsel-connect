"""The actions this computer can perform. Each one validates its own inputs; the hub's
permission checks are a second, independent layer.

Apps start from argument lists, never through ``cmd /c`` or ``sh -c``. The one action
that takes free-form command text, ``run_shell``, exists only with full access, and the
hub always asks the owner before running it.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import difflib
import io
import json
import os
import platform
import re
import shutil
import signal
import subprocess
import sys
import time
import zipfile
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlparse
from xml.etree import ElementTree

from .config import AgentConfig
from .sandbox import PathDenied, Sandbox


class ActionError(Exception):
    """A user-facing failure: the message is shown as is."""


CATEGORIES = {
    "Documents": {"pdf", "doc", "docx", "odt", "rtf", "txt", "md", "epub", "pages"},
    "Spreadsheets": {"xls", "xlsx", "csv", "ods", "numbers", "tsv"},
    "Presentations": {"ppt", "pptx", "odp", "key"},
    "Images": {"jpg", "jpeg", "png", "gif", "bmp", "svg", "webp", "heic", "tif", "tiff",
               "ico", "raw"},
    "Videos": {"mp4", "mov", "avi", "mkv", "webm", "wmv", "m4v"},
    "Audio": {"mp3", "wav", "m4a", "flac", "aac", "ogg", "wma"},
    "Archives": {"zip", "rar", "7z", "tar", "gz", "bz2", "xz", "tgz"},
    "Installers": {"exe", "msi", "msix", "appx", "dmg", "pkg", "deb", "apk"},
    "Code": {"py", "js", "ts", "tsx", "jsx", "json", "html", "css", "ipynb", "java", "c",
             "cpp", "h", "cs", "go", "rs", "rb", "php", "sh", "ps1", "sql", "yml", "yaml",
             "toml", "xml"},
    "Fonts": {"ttf", "otf", "woff", "woff2"},
}
PARTIAL_DOWNLOADS = {"crdownload", "part", "partial", "download", "tmp"}
TEXT_EXTS = {"txt", "md", "csv", "tsv", "json", "log", "py", "js", "ts", "tsx", "jsx", "html",
             "css", "xml", "yml", "yaml", "toml", "ini", "cfg", "sql", "ps1", "sh", "bat",
             "rst", "tex", "java", "c", "cpp", "h", "cs", "go", "rs", "rb", "php"}
SKIP_DIRS = {".git", "node_modules", ".venv", "venv", "__pycache__", ".cache", ".tox",
             "dist", "build", ".idea", ".vs", "$recycle.bin", "appdata"}


def category_for(name: str) -> str:
    ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    for cat, exts in CATEGORIES.items():
        if ext in exts:
            return cat
    return "Other"


Launcher = Callable[[list[str], str | None], None]


def default_launcher(argv: list[str], cwd: str | None = None) -> None:
    """Start a GUI program detached from the agent, without a shell."""
    kwargs: dict[str, Any] = {"cwd": cwd, "stdin": subprocess.DEVNULL,
                              "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
    if os.name == "nt":
        kwargs["creationflags"] = 0x00000008 | 0x00000200  # DETACHED | NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True
    subprocess.Popen(argv, **kwargs)  # noqa: S603 - allow-listed argv, no shell


def default_open_path(path: str) -> None:
    """Open a file or shortcut the way double-clicking it would."""
    if os.name == "nt":
        os.startfile(path)  # noqa: S606 - a Start Menu shortcut chosen by name
    else:
        subprocess.Popen(["xdg-open", path], stdout=subprocess.DEVNULL,  # noqa: S603,S607
                         stderr=subprocess.DEVNULL, start_new_session=True)


def start_menu_dirs() -> list[Path]:
    dirs = []
    for base in (os.environ.get("ProgramData"), os.environ.get("APPDATA")):
        if base:
            dirs.append(Path(base) / "Microsoft" / "Windows" / "Start Menu" / "Programs")
    return dirs


def default_start_apps() -> list[dict]:
    """Every app in the Start menu, Microsoft Store apps included (they have no .lnk)."""
    if os.name != "nt":
        return []
    exe = shutil.which("powershell.exe") or "powershell.exe"
    try:
        out = subprocess.run(  # noqa: S603 - fixed command, no user input
            [exe, "-NoProfile", "-NonInteractive", "-Command",
             "Get-StartApps | Select-Object Name, AppID | ConvertTo-Json -Compress"],
            capture_output=True, text=True, timeout=20,
            creationflags=0x08000000).stdout  # NO_WINDOW
        data = json.loads(out or "[]")
    except (OSError, subprocess.SubprocessError, ValueError):
        return []
    if isinstance(data, dict):
        data = [data]
    return [{"name": d["Name"], "appid": d["AppID"]} for d in data
            if isinstance(d, dict) and d.get("Name") and d.get("AppID")]


# Windows virtual-key codes for the media keys.
MEDIA_KEYS = {"play_pause": 0xB3, "next": 0xB0, "previous": 0xB1, "stop": 0xB2,
              "volume_up": 0xAF, "volume_down": 0xAE, "mute": 0xAD}


def default_press_key(vk: int) -> None:
    if os.name != "nt":
        raise ActionError("Media keys are only implemented on Windows so far.")
    import ctypes

    user32 = ctypes.windll.user32
    user32.keybd_event(vk, 0, 0x1, 0)  # KEYEVENTF_EXTENDEDKEY, key down
    user32.keybd_event(vk, 0, 0x1 | 0x2, 0)  # key up


def default_list_windows() -> list[tuple[int, int, str]]:
    """Visible top-level windows as (handle, process id, title). Windows only."""
    if os.name != "nt":
        return []
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    found: list[tuple[int, int, str]] = []
    proto = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def visit(hwnd, _):
        if user32.IsWindowVisible(hwnd) and not user32.GetWindow(hwnd, 4):  # GW_OWNER
            length = user32.GetWindowTextLengthW(hwnd)
            if length:
                buf = ctypes.create_unicode_buffer(length + 1)
                user32.GetWindowTextW(hwnd, buf, length + 1)
                pid = wintypes.DWORD()
                user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                found.append((int(hwnd), int(pid.value), buf.value))
        return True

    user32.EnumWindows(proto(visit), 0)
    return found


def default_close_window(hwnd: int) -> None:
    """Ask a window to close, like clicking its X (the app can save or refuse)."""
    import ctypes

    ctypes.windll.user32.PostMessageW(hwnd, 0x0010, 0, 0)  # WM_CLOSE


BROWSERS = {"msedge.exe", "chrome.exe", "firefox.exe", "brave.exe", "opera.exe"}


def default_open_url(url: str) -> None:
    import webbrowser

    webbrowser.open(url)


class Actions:
    def __init__(self, cfg: AgentConfig, launcher: Launcher | None = None,
                 open_url: Callable[[str], None] | None = None,
                 open_path: Callable[[str], None] | None = None,
                 shortcut_dirs: list[Path] | None = None,
                 start_apps: Callable[[], list[dict]] | None = None,
                 press_key: Callable[[int], None] | None = None,
                 list_windows: Callable[[], list[tuple[int, int, str]]] | None = None,
                 close_window: Callable[[int], None] | None = None):
        self.cfg = cfg
        roots = dict(cfg.roots)
        if cfg.full_access:
            roots.setdefault("Home", cfg.home)
        self.sandbox = Sandbox(roots, cfg.deny_patterns)
        self.launch = launcher or default_launcher
        self.open_url_fn = open_url or default_open_url
        self.open_path_fn = open_path or default_open_path
        self.shortcut_dirs = start_menu_dirs() if shortcut_dirs is None else shortcut_dirs
        self.start_apps_fn = start_apps or default_start_apps
        self.press_key = press_key or default_press_key
        self.list_windows = list_windows or default_list_windows
        self.close_window = close_window or default_close_window
        self._start_apps_cache: tuple[float, list[dict]] = (0.0, [])
        self.current_project: str | None = None
        self._state_path = cfg.data_dir / "state.json"
        with contextlib.suppress(OSError, ValueError):
            self.current_project = json.loads(self._state_path.read_text()).get("project")

    # Names the hub may call. Anything else is refused.
    CAPABILITIES = ("open_project", "open_app", "close_app", "open_url", "find_files",
                    "list_folder", "read_file", "write_file", "move_file", "delete_file",
                    "organise_folder", "run_command", "screenshot", "system_info",
                    "send_file", "lock_screen", "media_control", "open_spotify")
    FULL_ACCESS_CAPABILITIES = ("run_shell",)

    def capabilities(self) -> list[str]:
        caps = list(self.CAPABILITIES)
        if self.cfg.full_access:
            caps += self.FULL_ACCESS_CAPABILITIES
        return caps

    async def run(self, action: str, params: dict, progress: Callable[[str], Any]) -> dict:
        if action not in self.capabilities():
            raise ActionError(f"This computer does not allow '{action}'.")
        fn = getattr(self, action)
        try:
            if action in {"run_command", "run_shell"}:
                return await fn(progress=progress, **params)
            return await asyncio.to_thread(fn, **params)
        except PathDenied as exc:
            raise ActionError(str(exc)) from exc
        except TypeError as exc:
            raise ActionError(f"Bad arguments for {action}: {exc}") from exc

    # ---- apps and projects --------------------------------------------------------------
    def _find_project(self, name: str) -> tuple[str, Path]:
        if not self.cfg.projects:
            raise ActionError("No projects are registered on this computer yet. Run "
                              "'tinsel-agent discover-projects' or 'tinsel-agent add-project'.")
        key = name.strip().lower()
        if key in {"current", "my current", "current project", "this"} and self.current_project:
            key = self.current_project.lower()
        names = {n.lower(): n for n in self.cfg.projects}
        match = names.get(key)
        if not match:
            starts = [n for low, n in names.items() if low.startswith(key) or key.startswith(low)]
            contains = [n for low, n in names.items() if key in low]
            close = difflib.get_close_matches(key, list(names), n=1, cutoff=0.6)
            pick = starts or contains or [names[c] for c in close]
            if len(pick) > 1:
                pick.sort(key=len)
            match = pick[0] if pick else None
        if not match:
            raise ActionError(f"I couldn't find a project called '{name}'. Known projects: "
                              f"{', '.join(sorted(self.cfg.projects))}.")
        path = Path(self.cfg.projects[match]).expanduser()
        if not path.is_dir():
            raise ActionError(f"The {match} project folder is missing: {path}")
        return match, path

    def _app_argv(self, app: str) -> tuple[str, dict, list[str]]:
        key = app.strip().lower().replace(" ", "")
        aliases = {"code": "vscode", "visualstudiocode": "vscode", "fileexplorer": "explorer",
                   "powershell": "terminal", "calc": "calculator", "chromebrowser": "chrome"}
        key = aliases.get(key, key)
        spec = self.cfg.apps.get(key)
        if not spec and self.cfg.full_access:
            spec = self._find_installed_app(app)
        if not spec and self.cfg.full_access:
            raise ActionError(self._not_installed(app))
        if not spec:
            raise ActionError(f"'{app}' is not an approved app. Approved apps: "
                              f"{', '.join(sorted(self.cfg.apps))}.")
        if spec.get("shortcut"):
            return key, spec, []
        for cand in spec.get("candidates", []):
            found = cand if os.path.isabs(cand) and os.path.exists(cand) else shutil.which(cand)
            if found:
                return key, spec, [found, *spec.get("args", [])]
        if spec.get("url"):
            return key, spec, []
        raise ActionError(f"{spec.get('label', app)} doesn't seem to be installed here.")

    def _find_installed_app(self, app: str) -> dict | None:
        """Full access: any installed app, found by its Start Menu name or on PATH."""
        wanted = app.strip().lower()
        if not wanted or any(c in wanted for c in "\\/:*?\"<>|"):
            return None
        shortcuts: dict[str, Path] = {}
        for base in self.shortcut_dirs:
            if base.is_dir():
                for lnk in base.rglob("*.lnk"):
                    if "uninstall" not in lnk.stem.lower():
                        shortcuts.setdefault(lnk.stem.lower(), lnk)
        store = {a["name"].lower(): a for a in self._start_apps()
                 if "uninstall" not in a["name"].lower()}
        names = list({*shortcuts, *store})
        match = (wanted if wanted in names else
                 next((n for n in sorted(names, key=len) if n.startswith(wanted)), None) or
                 next((n for n in sorted(names, key=len) if wanted in n), None) or
                 next(iter(difflib.get_close_matches(wanted, names, n=1, cutoff=0.75)), None))
        if match in shortcuts:
            lnk = shortcuts[match]
            return {"label": lnk.stem, "shortcut": str(lnk), "process": f"{lnk.stem}.exe"}
        if match in store:
            entry = store[match]
            # Store apps start through the AppsFolder shell namespace.
            return {"label": entry["name"], "shortcut": f"shell:AppsFolder\\{entry['appid']}",
                    "process": f"{entry['name'].split()[0]}.exe"}
        exe = shutil.which(wanted)
        if exe:
            return {"label": Path(exe).stem, "candidates": [exe],
                    "process": Path(exe).name}
        return None

    def _not_installed(self, app: str) -> str:
        names = [a["name"] for a in self._start_apps()]
        for base in self.shortcut_dirs:
            if base.is_dir():
                names += [lnk.stem for lnk in base.rglob("*.lnk")]
        close = difflib.get_close_matches(app, names, n=3, cutoff=0.6)
        hint = f" Did you mean {', '.join(close)}?" if close else (
            " It may only exist as a website or phone app. Install it (for example with "
            "winget) or open its website instead.")
        return f"I couldn't find an app called '{app}' installed on this laptop.{hint}"

    def _start_apps(self) -> list[dict]:
        stamp, apps = self._start_apps_cache
        if not apps or time.time() - stamp > 600:
            apps = self.start_apps_fn()
            self._start_apps_cache = (time.time(), apps)
        return apps

    def _remember_project(self, name: str) -> None:
        self.current_project = name
        with contextlib.suppress(OSError):
            self._state_path.parent.mkdir(parents=True, exist_ok=True)
            self._state_path.write_text(json.dumps({"project": name}))

    def open_project(self, project: str, app: str | None = None) -> dict:
        name, path = self._find_project(project)
        key, spec, argv = self._app_argv(app or "vscode")
        if not argv:
            raise ActionError(f"{spec.get('label', key)} can't open folders.")
        self.launch([*argv, str(path)], str(path))
        self._remember_project(name)
        return {"project": name, "app": spec.get("label", key),
                "summary": f"Opened the {name} project in {spec.get('label', key)}."}

    def open_app(self, app: str, path: str | None = None) -> dict:
        key, spec, argv = self._app_argv(app)
        label = spec.get("label", key)
        if spec.get("shortcut"):
            if path:
                raise ActionError(f"I can open {label}, but not with a file. Open the file "
                                  "on its own and Windows will pick the app.")
            target = spec["shortcut"]
            if target.startswith("shell:"):
                self.launch(["explorer.exe", target], None)
            else:
                self.open_path_fn(target)
            return {"app": label, "summary": f"Opened {label}."}
        if not argv:
            self.open_url_fn(spec["url"])
            return {"app": label, "summary": f"Opened {label}."}
        if path:
            target = self.sandbox.resolve(path, must_exist=True)
            argv = [*argv, str(target)]
        self.launch(argv, None)
        where = f" with {self.sandbox.display(Path(argv[-1]))}" if path else ""
        return {"app": label, "summary": f"Opened {label}{where}."}

    def close_app(self, app: str) -> dict:
        try:
            key, spec, _ = self._app_argv(app)
        except ActionError:
            if not self.cfg.full_access:
                raise
            key, spec = app.strip(), {}
        label = spec.get("label", key)
        names = {spec["process"].lower()} if spec.get("process") else set()
        if not names and not self.cfg.full_access:
            raise ActionError(f"I don't know how to close {label}.")
        procs = self._matching_processes(app, names)
        # First choice: close its windows, as if you clicked X. This also covers web apps
        # (Snapchat, installed from Edge/Chrome) that have no process of their own.
        windows = self._matching_windows(app, {p.pid for p in procs})
        if windows:
            for hwnd, _pid, _title in windows:
                self.close_window(hwnd)
            n = len(windows)
            return {"closed_windows": n, "windows": [t for _, _, t in windows][:10],
                    "summary": f"Closed {label} ({n} window{'s' if n != 1 else ''})."}
        if not procs:
            return {"summary": f"{label} wasn't running."}
        import psutil

        closed = 0
        for proc in procs:
            with contextlib.suppress(psutil.Error):
                proc.terminate()
                closed += 1
        shown = sorted({(p.info.get("name") or "") for p in procs})
        return {"closed": closed, "processes": shown,
                "summary": f"Closed {label} ({closed} process{'es' if closed != 1 else ''})."}

    def _matching_windows(self, app: str, pids: set[int]) -> list[tuple[int, int, str]]:
        wanted = " ".join(app.lower().split())
        if len(wanted) < 2:
            return []
        try:
            windows = self.list_windows()
        except Exception:  # noqa: BLE001 - window listing is best effort
            return []
        browser_pids = self._browser_pids() if windows else set()
        mine = {os.getpid(), os.getppid()}
        out = []
        for hwnd, pid, title in windows:
            if pid in mine:
                continue
            t = " ".join(title.lower().split())
            if pid in pids:
                out.append((hwnd, pid, title))
            elif not self.cfg.full_access:
                continue
            elif pid in browser_pids:
                # A browser window titled "Snapchat" is an installed web app; one titled
                # "Snapchat - Microsoft Edge" is a tab, and closing it would close them all.
                if t == wanted:
                    out.append((hwnd, pid, title))
            elif (t == wanted or t.startswith(wanted + " ") or t.endswith(" " + wanted)
                  or f"- {wanted}" in t):
                out.append((hwnd, pid, title))
        return out

    def _browser_pids(self) -> set[int]:
        try:
            import psutil

            return {p.pid for p in psutil.process_iter(["name"])
                    if (p.info.get("name") or "").lower() in BROWSERS}
        except Exception:  # noqa: BLE001
            return set()

    # Never closed by name, whatever is asked: Windows itself and this assistant.
    PROTECTED = {"explorer.exe", "winlogon.exe", "csrss.exe", "lsass.exe", "services.exe",
                 "svchost.exe", "dwm.exe", "smss.exe", "wininit.exe", "system", "registry",
                 "fontdrvhost.exe", "sihost.exe", "ctfmon.exe", "ollama.exe",
                 "ollama app.exe", "tailscaled.exe", "tailscale-ipn.exe"}

    # Developer tools that run inside other apps' folders; closing "Claude" means the
    # desktop app, not a coding session running in the background.
    PROTECTED_PATHS = ("/claude-code/", "/tinselconnect/", "/tinsel-connect/")

    def _matching_processes(self, app: str, exact: set[str]) -> list:
        """The user's own processes for an app: by known exe name, or (full access) by a
        process or install-folder name that matches what was asked."""
        import psutil

        wanted = re.sub(r"[^a-z0-9]", "", app.lower())
        mine = {os.getpid(), os.getppid()}
        with contextlib.suppress(psutil.Error):
            mine |= {p.pid for p in psutil.Process().parents()}
        try:
            me = psutil.Process().username()
        except psutil.Error:
            me = None
        out = []
        for proc in psutil.process_iter(["name", "exe", "username"]):
            info = proc.info
            name = (info.get("name") or "").lower()
            if proc.pid in mine or name in self.PROTECTED or not name:
                continue
            exe_path = (info.get("exe") or "").lower().replace("\\", "/")
            if any(part in exe_path for part in self.PROTECTED_PATHS):
                continue
            if me and info.get("username") and info["username"] != me:
                continue
            hit = name in exact
            if not hit and self.cfg.full_access and len(wanted) >= 3:
                stem = re.sub(r"[^a-z0-9]", "", name.rsplit(".", 1)[0])
                folder = re.sub(r"[^a-z0-9]", "", Path(info.get("exe") or "").parent.name.lower())
                hit = stem == wanted or stem.startswith(wanted) or (
                    folder.endswith(wanted) and stem not in {"python", "pythonw", "node"})
            if hit:
                out.append(proc)
        return out

    def open_url(self, url: str) -> dict:
        parsed = urlparse(url.strip())
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ActionError("Only http and https links can be opened.")
        self.open_url_fn(parsed.geturl())
        return {"summary": f"Opened {parsed.netloc} in the browser."}

    # ---- files ----------------------------------------------------------------------
    def _walk(self, top: Path, max_entries: int = 50_000):
        stack, seen = [top], 0
        while stack:
            d = stack.pop()
            try:
                entries = list(os.scandir(d))
            except OSError:
                continue
            for e in entries:
                seen += 1
                if seen > max_entries:
                    return
                name = e.name
                if name.startswith(".") or self.sandbox.is_denied_name(name):
                    continue
                try:
                    if e.is_dir(follow_symlinks=False):
                        if name.lower() not in SKIP_DIRS:
                            stack.append(Path(e.path))
                    elif e.is_file(follow_symlinks=False):
                        yield e
                except OSError:
                    continue

    def find_files(self, folder: str | None = None, name_contains: str | None = None,
                   extensions: list[str] | None = None,
                   modified_within_days: float | None = None, limit: int = 20) -> dict:
        limit = max(1, min(int(limit or 20), 100))
        tops = [self.sandbox.resolve(folder, must_exist=True)] if folder else [
            Path(p) for p in self.cfg.roots.values() if Path(p).is_dir()]
        exts = {e.lower().lstrip(".") for e in (extensions or [])}
        needle = (name_contains or "").lower().strip()
        cutoff = time.time() - float(modified_within_days) * 86400 if modified_within_days \
            else None
        hits = []
        seen_paths = set()
        for top in tops:
            for e in self._walk(top):
                if e.path in seen_paths:
                    continue
                name = e.name.lower()
                if needle and needle not in name:
                    continue
                if exts and name.rsplit(".", 1)[-1] not in exts:
                    continue
                try:
                    st = e.stat()
                except OSError:
                    continue
                if cutoff and st.st_mtime < cutoff:
                    continue
                seen_paths.add(e.path)
                hits.append((st.st_mtime, st.st_size, Path(e.path)))
        hits.sort(reverse=True)
        files = [{"path": self.sandbox.display(p), "name": p.name, "size": size,
                  "modified": datetime.fromtimestamp(mt).isoformat(timespec="minutes")}
                 for mt, size, p in hits[:limit]]
        if not files:
            summary = "I didn't find any matching files."
        else:
            listing = "\n".join(f"- {f['path']} ({_human(f['size'])}, {f['modified']})"
                                for f in files[:10])
            summary = f"Found {len(hits)} file(s); newest first:\n{listing}"
        return {"files": files, "total": len(hits), "summary": summary}

    def list_folder(self, path: str) -> dict:
        target = self.sandbox.resolve(path, must_exist=True)
        if not target.is_dir():
            raise ActionError(f"{self.sandbox.display(target)} is not a folder.")
        items = []
        for e in sorted(os.scandir(target), key=lambda x: x.name.lower())[:300]:
            if e.name.startswith(".") or self.sandbox.is_denied_name(e.name):
                continue
            with contextlib.suppress(OSError):
                is_dir = e.is_dir()
                items.append({"name": e.name, "type": "folder" if is_dir else "file",
                              "size": None if is_dir else e.stat().st_size})
        folders = sum(1 for i in items if i["type"] == "folder")
        return {"path": self.sandbox.display(target), "items": items,
                "summary": f"{self.sandbox.display(target)} has {len(items) - folders} files "
                           f"and {folders} folders."}

    def read_file(self, path: str) -> dict:
        target = self.sandbox.resolve(path, must_exist=True)
        if not target.is_file():
            raise ActionError("That is not a file.")
        size = target.stat().st_size
        if size > self.cfg.max_read_bytes:
            raise ActionError(f"That file is too large to read ({_human(size)}).")
        ext = target.suffix.lower().lstrip(".")
        if ext == "docx":
            text = _docx_text(target)
        elif ext == "pdf":
            text = _pdf_text(target)
        elif ext in TEXT_EXTS or not ext:
            text = target.read_text(encoding="utf-8", errors="replace")
        else:
            raise ActionError(f"I can't read .{ext} files as text.")
        return {"path": self.sandbox.display(target), "chars": len(text), "text": text[:20_000],
                "truncated": len(text) > 20_000,
                "summary": f"Read {self.sandbox.display(target)} ({len(text)} characters)."}

    def write_file(self, path: str, content: str, overwrite: bool = False) -> dict:
        target = self.sandbox.resolve(path)
        if target.exists() and target.is_dir():
            raise ActionError("That path is a folder.")
        if target.exists() and not overwrite:
            raise ActionError(f"{self.sandbox.display(target)} already exists; I won't "
                              "overwrite it without your approval.")
        if len(content.encode()) > 5_000_000:
            raise ActionError("That content is too large.")
        backup = None
        if target.exists():
            backup = self._to_trash(target, copy=True)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        verb = "Updated" if backup else "Saved"
        return {"path": self.sandbox.display(target), "backup": backup,
                "summary": f"{verb} {self.sandbox.display(target)}."}

    def move_file(self, source: str, destination: str) -> dict:
        src = self.sandbox.resolve(source, must_exist=True)
        dst = self.sandbox.resolve(destination)
        if dst.is_dir():
            dst = dst / src.name
            self.sandbox.resolve(str(dst))
        if dst.exists():
            raise ActionError(f"{self.sandbox.display(dst)} already exists.")
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(src), str(dst))
        return {"from": self.sandbox.display(src), "to": self.sandbox.display(dst),
                "summary": f"Moved to {self.sandbox.display(dst)}."}

    def _to_trash(self, path: Path, copy: bool = False) -> str:
        self.cfg.trash_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        dest = self.cfg.trash_dir / f"{stamp}_{path.name}"
        n = 1
        while dest.exists():
            dest = self.cfg.trash_dir / f"{stamp}_{n}_{path.name}"
            n += 1
        if copy:
            shutil.copy2(path, dest)
        else:
            shutil.move(str(path), str(dest))
        with (self.cfg.trash_dir / "manifest.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"original": str(path), "trashed": str(dest),
                                 "at": stamp}) + "\n")
        return str(dest)

    def delete_file(self, path: str) -> dict:
        target = self.sandbox.resolve(path, must_exist=True)
        if target.is_dir():
            raise ActionError("Deleting folders isn't allowed; delete files one at a time.")
        if any(Path(os.path.realpath(r)) == target for r in self.cfg.roots.values()):
            raise ActionError("An approved folder itself can't be deleted.")
        trashed = self._to_trash(target)
        return {"trashed_to": trashed, "summary": f"Deleted {self.sandbox.display(target)} "
                f"(recoverable from the assistant's trash folder)."}

    def organise_folder(self, folder: str, apply: bool = False) -> dict:
        top = self.sandbox.resolve(folder, must_exist=True)
        if not top.is_dir():
            raise ActionError("That is not a folder.")
        now = time.time()
        plan = []
        for e in os.scandir(top):
            if not e.is_file(follow_symlinks=False) or e.name.startswith("."):
                continue
            ext = e.name.rsplit(".", 1)[-1].lower() if "." in e.name else ""
            if ext in PARTIAL_DOWNLOADS or e.name.lower() in {"desktop.ini", "thumbs.db"}:
                continue
            if now - e.stat().st_mtime < 120:
                continue  # probably still downloading or in use
            plan.append({"file": e.name, "to": category_for(e.name)})
        counts: dict[str, int] = {}
        for p in plan:
            counts[p["to"]] = counts.get(p["to"], 0) + 1
        shown = self.sandbox.display(top)
        breakdown = ", ".join(f"{n} to {c}" for c, n in sorted(counts.items(), key=lambda x: -x[1]))
        if not plan:
            return {"plan": [], "applied": False,
                    "summary": f"{shown} has no loose files to organise."}
        if not apply:
            return {"plan": plan[:200], "applied": False, "counts": counts,
                    "summary": f"Plan for {shown}: move {len(plan)} files ({breakdown}). "
                               "Say 'go ahead' to do it (you'll get an approval prompt)."}
        moved, undo = 0, []
        for p in plan:
            src = top / p["file"]
            dest_dir = top / p["to"]
            dest_dir.mkdir(exist_ok=True)
            dest = dest_dir / p["file"]
            n = 1
            while dest.exists():
                dest = dest_dir / f"{src.stem} ({n}){src.suffix}"
                n += 1
            try:
                shutil.move(str(src), str(dest))
            except OSError:
                continue
            moved += 1
            undo.append({"from": str(dest), "to": str(src)})
        self.cfg.undo_dir.mkdir(parents=True, exist_ok=True)
        undo_file = self.cfg.undo_dir / f"organise-{datetime.now():%Y%m%d-%H%M%S}.json"
        undo_file.write_text(json.dumps(undo, indent=1), encoding="utf-8")
        return {"moved": moved, "applied": True, "counts": counts, "undo_log": str(undo_file),
                "summary": f"Organised {shown}: moved {moved} files ({breakdown})."}

    # ---- commands -------------------------------------------------------------------
    async def run_command(self, name: str, project: str | None = None,
                          progress: Callable[[str], Any] | None = None) -> dict:
        spec = self.cfg.commands.get(name) or self.cfg.commands.get(name.lower())
        if not spec:
            raise ActionError(f"'{name}' is not an approved command. Approved commands: "
                              f"{', '.join(sorted(self.cfg.commands))}.")
        proj_name = project or self.current_project
        if not proj_name:
            raise ActionError("Which project? Open one first or name it, e.g. 'run tests in "
                              "tinsel'.")
        proj_name, cwd = self._find_project(proj_name)
        argv = list(spec["argv"])
        if argv and argv[0] == "python":
            argv[0] = _project_python(cwd)
        exe = argv[0] if os.path.isabs(argv[0]) else shutil.which(argv[0])
        if not exe:
            raise ActionError(f"'{argv[0]}' isn't installed or isn't on PATH.")
        argv[0] = exe
        started = time.time()
        code, out = await _stream(argv, cwd, progress)
        tail = "\n".join(out)[-4000:]
        label = spec.get("label", name)
        ok_word = "passed" if name == "tests" else "finished"
        verdict = ok_word if code == 0 else f"failed (exit code {code})"
        result = {"project": proj_name, "command": name, "exit_code": code,
                  "seconds": round(time.time() - started, 1), "output_tail": tail,
                  "summary": f"{label} in {proj_name} {verdict}. Last line: "
                             f"{next((x for x in reversed(out) if x.strip()), '(no output)')}"}
        if code != 0:
            raise ActionResultError(result["summary"], result)
        return result

    async def run_shell(self, command: str, folder: str | None = None,
                        timeout_s: int | None = None,
                        progress: Callable[[str], Any] | None = None) -> dict:
        """Full access only: run a PowerShell command as the signed-in user (not admin).
        The hub always asks the owner first; this is never trusted automatically."""
        if not self.cfg.full_access:
            raise ActionError("Commands need full access, which is off on this computer.")
        command = (command or "").strip()
        if not command:
            raise ActionError("No command given.")
        if len(command) > 8000:
            raise ActionError("That command is too long.")
        cwd = self.sandbox.resolve(folder, must_exist=True) if folder else Path(self.cfg.home)
        if not cwd.is_dir():
            raise ActionError(f"{self.sandbox.display(cwd)} is not a folder.")
        limit = max(5, min(int(timeout_s or self.cfg.shell_timeout_s), 1800))
        argv = _shell_argv(command)
        started = time.time()
        try:
            code, out = await asyncio.wait_for(_stream(argv, cwd, progress), limit)
        except TimeoutError as exc:
            raise ActionError(f"The command was stopped after {limit} seconds.") from exc
        tail = "\n".join(out)[-6000:]
        last = next((x for x in reversed(out) if x.strip()), "(no output)")
        verdict = "finished" if code == 0 else f"failed (exit code {code})"
        result = {"command": command, "folder": self.sandbox.display(cwd), "exit_code": code,
                  "seconds": round(time.time() - started, 1), "output_tail": tail,
                  "summary": f"The command {verdict}. Last line: {last[:300]}"}
        if code != 0:
            raise ActionResultError(result["summary"], result)
        return result

    # ---- screen and system ------------------------------------------------------------
    def screenshot(self) -> dict:
        try:
            from PIL import ImageGrab
        except ImportError as exc:
            raise ActionError("Screenshots need Pillow: pip install pillow") from exc
        try:
            img = ImageGrab.grab(all_screens=True)
        except OSError as exc:
            raise ActionError(f"Couldn't capture the screen ({exc}). Is the laptop locked or "
                              "is the agent running as a service?") from exc
        if img.width > self.cfg.screenshot_max_width:
            ratio = self.cfg.screenshot_max_width / img.width
            img = img.resize((self.cfg.screenshot_max_width, int(img.height * ratio)))
        buf = io.BytesIO()
        img.convert("RGB").save(buf, format="JPEG", quality=80)
        data = buf.getvalue()
        name = f"screenshot-{datetime.now():%Y%m%d-%H%M%S}.jpg"
        return {"width": img.width, "height": img.height,
                "attachments": [{"name": name, "mime": "image/jpeg",
                                 "data_b64": base64.b64encode(data).decode()}],
                "summary": f"Here's the screen ({img.width}x{img.height})."}

    def system_info(self) -> dict:
        import psutil

        vm = psutil.virtual_memory()
        disk_root = os.environ.get("SystemDrive", "C:") + "\\" if os.name == "nt" else "/"
        du = psutil.disk_usage(disk_root)
        batt = psutil.sensors_battery() if hasattr(psutil, "sensors_battery") else None
        info = {
            "hostname": platform.node(), "os": f"{platform.system()} {platform.release()}",
            "cpu_percent": psutil.cpu_percent(interval=0.5),
            "ram_used_gb": round(vm.used / 1e9, 1), "ram_total_gb": round(vm.total / 1e9, 1),
            "disk_free_gb": round(du.free / 1e9, 1), "disk_total_gb": round(du.total / 1e9, 1),
            "uptime_hours": round((time.time() - psutil.boot_time()) / 3600, 1),
            "battery_percent": round(batt.percent) if batt else None,
            "plugged_in": batt.power_plugged if batt else None, "gpu": _gpu_info(),
        }
        parts = [f"CPU {info['cpu_percent']}%",
                 f"RAM {info['ram_used_gb']}/{info['ram_total_gb']} GB",
                 f"{info['disk_free_gb']} GB disk free"]
        if info["battery_percent"] is not None:
            plug = "charging" if info["plugged_in"] else "on battery"
            parts.append(f"battery {info['battery_percent']}% ({plug})")
        if info["gpu"]:
            g = info["gpu"]
            parts.append(f"GPU {g['util_percent']}%, VRAM {g['vram_used_mb']}/"
                         f"{g['vram_total_mb']} MB")
        return {**info, "summary": f"{info['hostname']}: " + ", ".join(parts) + "."}

    def send_file(self, path: str) -> dict:
        target = self.sandbox.resolve(path, must_exist=True)
        if not target.is_file():
            raise ActionError("That is not a file.")
        size = target.stat().st_size
        if size > self.cfg.max_send_bytes:
            raise ActionError(f"That file is too big to send ({_human(size)}; limit "
                              f"{_human(self.cfg.max_send_bytes)}).")
        import mimetypes

        data = target.read_bytes()
        return {"attachments": [{"name": target.name,
                                 "mime": mimetypes.guess_type(target.name)[0]
                                 or "application/octet-stream",
                                 "data_b64": base64.b64encode(data).decode()}],
                "summary": f"Sent {target.name} ({_human(size)}). It's in Files."}

    # ---- music ----------------------------------------------------------------------
    def media_control(self, action: str, times: int = 1) -> dict:
        """Press a media key: works with Spotify, YouTube in a browser, and most players."""
        key = action.strip().lower().replace(" ", "_").replace("-", "_")
        key = {"play": "play_pause", "pause": "play_pause", "resume": "play_pause",
               "skip": "next", "prev": "previous", "back": "previous", "louder": "volume_up",
               "quieter": "volume_down", "unmute": "mute"}.get(key, key)
        if key not in MEDIA_KEYS:
            raise ActionError(f"Unknown media action '{action}'. Try: "
                              f"{', '.join(MEDIA_KEYS)}.")
        count = max(1, min(int(times or 1), 25 if key.startswith("volume") else 5))
        for _ in range(count):
            self.press_key(MEDIA_KEYS[key])
            if count > 1:
                time.sleep(0.05)
        words = {"play_pause": "Pressed play/pause", "next": "Skipped to the next track",
                 "previous": "Went back a track", "stop": "Stopped playback",
                 "volume_up": "Turned the volume up", "volume_down": "Turned the volume down",
                 "mute": "Toggled mute"}[key]
        return {"action": key, "times": count, "summary": f"{words}."}

    def open_spotify(self, query: str | None = None, uri: str | None = None) -> dict:
        """Open Spotify on a search, or on a spotify: link, in the desktop app."""
        if uri:
            uri = uri.strip()
            m = re.match(r"https?://open\.spotify\.com/(?:intl-\w+/)?(track|album|artist|"
                         r"playlist|show|episode)/([A-Za-z0-9]+)", uri)
            if m:
                uri = f"spotify:{m.group(1)}:{m.group(2)}"
            if not re.fullmatch(r"spotify:(track|album|artist|playlist|show|episode):"
                                r"[A-Za-z0-9]+", uri):
                raise ActionError("That isn't a Spotify link.")
            self.open_path_fn(uri)
            return {"uri": uri, "summary": "Opened it in Spotify."}
        q = " ".join((query or "").split())
        if not q:
            self.open_path_fn("spotify:")
            return {"summary": "Opened Spotify."}
        self.open_path_fn("spotify:search:" + quote(q[:200]))
        return {"query": q, "summary": f"Opened a Spotify search for '{q}'."}

    def lock_screen(self) -> dict:
        if os.name != "nt":
            raise ActionError("Locking is only implemented on Windows so far.")
        import ctypes

        if not ctypes.windll.user32.LockWorkStation():
            raise ActionError("Windows refused to lock the screen.")
        return {"summary": "Locked the laptop."}


class ActionResultError(ActionError):
    """A failure that still has useful output (e.g. failing tests)."""

    def __init__(self, message: str, output: dict):
        super().__init__(message)
        self.output = output


def _shell_argv(command: str) -> list[str]:
    if os.name == "nt":
        exe = shutil.which("powershell.exe") or "powershell.exe"
        return [exe, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                "-Command", command]
    return [shutil.which("bash") or "/bin/sh", "-c", command]


async def _stream(argv: list[str], cwd: Path,
                  progress: Callable[[str], Any] | None) -> tuple[int, list[str]]:
    """Run a program, stream its output as progress, and kill its whole tree if the
    task is cancelled or times out."""
    kwargs: dict[str, Any] = {}
    if os.name == "nt":
        kwargs["creationflags"] = 0x00000200 | 0x08000000  # NEW_PROCESS_GROUP | NO_WINDOW
    else:
        kwargs["start_new_session"] = True
    proc = await asyncio.create_subprocess_exec(
        *argv, cwd=str(cwd), stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT, **kwargs)
    out: list[str] = []
    last_progress = 0.0
    try:
        assert proc.stdout is not None
        async for raw in proc.stdout:
            line = raw.decode(errors="replace").rstrip()
            out.append(line)
            if len(out) > 20_000:
                del out[:10_000]
            if progress and time.time() - last_progress > 1.0 and line.strip():
                progress(line[:200])
                last_progress = time.time()
        code = await proc.wait()
    except asyncio.CancelledError:
        _kill_tree(proc.pid)
        raise
    return code, out


def _project_python(cwd: Path) -> str:
    for rel in (".venv/Scripts/python.exe", "venv/Scripts/python.exe", ".venv/bin/python",
                "venv/bin/python"):
        cand = cwd / rel
        if cand.exists():
            return str(cand)
    return sys.executable if not getattr(sys, "frozen", False) else "python"


def _kill_tree(pid: int) -> None:
    try:
        import psutil

        parent = psutil.Process(pid)
        for child in parent.children(recursive=True):
            with contextlib.suppress(psutil.Error):
                child.kill()
        parent.kill()
    except Exception:  # noqa: BLE001 - best effort; the process may already be gone
        with contextlib.suppress(OSError):
            os.kill(pid, signal.SIGTERM)


def _gpu_info() -> dict | None:
    exe = shutil.which("nvidia-smi")
    if not exe:
        return None
    try:
        out = subprocess.run(  # noqa: S603 - fixed argv
            [exe, "--query-gpu=name,utilization.gpu,memory.used,memory.total",
             "--format=csv,noheader,nounits"], capture_output=True, text=True, timeout=5,
            check=True).stdout.strip().splitlines()[0]
        name, util, used, total = [x.strip() for x in out.split(",")]
        return {"name": name, "util_percent": int(util), "vram_used_mb": int(used),
                "vram_total_mb": int(total)}
    except (subprocess.SubprocessError, OSError, ValueError, IndexError):
        return None


def _human(n: int) -> str:
    size = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024:
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} TB"


def _docx_text(path: Path) -> str:
    try:
        with zipfile.ZipFile(path) as z:
            xml = z.read("word/document.xml")
    except (zipfile.BadZipFile, KeyError) as exc:
        raise ActionError("That Word file couldn't be opened.") from exc
    ns = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    root = ElementTree.fromstring(xml)  # noqa: S314 - local file from an approved folder
    paras = []
    for p in root.iter(f"{ns}p"):
        paras.append("".join(t.text or "" for t in p.iter(f"{ns}t")))
    return "\n".join(x for x in paras if x.strip())


def _pdf_text(path: Path) -> str:
    try:
        from pypdf import PdfReader
    except ImportError as exc:
        raise ActionError("Reading PDFs needs pypdf on the laptop: pip install pypdf") from exc
    reader = PdfReader(str(path))
    return "\n".join((page.extract_text() or "") for page in reader.pages[:50])


def discover_projects(search_dirs: list[str], max_depth: int = 2) -> dict[str, str]:
    """Find git repositories (folders with .git) up to ``max_depth`` levels down."""
    found: dict[str, str] = {}
    for base in search_dirs:
        root = Path(base).expanduser()
        if not root.is_dir():
            continue
        frontier = [(root, 0)]
        while frontier:
            d, depth = frontier.pop()
            try:
                entries = list(os.scandir(d))
            except OSError:
                continue
            if any(e.name == ".git" for e in entries):
                found.setdefault(d.name.lower(), str(d))
                continue
            if depth >= max_depth:
                continue
            for e in entries:
                if (e.is_dir(follow_symlinks=False) and not e.name.startswith(".")
                        and e.name.lower() not in SKIP_DIRS):
                    frontier.append((Path(e.path), depth + 1))
    return found

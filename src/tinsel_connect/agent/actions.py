"""The actions this computer can perform. Each one validates its own inputs; the hub's
permission checks are a second, independent layer.

Apps start from argument lists, never through ``cmd /c`` or ``sh -c``. The one action
that takes free-form command text, ``run_shell``, exists only with full access, and the
hub always asks the owner before running it.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import contextlib
import difflib
import html
import io
import json
import os
import platform
import re
import shutil
import signal
import subprocess
import sys
import threading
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
VIDEO_EXTS = {"mp4", "mkv", "avi", "mov", "webm", "m4v", "wmv", "flv"}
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
    """Open a file, app, or URI the way double-clicking it would."""
    if os.name == "nt":
        os.startfile(path)  # noqa: S606 - a Start Menu shortcut chosen by name
    elif sys.platform == "darwin":
        subprocess.Popen(["open", path], stdout=subprocess.DEVNULL,  # noqa: S603,S607
                         stderr=subprocess.DEVNULL, start_new_session=True)
    else:
        subprocess.Popen(["xdg-open", path], stdout=subprocess.DEVNULL,  # noqa: S603,S607
                         stderr=subprocess.DEVNULL, start_new_session=True)


def start_menu_dirs() -> list[Path]:
    dirs = []
    for base in (os.environ.get("ProgramData"), os.environ.get("APPDATA")):
        if base:
            dirs.append(Path(base) / "Microsoft" / "Windows" / "Start Menu" / "Programs")
    for base in (os.environ.get("USERPROFILE"), os.environ.get("PUBLIC")):
        if base:
            dirs.append(Path(base) / "Desktop")
    return dirs


def _steam_root_dirs() -> list[Path]:
    roots: list[Path] = []
    if os.name == "nt":
        with contextlib.suppress(Exception):
            import winreg

            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam") as k:
                val, _ = winreg.QueryValueEx(k, "SteamPath")
                if val:
                    roots.append(Path(str(val)))
    for env_var in ("ProgramFiles(x86)", "ProgramFiles"):
        base = os.environ.get(env_var)
        if base:
            roots.append(Path(base) / "Steam")
    seen: list[Path] = []
    for r in roots:
        if r.is_dir() and r not in seen:
            seen.append(r)
    return seen


def scan_steam_libraries(steam_roots: list[Path]) -> list[dict]:
    """Parse Steam libraryfolders.vdf and appmanifest_*.acf to find installed games."""
    lib_dirs: list[Path] = []
    for root in steam_roots:
        if root not in lib_dirs:
            lib_dirs.append(root)
        vdf = root / "steamapps" / "libraryfolders.vdf"
        if vdf.is_file():
            with contextlib.suppress(OSError):
                text = vdf.read_text(encoding="utf-8", errors="replace")
                for m in re.finditer(r'"path"\s+"([^"]+)"', text):
                    p = Path(m.group(1).replace("\\\\", "\\"))
                    if p.is_dir() and p not in lib_dirs:
                        lib_dirs.append(p)
    games: list[dict] = []
    seen_ids: set[str] = set()
    for lib in lib_dirs:
        steamapps = lib / "steamapps"
        if not steamapps.is_dir():
            continue
        for acf in steamapps.glob("appmanifest_*.acf"):
            with contextlib.suppress(OSError):
                text = acf.read_text(encoding="utf-8", errors="replace")
                m_id = re.search(r'"appid"\s+"(\d+)"', text)
                m_name = re.search(r'"name"\s+"([^"]+)"', text)
                if not (m_id and m_name):
                    continue
                appid, name = m_id.group(1), m_name.group(1).strip()
                if appid in seen_ids or "redistributable" in name.lower():
                    continue
                seen_ids.add(appid)
                games.append({"name": name, "appid": appid,
                              "uri": f"steam://rungameid/{appid}"})
    return games


def default_steam_games() -> list[dict]:
    return scan_steam_libraries(_steam_root_dirs())


def scan_epic_manifests(manifest_dir: Path) -> list[dict]:
    """Parse Epic Games Launcher .item manifests to find installed games."""
    if not manifest_dir.is_dir():
        return []
    games: list[dict] = []
    seen: set[str] = set()
    for item in manifest_dir.glob("*.item"):
        with contextlib.suppress(OSError, ValueError):
            data = json.loads(item.read_text(encoding="utf-8", errors="replace"))
            name = (data.get("DisplayName") or "").strip()
            ns = data.get("CatalogNamespace") or ""
            cid = data.get("CatalogItemId") or ""
            app = data.get("AppName") or ""
            if not (name and ns and cid and app) or name.lower() in seen:
                continue
            seen.add(name.lower())
            uri = (f"com.epicgames.launcher://apps/"
                   f"{quote(ns)}%3A{quote(cid)}%3A{quote(app)}?action=launch&silent=true")
            games.append({"name": name, "uri": uri})
    return games


def default_epic_games() -> list[dict]:
    pd = os.environ.get("ProgramData")
    if not pd:
        return []
    return scan_epic_manifests(Path(pd) / "Epic" / "EpicGamesLauncher" / "Data" / "Manifests")


def default_app_paths() -> dict[str, str]:
    """Read Windows App Paths registry keys (registered executables by short name)."""
    if os.name != "nt":
        return {}
    found: dict[str, str] = {}
    with contextlib.suppress(Exception):
        import winreg

        sub = r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths"
        for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
            with contextlib.suppress(OSError):
                with winreg.OpenKey(hive, sub) as root:
                    i = 0
                    while True:
                        try:
                            key_name = winreg.EnumKey(root, i)
                        except OSError:
                            break
                        i += 1
                        with contextlib.suppress(OSError):
                            with winreg.OpenKey(root, key_name) as sk:
                                exe, _ = winreg.QueryValueEx(sk, "")
                                exe_path = str(exe).strip().strip('"')
                                if exe_path and os.path.exists(exe_path):
                                    stem = Path(key_name).stem.lower()
                                    found.setdefault(stem, exe_path)
    return found


def default_start_apps() -> list[dict]:
    """Every installed app: Start menu / Store on Windows, .app bundles on macOS."""
    if sys.platform == "darwin":
        found: list[dict] = []
        seen: set[str] = set()
        roots = [
            Path("/Applications"),
            Path("/System/Applications"),
            Path("/System/Applications/Utilities"),
            Path("/System/Volumes/Preboot/Cryptexes/App/System/Applications"),
            Path.home() / "Applications",
        ]
        for root in roots:
            if not root.is_dir():
                continue
            with contextlib.suppress(OSError):
                for entry in sorted(root.iterdir()):
                    if entry.suffix.lower() == ".app":
                        key = entry.stem.lower()
                        if key not in seen:
                            seen.add(key)
                            found.append({"name": entry.stem, "appid": str(entry)})
                    elif entry.is_dir() and not entry.name.startswith("."):
                        with contextlib.suppress(OSError):
                            for sub in sorted(entry.iterdir()):
                                if sub.suffix.lower() == ".app":
                                    key = sub.stem.lower()
                                    if key not in seen:
                                        seen.add(key)
                                        found.append({"name": sub.stem, "appid": str(sub)})
        return found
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
    if sys.platform == "darwin":
        _mac_media_key(vk)
        return
    if os.name != "nt":
        raise ActionError("Media keys are only implemented on Windows and macOS so far.")
    import ctypes

    user32 = ctypes.windll.user32
    user32.keybd_event(vk, 0, 0x1, 0)  # KEYEVENTF_EXTENDEDKEY, key down
    user32.keybd_event(vk, 0, 0x1 | 0x2, 0)  # key up


def _mac_media_key(vk: int) -> None:
    """Handle media & volume keys natively on macOS via AppleScript (osascript)."""
    if vk == MEDIA_KEYS["volume_up"]:
        script = "set volume output volume ((output volume of (get volume settings)) + 6)"
        subprocess.run(["osascript", "-e", script], check=False, timeout=5)
        return
    if vk == MEDIA_KEYS["volume_down"]:
        script = "set volume output volume ((output volume of (get volume settings)) - 6)"
        subprocess.run(["osascript", "-e", script], check=False, timeout=5)
        return
    if vk == MEDIA_KEYS["mute"]:
        script = "set volume output muted (not (output muted of (get volume settings)))"
        subprocess.run(["osascript", "-e", script], check=False, timeout=5)
        return
    cmd_map = {
        MEDIA_KEYS["play_pause"]: ("playpause", "playpause"),
        MEDIA_KEYS["next"]: ("next track", "next track"),
        MEDIA_KEYS["previous"]: ("previous track", "previous track"),
        MEDIA_KEYS["stop"]: ("pause", "stop"),
    }
    pair = cmd_map.get(vk)
    if not pair:
        raise ActionError("Unsupported media key on macOS.")
    sp_cmd, mu_cmd = pair
    script = (
        f'if application "Spotify" is running then\n'
        f'  tell application "Spotify" to {sp_cmd}\n'
        f'else if application "Music" is running then\n'
        f'  tell application "Music" to {mu_cmd}\n'
        f'else\n'
        f'  error "No supported media player (Spotify or Music) is running."\n'
        f'end if'
    )
    res = subprocess.run(["osascript", "-e", script], capture_output=True, text=True, timeout=6)
    if res.returncode != 0:
        msg = (res.stderr or "").strip()[:200]
        raise ActionError(msg or "Open Spotify or Apple Music on your Mac to control playback.")


def default_media_status() -> str | None:
    """Return 'playing', 'paused', or None via Windows GSMTC or macOS AppleScript."""
    if sys.platform == "darwin":
        script = (
            'if application "Spotify" is running then\n'
            '  tell application "Spotify" to return (player state as string)\n'
            'else if application "Music" is running then\n'
            '  tell application "Music" to return (player state as string)\n'
            'end if'
        )
        try:
            res = subprocess.run(["osascript", "-e", script],
                                 capture_output=True, text=True, timeout=4)
        except (OSError, subprocess.SubprocessError):
            return None
        val = (res.stdout or "").strip().lower()
        if val == "playing":
            return "playing"
        if val in {"paused", "stopped"}:
            return "paused"
        return None
    if os.name != "nt":
        return None
    exe = shutil.which("powershell.exe") or "powershell.exe"
    ps = (
        "Add-Type -AssemblyName System.Runtime.WindowsRuntime; "
        "$asTask = ([System.WindowsRuntimeSystemExtensions].GetMethods() | "
        "Where-Object { $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 "
        "-and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1' })[0]; "
        "Function Await($op, $t) { $m = $asTask.MakeGenericMethod($t); "
        "$task = $m.Invoke($null, @($op)); $task.Wait(2000) | Out-Null; $task.Result }; "
        "[Windows.Media.Control.GlobalSystemMediaTransportControlsSessionManager,"
        "Windows.Media.Control,ContentType=WindowsRuntime] | Out-Null; "
        "$mgr = Await ([Windows.Media.Control."
        "GlobalSystemMediaTransportControlsSessionManager]::RequestAsync()) "
        "([Windows.Media.Control.GlobalSystemMediaTransportControlsSessionManager]); "
        "$s = $mgr.GetCurrentSession(); "
        "if ($s) { Write-Output $s.GetPlaybackInfo().PlaybackStatus }"
    )
    try:
        res = subprocess.run(
            [exe, "-NoProfile", "-NonInteractive", "-Command", ps],
            capture_output=True, text=True, timeout=4, creationflags=0x08000000,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    val = (res.stdout or "").strip().lower()
    if val == "playing":
        return "playing"
    if val in {"paused", "stopped"}:
        return "paused"
    return None


def default_list_windows() -> list[tuple[int, int, str]]:
    """Visible top-level windows as (handle, process id, title)."""
    if sys.platform == "darwin":
        script = (
            'tell application "System Events"\n'
            '  set out to ""\n'
            '  repeat with p in (every application process whose background only is false)\n'
            '    set out to out & (unix id of p) & "|" & (name of p) & linefeed\n'
            '  end repeat\n'
            '  return out\n'
            'end tell'
        )
        try:
            res = subprocess.run(["osascript", "-e", script],
                                 capture_output=True, text=True, timeout=6)
        except (OSError, subprocess.SubprocessError):
            return []
        found: list[tuple[int, int, str]] = []
        for idx, line in enumerate((res.stdout or "").splitlines(), start=1):
            if "|" not in line:
                continue
            pid_s, title = line.split("|", 1)
            with contextlib.suppress(ValueError):
                found.append((idx, int(pid_s.strip()), title.strip()))
        return found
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


def default_window_action(hwnd: int, action: str) -> None:
    """Focus, minimize, maximize or restore a top-level window (Windows only)."""
    if os.name != "nt":
        raise ActionError("Window control is only implemented on Windows so far.")
    import ctypes

    user32 = ctypes.windll.user32
    sw = {"minimize": 6, "maximize": 3, "restore": 9}
    if action in sw:
        user32.ShowWindow(hwnd, sw[action])
        return
    if action == "focus":
        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, 9)  # SW_RESTORE
        # Windows blocks SetForegroundWindow from background processes unless a key
        # event or thread attachment is present; Alt key tap is the standard gentle nudge.
        user32.keybd_event(0x12, 0, 0, 0)  # VK_MENU down
        user32.keybd_event(0x12, 0, 2, 0)  # VK_MENU up
        user32.SetForegroundWindow(hwnd)
        return
    raise ActionError(f"Unknown window action '{action}'.")


def default_get_clipboard() -> str:
    """Read plain text from the clipboard (Windows 64-bit ctypes or macOS pbpaste)."""
    if sys.platform == "darwin":
        res = subprocess.run(["pbpaste"], capture_output=True, text=True, timeout=5, check=False)
        return res.stdout or ""
    if os.name != "nt":
        raise ActionError("Clipboard access is only implemented on Windows and macOS so far.")
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    user32.IsClipboardFormatAvailable.argtypes = [wintypes.UINT]
    user32.IsClipboardFormatAvailable.restype = wintypes.BOOL
    user32.OpenClipboard.argtypes = [wintypes.HWND]
    user32.OpenClipboard.restype = wintypes.BOOL
    user32.GetClipboardData.argtypes = [wintypes.UINT]
    user32.GetClipboardData.restype = ctypes.c_void_p
    user32.CloseClipboard.argtypes = []
    user32.CloseClipboard.restype = wintypes.BOOL
    kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalUnlock.restype = wintypes.BOOL

    cf_unicodetext = 13
    if not user32.IsClipboardFormatAvailable(cf_unicodetext):
        return ""
    if not user32.OpenClipboard(None):
        raise ActionError("Couldn't open the clipboard right now.")
    try:
        handle = user32.GetClipboardData(cf_unicodetext)
        if not handle:
            return ""
        ptr = kernel32.GlobalLock(handle)
        if not ptr:
            return ""
        try:
            return ctypes.wstring_at(ptr)
        finally:
            kernel32.GlobalUnlock(handle)
    finally:
        user32.CloseClipboard()


def default_set_clipboard(text: str) -> None:
    """Write plain text to the clipboard (Windows 64-bit ctypes or macOS pbcopy)."""
    if sys.platform == "darwin":
        subprocess.run(["pbcopy"], input=text, text=True, timeout=5, check=True)
        return
    if os.name != "nt":
        raise ActionError("Clipboard access is only implemented on Windows and macOS so far.")
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    kernel32.GlobalAlloc.restype = ctypes.c_void_p
    kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalUnlock.restype = wintypes.BOOL
    kernel32.GlobalFree.argtypes = [ctypes.c_void_p]
    kernel32.GlobalFree.restype = ctypes.c_void_p
    user32.OpenClipboard.argtypes = [wintypes.HWND]
    user32.OpenClipboard.restype = wintypes.BOOL
    user32.EmptyClipboard.argtypes = []
    user32.EmptyClipboard.restype = wintypes.BOOL
    user32.SetClipboardData.argtypes = [wintypes.UINT, ctypes.c_void_p]
    user32.SetClipboardData.restype = ctypes.c_void_p
    user32.CloseClipboard.argtypes = []
    user32.CloseClipboard.restype = wintypes.BOOL

    cf_unicodetext = 13
    gmem_moveable = 0x0002
    data = (text + "\x00").encode("utf-16-le")
    hglobal = kernel32.GlobalAlloc(gmem_moveable, len(data))
    if not hglobal:
        raise ActionError("Couldn't allocate clipboard memory.")
    ptr = kernel32.GlobalLock(hglobal)
    if not ptr:
        kernel32.GlobalFree(hglobal)
        raise ActionError("Couldn't lock clipboard memory.")
    ctypes.memmove(ptr, data, len(data))
    kernel32.GlobalUnlock(hglobal)
    if not user32.OpenClipboard(None):
        kernel32.GlobalFree(hglobal)
        raise ActionError("Couldn't open the clipboard right now.")
    try:
        user32.EmptyClipboard()
        if not user32.SetClipboardData(cf_unicodetext, hglobal):
            kernel32.GlobalFree(hglobal)
            raise ActionError("Windows refused to set the clipboard.")
    finally:
        user32.CloseClipboard()


def default_set_volume(level: int) -> None:
    """Set master speaker volume (0-100) on Windows or macOS."""
    if sys.platform == "darwin":
        lvl = max(0, min(100, int(level)))
        script = (f"set volume output volume {lvl} output muted "
                  f"{'true' if lvl <= 0 else 'false'}")
        subprocess.run(["osascript", "-e", script], check=False, timeout=10)
        return
    if os.name != "nt":
        raise ActionError("Setting exact volume is only implemented on Windows and macOS so far.")
    exe = shutil.which("powershell.exe") or "powershell.exe"
    scalar = max(0.0, min(1.0, level / 100.0))
    mute_str = "$true" if level <= 0 else "$false"
    ps = (
        "$code = @'\n"
        "using System; using System.Runtime.InteropServices;\n"
        "[Guid(\"5CDF2C82-841E-4546-9722-0CF74078229A\"), "
        "InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]\n"
        "interface IAudioEndpointVolume {\n"
        "  int _1(); int _2(); int _3(); int _4();\n"
        "  int SetMasterVolumeLevelScalar(float fLevel, IntPtr pguidEventContext);\n"
        "  int _6(); int GetMasterVolumeLevelScalar(out float pfLevel);\n"
        "  int _8(); int _9(); int _10(); int _11();\n"
        "  int SetMute([MarshalAs(UnmanagedType.Bool)] bool bMute, IntPtr pguidEventContext);\n"
        "}\n"
        "[Guid(\"D666063F-1587-4E43-81F1-B948E807363F\"), "
        "InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]\n"
        "interface IMMDevice {\n"
        "  int Activate(ref Guid id, int clsCtx, IntPtr actParams, "
        "[MarshalAs(UnmanagedType.IUnknown)] out object iface);\n"
        "}\n"
        "[Guid(\"A95664D2-9614-4F35-A746-DE8DB63617E6\"), "
        "InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]\n"
        "interface IMMDeviceEnumerator {\n"
        "  int _1(); int GetDefaultAudioEndpoint(int dataFlow, int role, out IMMDevice dev);\n"
        "}\n"
        "[ComImport, Guid(\"BCDE0395-E52F-467C-8E3D-C4579291692E\")] class MMDeviceEnumerator {}\n"
        "public class TinselAudio {\n"
        "  public static void Set(float v, bool mute) {\n"
        "    var en = (IMMDeviceEnumerator)(new MMDeviceEnumerator());\n"
        "    IMMDevice dev; int hr = en.GetDefaultAudioEndpoint(0, 0, out dev);\n"
        "    if (hr < 0) Marshal.ThrowExceptionForHR(hr);\n"
        "    var iid = typeof(IAudioEndpointVolume).GUID; object o;\n"
        "    hr = dev.Activate(ref iid, 23, IntPtr.Zero, out o);\n"
        "    if (hr < 0) Marshal.ThrowExceptionForHR(hr);\n"
        "    var ep = (IAudioEndpointVolume)o;\n"
        "    hr = ep.SetMasterVolumeLevelScalar(v, IntPtr.Zero);\n"
        "    if (hr < 0) Marshal.ThrowExceptionForHR(hr);\n"
        "    hr = ep.SetMute(mute, IntPtr.Zero);\n"
        "    if (hr < 0) Marshal.ThrowExceptionForHR(hr);\n"
        "  }\n"
        "}\n"
        "'@\n"
        "Add-Type -TypeDefinition $code -Language CSharp\n"
        f"[TinselAudio]::Set([float]{scalar:.4f}, {mute_str})\n"
    )
    res = subprocess.run(
        [exe, "-NoProfile", "-NonInteractive", "-Command", ps],
        capture_output=True, text=True, timeout=15, creationflags=0x08000000,
    )
    if res.returncode != 0:
        raise ActionError(f"Couldn't set volume ({(res.stderr or '').strip()[:200]}).")


def default_set_brightness(level: int) -> None:
    """Set internal display brightness (0-100) on Windows via WMI."""
    if os.name != "nt":
        raise ActionError("Setting screen brightness is only implemented on Windows so far.")
    exe = shutil.which("powershell.exe") or "powershell.exe"
    ps = (
        "$m = Get-CimInstance -Namespace root/WMI -ClassName WmiMonitorBrightnessMethods "
        "-ErrorAction Stop | Select-Object -First 1; "
        f"Invoke-CimMethod -InputObject $m -MethodName WmiSetBrightness "
        f"-Arguments @{{ Timeout = 1; Brightness = {int(level)} }} | Out-Null"
    )
    res = subprocess.run(
        [exe, "-NoProfile", "-NonInteractive", "-Command", ps],
        capture_output=True, text=True, timeout=15, creationflags=0x08000000,
    )
    if res.returncode != 0:
        raise ActionError("Couldn't change screen brightness (external monitors often don't "
                          "support WMI brightness).")


def default_sleep() -> None:
    """Suspend the laptop after a short delay so the reply reaches the phone first."""
    if sys.platform == "darwin":
        threading.Thread(
            target=lambda: (time.sleep(1.5), subprocess.run(["pmset", "sleepnow"], check=False)),
            daemon=True,
        ).start()
        return
    if os.name != "nt":
        raise ActionError("Sleep is only implemented on Windows and macOS so far.")
    import ctypes

    def _suspend():
        time.sleep(1.5)
        ctypes.windll.powrprof.SetSuspendState(0, 0, 0)

    threading.Thread(target=_suspend, daemon=True).start()


def default_shutdown() -> None:
    """Shut down Windows or macOS after a short delay so the reply reaches the phone first."""
    if sys.platform == "darwin":
        threading.Thread(
            target=lambda: (
                time.sleep(1.5),
                subprocess.run(["osascript", "-e", 'tell app "System Events" to shut down'],
                               check=False),
            ),
            daemon=True,
        ).start()
        return
    if os.name != "nt":
        raise ActionError("Shutdown is only implemented on Windows and macOS so far.")

    def _poweroff():
        time.sleep(1.5)
        exe = shutil.which("shutdown.exe") or "shutdown.exe"
        subprocess.run([exe, "/s", "/t", "2"], check=False, creationflags=0x08000000)

    threading.Thread(target=_poweroff, daemon=True).start()


class _KeepAwakeWorker:
    """Holds SetThreadExecutionState on a dedicated thread (Windows state is per-thread)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._enabled = False
        self._event = threading.Event()
        self._thread: threading.Thread | None = None

    def set(self, enabled: bool) -> bool:
        if os.name != "nt":
            raise ActionError("Keep-awake is only implemented on Windows so far.")
        with self._lock:
            self._enabled = enabled
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._run, daemon=True)
                self._thread.start()
            self._event.set()
            return self._enabled

    def _run(self) -> None:
        import ctypes

        es_continuous = 0x80000000
        es_system_required = 0x00000001
        es_display_required = 0x00000002
        while True:
            self._event.wait()
            self._event.clear()
            flags = (es_continuous | es_system_required | es_display_required
                     if self._enabled else es_continuous)
            ctypes.windll.kernel32.SetThreadExecutionState(flags)


_KEEP_AWAKE = _KeepAwakeWorker()


def default_notify(title: str, message: str) -> None:
    """Show a native Windows or macOS desktop notification."""
    if sys.platform == "darwin":
        t_esc = title[:120].replace('"', '\\"')
        m_esc = message[:500].replace('"', '\\"')
        subprocess.run(["osascript", "-e",
                        f'display notification "{m_esc}" with title "{t_esc}"'],
                       check=False, timeout=10)
        return
    if os.name != "nt":
        raise ActionError("Desktop notifications are only implemented on Windows and macOS.")
    exe = shutil.which("powershell.exe") or "powershell.exe"
    t_xml = html.escape(title[:120])
    m_xml = html.escape(message[:500])
    ps = (
        "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, "
        "ContentType = WindowsRuntime] | Out-Null; "
        "[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, "
        "ContentType = WindowsRuntime] | Out-Null; "
        f"$xml = New-Object Windows.Data.Xml.Dom.XmlDocument; "
        f"$xml.LoadXml('<toast><visual><binding template=\"ToastText02\">"
        f"<text id=\"1\">{t_xml}</text><text id=\"2\">{m_xml}</text>"
        "</binding></visual></toast>'); "
        "$toast = New-Object Windows.UI.Notifications.ToastNotification $xml; "
        "[Windows.UI.Notifications.ToastNotificationManager]::"
        "CreateToastNotifier('Tinsel Connect').Show($toast)"
    )
    res = subprocess.run(
        [exe, "-NoProfile", "-NonInteractive", "-Command", ps],
        capture_output=True, text=True, timeout=15, creationflags=0x08000000,
    )
    if res.returncode != 0:
        raise ActionError(f"Couldn't show notification ({(res.stderr or '').strip()[:200]}).")


def default_system_toggle(setting: str, enabled: bool) -> str:
    """Toggle Windows or macOS Dark Mode, Do Not Disturb, Bluetooth, or Wi-Fi."""
    if sys.platform == "darwin":
        if setting == "dark_mode":
            val = "true" if enabled else "false"
            script = (f'tell app "System Events" to tell appearance preferences '
                      f'to set dark mode to {val}')
            subprocess.run(["osascript", "-e", script], check=False, timeout=10)
            return "Dark mode enabled." if enabled else "Light mode enabled."
        if setting == "wifi":
            state = "on" if enabled else "off"
            subprocess.run(["networksetup", "-setairportpower", "Wi-Fi", state],
                           check=False, timeout=10)
            return "Wi-Fi turned on." if enabled else "Wi-Fi turned off."
        if setting == "bluetooth":
            blueutil = shutil.which("blueutil") or (
                "/opt/homebrew/bin/blueutil"
                if os.path.exists("/opt/homebrew/bin/blueutil") else None
            )
            if not blueutil:
                raise ActionError(
                    "Bluetooth toggle on macOS requires 'blueutil' "
                    "(install via: brew install blueutil)."
                )
            subprocess.run([blueutil, "-p", "1" if enabled else "0"], check=False, timeout=10)
            return "Bluetooth turned on." if enabled else "Bluetooth turned off."
        raise ActionError(f"Toggling '{setting}' is not implemented on macOS yet.")
    if os.name != "nt":
        raise ActionError("System toggles are only implemented on Windows and macOS so far.")
    if setting == "dark_mode":
        import winreg

        val = 0 if enabled else 1
        key_path = r"SOFTWARE\Microsoft\Windows\CurrentVersion\Themes\Personalize"
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, key_path) as k:
            winreg.SetValueEx(k, "AppsUseLightTheme", 0, winreg.REG_DWORD, val)
            winreg.SetValueEx(k, "SystemUsesLightTheme", 0, winreg.REG_DWORD, val)
        return "Dark mode enabled." if enabled else "Light mode enabled."
    if setting == "dnd":
        import winreg

        val = 0 if enabled else 1
        key_path = r"SOFTWARE\Microsoft\Windows\CurrentVersion\Notifications\Settings"
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, key_path) as k:
            winreg.SetValueEx(k, "NOC_GLOBAL_SETTING_TOASTS_ENABLED", 0, winreg.REG_DWORD, val)
        return "Do Not Disturb turned on." if enabled else "Do Not Disturb turned off."
    if setting in {"bluetooth", "wifi"}:
        exe = shutil.which("powershell.exe") or "powershell.exe"
        state = "On" if enabled else "Off"
        radio_kind = "Bluetooth" if setting == "bluetooth" else "WiFi"
        ps = (
            "Add-Type -AssemblyName System.Runtime.WindowsRuntime; "
            "$asTask = ([System.WindowsRuntimeSystemExtensions].GetMethods() | "
            "Where-Object { $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 "
            "-and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1' })[0]; "
            "Function Await($op, $t) { $m = $asTask.MakeGenericMethod($t); "
            "$task = $m.Invoke($null, @($op)); $task.Wait(-1) | Out-Null; $task.Result }; "
            "[Windows.Devices.Radios.Radio,Windows.System.Devices,ContentType=WindowsRuntime]"
            " | Out-Null; "
            "$radios = Await ([Windows.Devices.Radios.Radio]::GetRadiosAsync()) "
            "([System.Collections.Generic.IReadOnlyList[Windows.Devices.Radios.Radio]]); "
            f"$r = $radios | Where-Object {{ $_.Kind -eq '{radio_kind}' }} | "
            "Select-Object -First 1; "
            f"if (-not $r) {{ throw 'No {radio_kind} radio found' }}; "
            f"Await ($r.SetStateAsync('{state}')) "
            "([Windows.Devices.Radios.RadioAccessStatus]) | Out-Null"
        )
        if setting == "wifi" and not enabled:
            # Delay slightly so the WebSocket result reaches the phone before Wi-Fi drops.
            def _wifi_off():
                time.sleep(1.2)
                subprocess.run([exe, "-NoProfile", "-NonInteractive", "-Command", ps],
                               check=False, creationflags=0x08000000)

            threading.Thread(target=_wifi_off, daemon=True).start()
            return "Turning Wi-Fi off."
        res = subprocess.run(
            [exe, "-NoProfile", "-NonInteractive", "-Command", ps],
            capture_output=True, text=True, timeout=15, creationflags=0x08000000,
        )
        if res.returncode != 0:
            raise ActionError(f"Couldn't toggle {radio_kind} ({(res.stderr or '').strip()[:200]}).")
        label = "Bluetooth" if setting == "bluetooth" else "Wi-Fi"
        return f"{label} turned on." if enabled else f"{label} turned off."
    raise ActionError("Unknown setting. Use 'dark_mode', 'dnd', 'bluetooth', or 'wifi'.")


def default_set_audio_output(device_name: str | None = None) -> dict:
    """List or switch Windows default audio playback device."""
    if os.name != "nt":
        raise ActionError("Audio output switching is only implemented on Windows so far.")
    exe = shutil.which("powershell.exe") or "powershell.exe"
    if not device_name:
        ps = (
            "if (Get-Command Get-AudioDevice -ErrorAction SilentlyContinue) { "
            "Get-AudioDevice -List | Where-Object { $_.Type -eq 'Playback' } | "
            "Select-Object Index, Name, Default | ConvertTo-Json -Compress "
            "} else { "
            "Get-CimInstance Win32_SoundDevice | Select-Object Name, Status | "
            "ConvertTo-Json -Compress }"
        )
        res = subprocess.run(
            [exe, "-NoProfile", "-NonInteractive", "-Command", ps],
            capture_output=True, text=True, timeout=15, creationflags=0x08000000,
        )
        try:
            data = json.loads(res.stdout or "[]")
        except ValueError:
            data = []
        if isinstance(data, dict):
            data = [data]
        names = [d.get("Name", "") for d in data if isinstance(d, dict) and d.get("Name")]
        return {"devices": names,
                "summary": ("Audio devices: " + ", ".join(names)) if names
                else "No audio playback devices found."}
    safe_q = device_name.replace("'", "''")[:100]
    ps = (
        "if (-not (Get-Command Get-AudioDevice -ErrorAction SilentlyContinue)) { "
        "Write-Error 'NO_MODULE'; exit 2 }; "
        f"$d = Get-AudioDevice -List | Where-Object {{ $_.Type -eq 'Playback' -and "
        f"$_.Name -like '*{safe_q}*' }} | Select-Object -First 1; "
        "if (-not $d) { Write-Error 'NOT_FOUND'; exit 3 }; "
        "Set-AudioDevice -Index $d.Index | Out-Null; Write-Output $d.Name"
    )
    res = subprocess.run(
        [exe, "-NoProfile", "-NonInteractive", "-Command", ps],
        capture_output=True, text=True, timeout=15, creationflags=0x08000000,
    )
    if res.returncode == 2:
        raise ActionError(
            "Switching audio output needs the free AudioDeviceCmdlets PowerShell module: "
            "run 'Install-Module -Name AudioDeviceCmdlets -Scope CurrentUser'."
        )
    if res.returncode == 3:
        raise ActionError(f"Couldn't find an audio playback device matching '{device_name}'.")
    if res.returncode != 0:
        raise ActionError(f"Couldn't switch audio output ({(res.stderr or '').strip()[:200]}).")
    chosen = (res.stdout or device_name).strip()
    return {"device": chosen, "summary": f"Switched audio output to {chosen}."}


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
                 close_window: Callable[[int], None] | None = None,
                 close_wait_s: float | None = None,
                 window_action: Callable[[int, str], None] | None = None,
                 get_clipboard_fn: Callable[[], str] | None = None,
                 set_clipboard_fn: Callable[[str], None] | None = None,
                 set_volume_fn: Callable[[int], None] | None = None,
                 set_brightness_fn: Callable[[int], None] | None = None,
                 sleep_fn: Callable[[], None] | None = None,
                 shutdown_fn: Callable[[], None] | None = None,
                 keep_awake_fn: Callable[[bool], bool] | None = None,
                 steam_games: Callable[[], list[dict]] | None = None,
                 epic_games: Callable[[], list[dict]] | None = None,
                 app_paths: Callable[[], dict[str, str]] | None = None,
                 notify_fn: Callable[[str, str], None] | None = None,
                 system_toggle_fn: Callable[[str, bool], str] | None = None,
                 set_audio_output_fn: Callable[[str | None], dict] | None = None,
                 media_status_fn: Callable[[], str | None] | None = None):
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
        self.close_wait_s = close_wait_s
        self.window_action_fn = window_action or default_window_action
        self.get_clipboard_fn = get_clipboard_fn or default_get_clipboard
        self.set_clipboard_fn = set_clipboard_fn or default_set_clipboard
        self.set_volume_fn = set_volume_fn or default_set_volume
        self.set_brightness_fn = set_brightness_fn or default_set_brightness
        self.sleep_fn = sleep_fn or default_sleep
        self.shutdown_fn = shutdown_fn or default_shutdown
        self.keep_awake_fn = keep_awake_fn or _KEEP_AWAKE.set
        self.steam_games_fn = steam_games or default_steam_games
        self.epic_games_fn = epic_games or default_epic_games
        self.app_paths_fn = app_paths or default_app_paths
        self.notify_fn = notify_fn or default_notify
        self.system_toggle_fn = system_toggle_fn or default_system_toggle
        self.set_audio_output_fn = set_audio_output_fn or default_set_audio_output
        self.media_status_fn = media_status_fn or default_media_status
        self._start_apps_cache: tuple[float, list[dict]] = (0.0, [])
        self._games_cache: tuple[float, list[dict]] = (0.0, [])
        self._app_paths_cache: tuple[float, dict[str, str]] = (0.0, {})
        self.current_project: str | None = None
        self._state_path = cfg.data_dir / "state.json"
        with contextlib.suppress(OSError, ValueError):
            self.current_project = json.loads(self._state_path.read_text()).get("project")
        if (os.name == "nt" and cfg.full_access
                and self.start_apps_fn is default_start_apps):
            threading.Thread(target=self._warm_app_caches, daemon=True).start()

    def _warm_app_caches(self) -> None:
        with contextlib.suppress(Exception):
            self._start_apps()
            self._installed_games()
            self._app_paths()

    # Names the hub may call. Anything else is refused.
    CAPABILITIES = ("open_project", "open_app", "close_app", "open_url", "find_files",
                    "list_folder", "read_file", "write_file", "move_file", "delete_file",
                    "organise_folder", "undo_organise", "run_command", "screenshot",
                    "system_info", "send_file", "receive_file", "lock_screen",
                    "media_control", "media_status", "open_spotify", "list_open_windows",
                    "window_control",
                    "get_clipboard", "set_clipboard", "set_volume", "set_brightness",
                    "sleep_device", "shutdown_device", "keep_awake", "notify", "system_toggle",
                    "set_audio_output", "install_app", "uninstall_app", "update_apps",
                    "play_video")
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
            if action in {"run_command", "run_shell", "install_app", "uninstall_app",
                          "update_apps"}:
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
        if spec.get("shortcut") or spec.get("uri") or spec.get("mac_app"):
            return key, spec, []
        for cand in spec.get("candidates", []):
            found = cand if os.path.isabs(cand) and os.path.exists(cand) else shutil.which(cand)
            if found:
                return key, spec, [found, *spec.get("args", [])]
        if spec.get("url"):
            return key, spec, []
        raise ActionError(f"{spec.get('label', app)} doesn't seem to be installed here.")

    def _find_installed_app(self, app: str) -> dict | None:
        """Full access: any installed app or game (Start Menu, Desktop, Store, Steam,
        Epic Games, App Paths registry, or PATH)."""
        wanted = app.strip().lower()
        if not wanted or any(c in wanted for c in "\\/:*?\"<>|"):
            return None
        shortcuts: dict[str, Path] = {}
        for base in self.shortcut_dirs:
            if base.is_dir():
                for pat in ("*.lnk", "*.url"):
                    for lnk in base.rglob(pat):
                        if "uninstall" not in lnk.stem.lower():
                            shortcuts.setdefault(lnk.stem.lower(), lnk)
        store = {a["name"].lower(): a for a in self._start_apps()
                 if "uninstall" not in a["name"].lower()}
        games = {g["name"].lower(): g for g in self._installed_games()}
        reg_paths = self._app_paths()
        names = list({*shortcuts, *store, *games, *reg_paths})
        match = (wanted if wanted in names else
                 next((n for n in sorted(names, key=len) if n.startswith(wanted)), None) or
                 next((n for n in sorted(names, key=len) if wanted in n), None) or
                 next(iter(difflib.get_close_matches(wanted, names, n=1, cutoff=0.72)), None))
        if match in shortcuts:
            lnk = shortcuts[match]
            return {"label": lnk.stem, "shortcut": str(lnk), "process": f"{lnk.stem}.exe"}
        if match in games:
            g = games[match]
            return {"label": g["name"], "uri": g["uri"]}
        if match in store:
            entry = store[match]
            if sys.platform == "darwin" and str(entry["appid"]).endswith(".app"):
                return {"label": entry["name"], "mac_app": entry["appid"],
                        "process": entry["name"]}
            # Store apps start through the AppsFolder shell namespace.
            return {"label": entry["name"], "shortcut": f"shell:AppsFolder\\{entry['appid']}",
                    "process": f"{entry['name'].split()[0]}.exe"}
        if match in reg_paths:
            exe_path = reg_paths[match]
            return {"label": Path(exe_path).stem, "candidates": [exe_path],
                    "process": Path(exe_path).name}
        exe = shutil.which(wanted)
        if exe:
            return {"label": Path(exe).stem, "candidates": [exe],
                    "process": Path(exe).name}
        if sys.platform == "darwin":
            # Fallback to macOS Launch Services (finds App Store, Cryptex, & iOS-on-Mac apps).
            clean = app.strip()
            try:
                res = subprocess.run(
                    ["open", "-Ra", clean],
                    capture_output=True, text=True, timeout=4,
                )
                if res.returncode == 0:
                    return {"label": clean, "mac_app": clean, "process": clean}
            except (OSError, subprocess.SubprocessError):
                pass
        return None

    def _not_installed(self, app: str) -> str:
        names = [a["name"] for a in self._start_apps()]
        names += [g["name"] for g in self._installed_games()]
        for base in self.shortcut_dirs:
            if base.is_dir():
                for pat in ("*.lnk", "*.url"):
                    names += [lnk.stem for lnk in base.rglob(pat)]
        close = difflib.get_close_matches(app, list(dict.fromkeys(names)), n=3, cutoff=0.6)
        pkg_hint = ("from the App Store or Homebrew" if sys.platform == "darwin"
                    else "for example with winget")
        hint = f" Did you mean {', '.join(close)}?" if close else (
            f" It may only exist as a website or phone app. Install it ({pkg_hint}) "
            "or open its website instead.")
        return f"I couldn't find an app called '{app}' installed on this laptop.{hint}"

    def _start_apps(self) -> list[dict]:
        stamp, apps = self._start_apps_cache
        if not apps or time.time() - stamp > 600:
            apps = self.start_apps_fn()
            self._start_apps_cache = (time.time(), apps)
        return apps

    def _installed_games(self) -> list[dict]:
        stamp, games = self._games_cache
        if not games or time.time() - stamp > 300:
            games = [*self.steam_games_fn(), *self.epic_games_fn()]
            self._games_cache = (time.time(), games)
        return games

    def _app_paths(self) -> dict[str, str]:
        stamp, paths = self._app_paths_cache
        if not paths or time.time() - stamp > 600:
            paths = self.app_paths_fn()
            self._app_paths_cache = (time.time(), paths)
        return paths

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
        if spec.get("mac_app"):
            cmd = ["open", "-a", spec["mac_app"]]
            if path:
                target = self.sandbox.resolve(path, must_exist=True)
                cmd.append(str(target))
            self.launch(cmd, None)
            where = f" with {self.sandbox.display(Path(cmd[-1]))}" if path else ""
            return {"app": label, "summary": f"Opened {label}{where}."}
        if spec.get("uri"):
            if path:
                raise ActionError(f"I can launch {label}, but not with a file argument.")
            self.open_path_fn(spec["uri"])
            return {"app": label, "uri": spec["uri"], "summary": f"Launched {label}."}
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

    def close_app(self, app: str, force: bool = False) -> dict:
        try:
            key, spec, _ = self._app_argv(app)
        except ActionError:
            if not self.cfg.full_access:
                raise
            key, spec = app.strip(), {}
        label = spec.get("label", key)
        if sys.platform == "darwin" and not force:
            esc = label.replace('"', '\\"')
            res = subprocess.run(
                ["osascript", "-e", f'tell application "{esc}" to quit'],
                capture_output=True, text=True, timeout=6,
            )
            if res.returncode == 0:
                return {"closed": 1, "summary": f"Closed {label}."}
        names = {spec["process"].lower()} if spec.get("process") else set()
        if not names and not self.cfg.full_access:
            raise ActionError(f"I don't know how to close {label}.")
        procs = self._matching_processes(app, names)
        # First choice: close its windows, as if you clicked X. This also covers web apps
        # (Snapchat, installed from Edge/Chrome) that have no process of their own.
        windows = self._matching_windows(app, {p.pid for p in procs})
        if windows and not force:
            for hwnd, _pid, _title in windows:
                self.close_window(hwnd)
            wait_s = (self.close_wait_s if self.close_wait_s is not None
                      else (1.2 if self.close_window is default_close_window else 0.0))
            still_open: list[str] = []
            if wait_s > 0:
                targets = {hwnd: title for hwnd, _pid, title in windows}
                deadline = time.monotonic() + wait_s
                while True:
                    live = {h for h, _p, _t in self.list_windows()}
                    remaining = [targets[h] for h in targets if h in live]
                    if not remaining or time.monotonic() >= deadline:
                        still_open = remaining
                        break
                    time.sleep(min(0.1, max(0.01, deadline - time.monotonic())))
            closed_count = len(windows) - len(still_open)
            if not still_open:
                n = len(windows)
                return {"closed_windows": n, "windows": [t for _, _, t in windows][:10],
                        "summary": f"Closed {label} ({n} window{'s' if n != 1 else ''})."}
            if not procs:
                return {
                    "closed_windows": closed_count,
                    "still_open": still_open[:10],
                    "windows": [t for _, _, t in windows][:10],
                    "summary": (
                        f"Asked {label} to close, but {len(still_open)} window"
                        f"{'s' if len(still_open) != 1 else ''} stayed open."
                    ),
                }
            # Windows stayed open (e.g. minimized to tray); fall through to force-closing
            # the app's own processes immediately.
        if not procs:
            return {"summary": f"{label} wasn't running."}
        import psutil

        closed = 0
        for proc in procs:
            with contextlib.suppress(psutil.Error):
                proc.terminate()
                closed += 1
        shown = sorted({(p.info.get("name") or "") for p in procs})
        return {"closed": closed, "processes": shown, "forced": bool(force or windows),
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
            try:
                if now - e.stat().st_mtime < 120:
                    continue  # probably still downloading or in use
            except OSError:
                continue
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
        limit = max(5, int(self.cfg.command_timeout_s))
        started = time.time()
        try:
            code, out = await asyncio.wait_for(_stream(argv, cwd, progress), limit)
        except TimeoutError as exc:
            raise ActionError(f"'{name}' was stopped after {limit} seconds.") from exc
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
        if sys.platform == "darwin":
            import tempfile

            from PIL import Image

            fd, tmp_jpg = tempfile.mkstemp(suffix=".jpg")
            os.close(fd)
            try:
                res = subprocess.run(
                    ["screencapture", "-x", "-t", "jpg", tmp_jpg],
                    capture_output=True, text=True, timeout=10,
                )
                p = Path(tmp_jpg)
                if res.returncode != 0 or not p.is_file() or p.stat().st_size == 0:
                    raise ActionError(
                        "Couldn't capture the Mac screen. Enable Screen Recording for "
                        "TinselConnectBeta in System Settings → Privacy & Security."
                    )
                with Image.open(p) as raw_img:
                    img = raw_img.convert("RGB")
                if img.width > self.cfg.screenshot_max_width:
                    ratio = self.cfg.screenshot_max_width / img.width
                    img = img.resize((self.cfg.screenshot_max_width, int(img.height * ratio)))
                buf = io.BytesIO()
                img.save(buf, format="JPEG", quality=80)
                data = buf.getvalue()
                name = f"screenshot-{datetime.now():%Y%m%d-%H%M%S}.jpg"
                return {"width": img.width, "height": img.height,
                        "attachments": [{"name": name, "mime": "image/jpeg",
                                         "data_b64": base64.b64encode(data).decode()}],
                        "summary": f"Here's the screen ({img.width}x{img.height})."}
            finally:
                with contextlib.suppress(OSError):
                    os.unlink(tmp_jpg)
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
    def media_status(self) -> dict:
        """Detect whether a music/media app is currently open or playing."""
        music_procs = {
            "spotify", "music", "applemusic", "itunes", "vlc", "tidal", "deezer",
            "foobar2000", "winamp", "amazonmusic", "youtubemusic", "soundcloud",
            "audacious", "clementine", "mediamonkey",
        }
        matched: str | None = None
        with contextlib.suppress(Exception):
            import psutil

            for p in psutil.process_iter(["name"]):
                raw = (p.info.get("name") or "").lower().removesuffix(".exe").replace(" ", "")
                if raw in music_procs:
                    matched = p.info.get("name") or raw
                    break
        if not matched:
            music_words = ("spotify", "apple music", "youtube music", "soundcloud",
                           "tidal", "deezer", "bandcamp", "pandora")
            for _hwnd, _pid, title in self.list_windows():
                low = title.lower()
                if any(w in low for w in music_words):
                    matched = title[:60]
                    break
        status = self.media_status_fn()
        active = bool(matched or status is not None)
        playing = (status == "playing") if status in {"playing", "paused"} else None
        return {"active": active, "playing": playing, "app": matched}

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
        prev_status = (self.media_status_fn()
                       if key == "play_pause" and self.press_key is default_press_key
                       else None)
        for _ in range(count):
            self.press_key(MEDIA_KEYS[key])
            if count > 1:
                time.sleep(0.05)
        words = {"play_pause": "Pressed play/pause", "next": "Skipped to the next track",
                 "previous": "Went back a track", "stop": "Stopped playback",
                 "volume_up": "Turned the volume up", "volume_down": "Turned the volume down",
                 "mute": "Toggled mute"}[key]
        out: dict[str, Any] = {"action": key, "times": count, "summary": f"{words}."}
        if key == "play_pause" and prev_status in {"playing", "paused"}:
            now_playing = prev_status != "playing"
            out["playing"] = now_playing
            out["summary"] = "Resumed playback." if now_playing else "Paused playback."
        elif key == "stop":
            out["playing"] = False
        return out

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
        if sys.platform == "darwin":
            locked = False
            try:
                import ctypes

                lib = ctypes.CDLL(
                    "/System/Library/PrivateFrameworks/login.framework/Versions/Current/login"
                )
                lib.SACLockScreenImmediate()
                locked = True
            except Exception:  # noqa: BLE001 - fall back to Control+Cmd+Q / display sleep
                res = subprocess.run(
                    ["osascript", "-e",
                     'tell application "System Events" to keystroke "q" '
                     'using {control down, command down}'],
                    capture_output=True, timeout=5,
                )
                locked = res.returncode == 0
            if not locked:
                subprocess.run(["pmset", "displaysleepnow"], check=False, timeout=5)
            return {"summary": "Locked the Mac."}
        if os.name != "nt":
            raise ActionError("Locking is only implemented on Windows and macOS so far.")
        import ctypes

        if not ctypes.windll.user32.LockWorkStation():
            raise ActionError("Windows refused to lock the screen.")
        return {"summary": "Locked the laptop."}

    # ---- window management ----------------------------------------------------------
    def list_open_windows(self) -> dict:
        """List visible top-level windows on the laptop."""
        wins = self.list_windows()
        items = []
        proc_names: dict[int, str] = {}
        try:
            import psutil

            for _hwnd, pid, _title in wins:
                if pid not in proc_names:
                    with contextlib.suppress(psutil.Error):
                        proc_names[pid] = psutil.Process(pid).name()
        except ImportError:
            pass
        for _hwnd, pid, title in wins[:50]:
            items.append({"title": title, "process": proc_names.get(pid, ""), "pid": pid})
        if not items:
            return {"windows": [], "summary": "No open windows found."}
        lines = [f"- {w['title']}" + (f" ({w['process']})" if w["process"] else "")
                 for w in items[:15]]
        return {"windows": items, "count": len(items),
                "summary": f"{len(items)} open window(s):\n" + "\n".join(lines)}

    def window_control(self, app: str, action: str = "focus") -> dict:
        """Focus, minimize, maximize, or restore an application's window."""
        act = action.strip().lower()
        act = {"minimise": "minimize", "maximise": "maximize", "bring_to_front": "focus",
               "show": "focus", "switch": "focus"}.get(act, act)
        if act not in {"focus", "minimize", "maximize", "restore"}:
            raise ActionError("Window action must be focus, minimize, maximize, or restore.")
        try:
            key, spec, _ = self._app_argv(app)
        except ActionError:
            if not self.cfg.full_access:
                raise
            key, spec = app.strip(), {}
        label = spec.get("label", key)
        if sys.platform == "darwin" and act == "focus":
            esc = label.replace('"', '\\"')
            res = subprocess.run(
                ["osascript", "-e", f'tell application "{esc}" to activate'],
                capture_output=True, text=True, timeout=6,
            )
            if res.returncode == 0:
                return {"action": act, "windows": [label], "summary": f"Focused {label}."}
        names = {spec["process"].lower()} if spec.get("process") else set()
        procs = self._matching_processes(app, names)
        windows = self._matching_windows(app, {p.pid for p in procs})
        if not windows:
            raise ActionError(f"I couldn't find an open window for {label}.")
        targets = windows[:1] if act == "focus" else windows
        for hwnd, _pid, _title in targets:
            self.window_action_fn(hwnd, act)
        verb = {"focus": "Focused", "minimize": "Minimized",
                "maximize": "Maximized", "restore": "Restored"}[act]
        return {"app": label, "action": act, "windows": [t for _, _, t in targets][:10],
                "summary": f"{verb} {label}."}

    # ---- clipboard ------------------------------------------------------------------
    def get_clipboard(self) -> dict:
        text = self.get_clipboard_fn()
        if not text:
            return {"text": "", "chars": 0, "summary": "The laptop clipboard is empty."}
        return {"text": text[:20_000], "chars": len(text), "truncated": len(text) > 20_000,
                "summary": f"Clipboard ({len(text)} chars): {text[:300]}"}

    def set_clipboard(self, text: str) -> dict:
        if len(text) > 100_000:
            raise ActionError("That text is too large for the clipboard.")
        self.set_clipboard_fn(text)
        return {"chars": len(text), "summary": f"Copied {len(text)} characters to the clipboard."}

    # ---- undo organise --------------------------------------------------------------
    def undo_organise(self) -> dict:
        """Undo the most recent organise_folder operation."""
        if not self.cfg.undo_dir.is_dir():
            raise ActionError("There is no folder organisation to undo.")
        logs = sorted(
            (p for p in self.cfg.undo_dir.glob("organise-*.json")
             if not p.name.endswith(".applied.json")),
            reverse=True,
        )
        if not logs:
            raise ActionError("There is no folder organisation to undo.")
        latest = logs[0]
        try:
            moves = json.loads(latest.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ActionError("Couldn't read the undo log.") from exc
        restored, skipped = 0, 0
        touched_dirs: set[Path] = set()
        for entry in reversed(moves):
            src = Path(entry["from"])
            dst = Path(entry["to"])
            if not src.exists() or dst.exists():
                skipped += 1
                continue
            try:
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(src), str(dst))
                touched_dirs.add(src.parent)
                restored += 1
            except OSError:
                skipped += 1
        for d in touched_dirs:
            with contextlib.suppress(OSError):
                if d.is_dir() and not any(d.iterdir()):
                    d.rmdir()
        with contextlib.suppress(OSError):
            latest.rename(latest.with_suffix(".applied.json"))
        extra = f" ({skipped} skipped)" if skipped else ""
        return {"restored": restored, "skipped": skipped, "undo_log": latest.name,
                "summary": f"Restored {restored} file(s){extra}."}

    # ---- power and display ----------------------------------------------------------
    def set_volume(self, level: int) -> dict:
        lvl = max(0, min(100, int(level)))
        self.set_volume_fn(lvl)
        return {"level": lvl, "summary": f"Set volume to {lvl}%."}

    def set_brightness(self, level: int) -> dict:
        lvl = max(0, min(100, int(level)))
        self.set_brightness_fn(lvl)
        return {"level": lvl, "summary": f"Set screen brightness to {lvl}%."}

    def sleep_device(self) -> dict:
        self.sleep_fn()
        return {"summary": "Putting the laptop to sleep."}

    def shutdown_device(self) -> dict:
        self.shutdown_fn()
        return {"summary": "Shutting down the laptop."}

    def keep_awake(self, enabled: bool = True) -> dict:
        state = self.keep_awake_fn(bool(enabled))
        return {"enabled": state,
                "summary": ("Keeping the laptop awake (sleep and screen lock paused)."
                            if state else "Normal sleep settings restored.")}

    # ---- phone-to-laptop upload, notifications & system toggles ----------------------
    def receive_file(self, filename: str, data_b64: str, folder: str = "Downloads",
                     overwrite: bool = False) -> dict:
        """Save a file uploaded from the user's phone into an approved folder."""
        clean_name = Path(filename or "").name.strip()
        bad_chars = '\\/:*?"<>|'
        if not clean_name or clean_name in {".", ".."} or any(c in clean_name for c in bad_chars):
            raise ActionError("Invalid filename.")
        if self.sandbox.is_denied_name(clean_name):
            raise ActionError(f"Saving '{clean_name}' is blocked by the deny list.")
        try:
            raw = base64.b64decode(data_b64, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise ActionError("Invalid base64 file data.") from exc
        if len(raw) > self.cfg.max_send_bytes:
            raise ActionError(f"That file is too large ({_human(len(raw))}).")
        dest_dir = self.sandbox.resolve(folder or "Downloads")
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest = self.sandbox.resolve(f"{(folder or 'Downloads').rstrip('/')}/{clean_name}")
        if dest.exists() and not overwrite:
            n = 1
            stem, suf = dest.stem, dest.suffix
            while dest.exists():
                dest = dest.parent / f"{stem} ({n}){suf}"
                n += 1
        dest.write_bytes(raw)
        shown = self.sandbox.display(dest)
        return {"path": shown, "name": dest.name, "size": len(raw),
                "summary": f"Saved {dest.name} to {shown} ({_human(len(raw))})."}

    def notify(self, title: str, message: str) -> dict:
        t = (title or "Tinsel Connect").strip()[:120]
        m = (message or "").strip()[:500]
        if not m:
            raise ActionError("Notification message cannot be empty.")
        self.notify_fn(t, m)
        return {"title": t, "message": m, "summary": f"Sent notification '{t}' to the laptop."}

    def system_toggle(self, setting: str, enabled: bool) -> dict:
        key = setting.strip().lower().replace(" ", "_").replace("-", "_")
        key = {"dark": "dark_mode", "darkmode": "dark_mode", "theme": "dark_mode",
               "do_not_disturb": "dnd", "focus_assist": "dnd", "quiet": "dnd",
               "bt": "bluetooth", "wi_fi": "wifi", "wireless": "wifi"}.get(key, key)
        if key not in {"dark_mode", "dnd", "bluetooth", "wifi"}:
            raise ActionError("Unknown setting. Choose dark_mode, dnd, bluetooth, or wifi.")
        summary = self.system_toggle_fn(key, bool(enabled))
        return {"setting": key, "enabled": bool(enabled), "summary": summary}

    def set_audio_output(self, device_name: str | None = None) -> dict:
        return self.set_audio_output_fn((device_name or "").strip() or None)

    def play_video(self, query: str | None = None, folder: str | None = None,
                   list_only: bool = False) -> dict:
        """Find a playable video file on the laptop and open it (or list matches)."""
        tops: list[Path] = []
        if folder:
            tops.append(self.sandbox.resolve(folder, must_exist=True))
        else:
            candidates = []
            if self.cfg.full_access:
                candidates.append(Path(self.cfg.home) / "Videos")
            for k in ("Downloads", "Desktop", "Documents"):
                if k in self.cfg.roots:
                    candidates.append(Path(self.cfg.roots[k]))
            for p in candidates:
                if p.is_dir() and p not in tops:
                    tops.append(p)
        q = " ".join((query or "").lower().split())
        if q in {"", "latest", "newest", "recent", "last", "any"}:
            tokens: list[str] = []
        else:
            tokens = [t for t in re.split(r"[^a-z0-9]+", q) if len(t) > 1]
        hits: list[tuple[int, float, int, Path]] = []
        seen: set[str] = set()
        for top in tops:
            for e in self._walk(top):
                if e.path in seen:
                    continue
                ext = e.name.rsplit(".", 1)[-1].lower() if "." in e.name else ""
                if ext not in VIDEO_EXTS:
                    continue
                low = e.name.lower()
                if tokens:
                    score = sum(1 for tok in tokens if tok in low)
                    if score == 0:
                        continue
                else:
                    score = 1
                try:
                    st = e.stat()
                except OSError:
                    continue
                seen.add(e.path)
                hits.append((score, st.st_mtime, st.st_size, Path(e.path)))
        if not hits:
            what = f" matching '{query}'" if tokens else ""
            raise ActionError(f"I couldn't find any playable videos{what} on this laptop.")
        hits.sort(key=lambda x: (x[0], x[1]), reverse=True)
        listed = [{"path": self.sandbox.display(p), "name": p.name, "size": sz}
                  for _, _, sz, p in hits[:15]]
        if list_only:
            lines = "\n".join(f"- {v['path']} ({_human(v['size'])})" for v in listed[:10])
            return {"videos": listed, "total": len(hits),
                    "summary": f"Found {len(hits)} playable video(s):\n{lines}"}
        best = hits[0][3]
        self.open_path_fn(str(best))
        shown = self.sandbox.display(best)
        return {"playing": shown, "name": best.name, "videos": listed[:5],
                "summary": f"Playing {best.name} ({shown})."}

    async def uninstall_app(self, app: str,
                            progress: Callable[[str], Any] | None = None) -> dict:
        """Uninstall an app via winget."""
        if os.name != "nt":
            raise ActionError("Uninstalling apps via winget is only implemented on Windows.")
        query = " ".join((app or "").split())
        if not query or len(query) > 100 or any(c in query for c in "&|;<>`\n\r"):
            raise ActionError("Invalid app name.")
        winget = shutil.which("winget") or shutil.which("winget.exe")
        if not winget:
            raise ActionError("winget isn't installed on this laptop.")
        flags = ["--accept-source-agreements", "--disable-interactivity"]
        started = time.time()
        try:
            code, out = await asyncio.wait_for(
                _stream([winget, "uninstall", "--name", query, *flags],
                        Path(self.cfg.home), progress), 600)
        except TimeoutError as exc:
            raise ActionError(f"Uninstalling {query} timed out after 10 minutes.") from exc
        if code != 0:
            try:
                code, out = await asyncio.wait_for(
                    _stream([winget, "uninstall", query, *flags],
                            Path(self.cfg.home), progress), 600)
            except TimeoutError as exc:
                raise ActionError(f"Uninstalling {query} timed out after 10 minutes.") from exc
        self._start_apps_cache = (0.0, [])
        self._app_paths_cache = (0.0, {})
        tail = "\n".join(out)[-3000:]
        last = next((x for x in reversed(out) if x.strip()), "(no output)")
        result = {"app": query, "exit_code": code, "seconds": round(time.time() - started, 1),
                  "output_tail": tail,
                  "summary": (f"Uninstalled {query}." if code == 0
                              else f"Couldn't uninstall {query} (exit code {code}): {last[:250]}")}
        if code != 0:
            raise ActionResultError(result["summary"], result)
        return result

    async def update_apps(self, app: str | None = None,
                          progress: Callable[[str], Any] | None = None) -> dict:
        """Update one app or all installed apps via winget upgrade."""
        if os.name != "nt":
            raise ActionError("Updating apps via winget is only implemented on Windows.")
        winget = shutil.which("winget") or shutil.which("winget.exe")
        if not winget:
            raise ActionError("winget isn't installed on this laptop.")
        query = " ".join((app or "").split())
        if query and (len(query) > 100 or any(c in query for c in "&|;<>`\n\r")):
            raise ActionError("Invalid app name.")
        flags = ["--accept-source-agreements", "--accept-package-agreements",
                 "--disable-interactivity"]
        args = (["upgrade", "--name", query, *flags] if query
                else ["upgrade", "--all", *flags])
        started = time.time()
        try:
            code, out = await asyncio.wait_for(
                _stream([winget, *args], Path(self.cfg.home), progress), 900)
        except TimeoutError as exc:
            raise ActionError("Updating apps timed out after 15 minutes.") from exc
        tail = "\n".join(out)[-3000:]
        last = next((x for x in reversed(out) if x.strip()), "(no output)")
        label = query or "apps"
        result = {"app": query or "all", "exit_code": code,
                  "seconds": round(time.time() - started, 1), "output_tail": tail,
                  "summary": (f"Updated {label}." if code == 0
                              else f"Update finished with exit code {code}: {last[:250]}")}
        if code != 0:
            raise ActionResultError(result["summary"], result)
        return result

    async def install_app(self, app: str,
                          progress: Callable[[str], Any] | None = None) -> dict:
        """Install an app via winget with agreements auto-accepted (no interactive hang)."""
        if os.name != "nt":
            raise ActionError("Installing apps via winget is only implemented on Windows.")
        query = " ".join((app or "").split())
        if not query or len(query) > 100 or any(c in query for c in "&|;<>`\n\r"):
            raise ActionError("Invalid app name.")
        winget = shutil.which("winget") or shutil.which("winget.exe")
        if not winget:
            raise ActionError("winget isn't installed on this laptop.")
        flags = ["--accept-source-agreements", "--accept-package-agreements",
                 "--disable-interactivity"]
        started = time.time()

        async def _run_winget(args: list[str]) -> tuple[int, list[str]]:
            try:
                return await asyncio.wait_for(
                    _stream([winget, "install", *args, *flags], Path(self.cfg.home), progress),
                    600,
                )
            except TimeoutError as exc:
                raise ActionError(f"Installing {query} timed out after 10 minutes.") from exc

        # Prefer the winget source first to avoid ambiguity with msstore duplicates.
        code, out = await _run_winget(["--name", query, "--source", "winget"])
        if code != 0:
            code, out = await _run_winget([query, "--source", "winget"])
        if code != 0 and any("Multiple packages found" in line for line in out):
            picked = _pick_winget_match(out)
            if picked:
                pkg_id, src = picked
                code, out = await _run_winget(["--id", pkg_id, "--exact", "--source", src])
        if code != 0:
            # Final fallback: try Microsoft Store source (for Store-only apps).
            code2, out2 = await _run_winget(["--name", query, "--source", "msstore"])
            if code2 == 0:
                code, out = code2, out2
        tail = "\n".join(out)[-3000:]
        last = next((x for x in reversed(out) if x.strip()), "(no output)")
        # Clear discovery caches so open_app finds the newly installed app immediately.
        self._start_apps_cache = (0.0, [])
        self._app_paths_cache = (0.0, {})
        result = {"app": query, "exit_code": code, "seconds": round(time.time() - started, 1),
                  "output_tail": tail,
                  "summary": (f"Installed {query}." if code == 0
                              else f"Couldn't install {query} (exit code {code}): {last[:250]}")}
        if code != 0:
            raise ActionResultError(result["summary"], result)
        return result


class ActionResultError(ActionError):
    """A failure that still has useful output (e.g. failing tests)."""

    def __init__(self, message: str, output: dict):
        super().__init__(message)
        self.output = output


def _pick_winget_match(lines: list[str]) -> tuple[str, str] | None:
    """Pick the first (id, source) from a winget 'Multiple packages found' table."""
    after_sep = False
    for line in lines:
        s = line.strip()
        if s.startswith("---"):
            after_sep = True
            continue
        if after_sep and s and not s.startswith("Specify"):
            parts = s.split()
            if len(parts) >= 3 and parts[-1] in {"winget", "msstore"}:
                return parts[-2], parts[-1]
    return None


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

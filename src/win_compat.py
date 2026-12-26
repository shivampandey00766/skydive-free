"""Windows & cua-driver 0.22+ compatibility helpers for Antigravity Skydive.

Fixes every real-world failure observed across coding agents:
1. Auto-resolves `window_id` (HWND) for `get_window_state`, `click`, `type`, `press_key`, `hotkey`.
2. Auto-resolves foreground `pid` when `skydive_hotkey` is called without `pid`.
3. Resolves common Windows app aliases (`chrome`, `brave`, `edge`, `notepad`, `code`, etc.)
   and launches them quickly without blocking 25s inside `cua-driver`.
4. Detects Chromium/Electron surfaces where background PostMessage clicks silently drop
   while returning `ok: true, effect: "unverifiable"`, enabling clean foreground escalation.
5. Normalizes `cua-driver 0.22+` CDP `target_id`/`tab_id` lookup for browser tools.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

CHROMIUM_ELECTRON_EXES = {
    "chrome.exe",
    "brave.exe",
    "msedge.exe",
    "opera.exe",
    "vivaldi.exe",
    "arc.exe",
    "chromium.exe",
    "code.exe",
    "cursor.exe",
    "discord.exe",
    "slack.exe",
    "freebuff.exe",
    "antigravity.exe",
    "electron.exe",
}

_APP_CANDIDATES: dict[str, list[str]] = {
    "chrome": [
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe",
    ],
    "google chrome": [
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe",
    ],
    "brave": [
        r"C:\Program Files\BraveSoftware\Brave-Browser\Application\brave.exe",
        r"C:\Program Files (x86)\BraveSoftware\Brave-Browser\Application\brave.exe",
        r"%LOCALAPPDATA%\BraveSoftware\Brave-Browser\Application\brave.exe",
    ],
    "edge": [
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    ],
    "msedge": [
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    ],
    "microsoft edge": [
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    ],
    "firefox": [
        r"C:\Program Files\Mozilla Firefox\firefox.exe",
        r"C:\Program Files (x86)\Mozilla Firefox\firefox.exe",
    ],
    "notepad": [r"C:\Windows\System32\notepad.exe"],
    "calc": [r"C:\Windows\System32\calc.exe"],
    "calculator": [r"C:\Windows\System32\calc.exe"],
    "explorer": [r"C:\Windows\explorer.exe"],
    "cmd": [r"C:\Windows\System32\cmd.exe"],
    "powershell": [r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe"],
    "paint": [r"C:\Windows\System32\mspaint.exe"],
    "code": [r"%LOCALAPPDATA%\Programs\Microsoft VS Code\Code.exe"],
    "vscode": [r"%LOCALAPPDATA%\Programs\Microsoft VS Code\Code.exe"],
    "terminal": [r"%LOCALAPPDATA%\Microsoft\WindowsApps\wt.exe"],
    "wt": [r"%LOCALAPPDATA%\Microsoft\WindowsApps\wt.exe"],
}


def get_process_exe_name(pid: int) -> str:
    """Return lowercase executable basename for a PID (best-effort)."""
    if not pid or pid <= 0:
        return ""
    try:
        import ctypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        kernel32 = ctypes.windll.kernel32
        h = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not h:
            return ""
        try:
            buf = ctypes.create_unicode_buffer(1024)
            size = ctypes.c_uint32(1024)
            if kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
                return Path(buf.value).name.lower()
        finally:
            kernel32.CloseHandle(h)
    except Exception:
        return ""
    return ""


def is_chromium_or_electron(pid: int) -> bool:
    return get_process_exe_name(pid) in CHROMIUM_ELECTRON_EXES


def resolve_foreground_pid() -> int | None:
    try:
        import win32gui
        import win32process

        hwnd = win32gui.GetForegroundWindow()
        if hwnd:
            _, pid = win32process.GetWindowThreadProcessId(hwnd)
            return int(pid) if pid else None
    except Exception:
        pass
    return None


def resolve_window_id(pid: int) -> int | None:
    """Find the largest visible top-level HWND (window_id) owned by `pid`."""
    if not pid or pid <= 0:
        return None
    try:
        import win32gui
        import win32process

        candidates: list[tuple[int, int]] = []

        def cb(hwnd: int, _extra: Any) -> bool:
            if not win32gui.IsWindowVisible(hwnd):
                return True
            try:
                _, wpid = win32process.GetWindowThreadProcessId(hwnd)
            except Exception:
                return True
            if int(wpid) != int(pid):
                return True
            title = win32gui.GetWindowText(hwnd).strip()
            if not title:
                return True
            l, t, r, b = win32gui.GetWindowRect(hwnd)
            area = max(0, r - l) * max(0, b - t)
            if area > 0:
                candidates.append((area, int(hwnd)))
            return True

        win32gui.EnumWindows(cb, None)
        if candidates:
            candidates.sort(reverse=True)
            return candidates[0][1]
    except Exception:
        pass
    return None


def is_bg_unavailable(res: dict[str, Any]) -> bool:
    if res.get("ok"):
        return False
    return "background_unavailable" in json.dumps(res).lower()


def is_unverifiable_bg_effect(res: dict[str, Any]) -> bool:
    """True when cua-driver reported ok=true on a background event with unverifiable effect."""
    if not res.get("ok"):
        return False
    data = res.get("data")
    if not isinstance(data, dict):
        return False
    delivery = data.get("delivery") or {}
    mode = str(delivery.get("mode", "")).lower() if isinstance(delivery, dict) else ""
    effect = str(data.get("effect", "")).lower()
    return mode == "background" and effect == "unverifiable"


def resolve_app_path(name: str = "", path: str = "") -> str | None:
    """Resolve user-friendly app names (like 'chrome', 'brave', 'notepad') to full exe path."""
    if path:
        expanded = os.path.expandvars(path)
        if Path(expanded).exists():
            return str(Path(expanded))
    if not name:
        return None
    raw = name.strip()
    low = raw.lower().removesuffix(".exe")
    for cand in _APP_CANDIDATES.get(low, []):
        expanded = os.path.expandvars(cand)
        if Path(expanded).exists():
            return str(Path(expanded))
    found = shutil.which(raw) or shutil.which(f"{raw}.exe")
    if found:
        return found
    return None


def list_visible_windows_for_exe(exe_name: str) -> list[dict[str, Any]]:
    target = exe_name.lower()
    out: list[dict[str, Any]] = []
    try:
        import win32gui
        import win32process

        def cb(hwnd: int, _extra: Any) -> bool:
            if not win32gui.IsWindowVisible(hwnd):
                return True
            title = win32gui.GetWindowText(hwnd).strip()
            if not title:
                return True
            try:
                _, wpid = win32process.GetWindowThreadProcessId(hwnd)
            except Exception:
                return True
            if get_process_exe_name(int(wpid)) != target:
                return True
            l, t, r, b = win32gui.GetWindowRect(hwnd)
            if (r - l) < 60 or (b - t) < 40:
                return True
            out.append(
                {
                    "window_id": int(hwnd),
                    "pid": int(wpid),
                    "title": title,
                    "bounds": {"left": l, "top": t, "width": r - l, "height": b - t},
                }
            )
            return True

        win32gui.EnumWindows(cb, None)
    except Exception:
        pass
    return out


def launch_app_fast(
    exe_path: str,
    additional_arguments: list[str] | None = None,
    urls: list[str] | None = None,
    wait_sec: float = 3.5,
) -> dict[str, Any]:
    """Launch a Windows executable cleanly without stalling 25s inside cua-driver."""
    t0 = time.perf_counter()
    exe_name = Path(exe_path).name.lower()
    before_wins = {w["window_id"] for w in list_visible_windows_for_exe(exe_name)}

    cmd = [exe_path]
    if additional_arguments:
        cmd.extend(additional_arguments)
    if urls:
        cmd.extend(urls)

    try:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "DETACHED_PROCESS", 0)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
            close_fds=True,
        )
    except OSError as exc:
        return {"ok": False, "error": f"Failed to launch {exe_path}: {exc}"}

    deadline = time.monotonic() + wait_sec
    wins: list[dict[str, Any]] = []
    new_wins: list[dict[str, Any]] = []
    while time.monotonic() < deadline:
        wins = list_visible_windows_for_exe(exe_name)
        new_wins = [w for w in wins if w["window_id"] not in before_wins]
        if new_wins:
            break
        time.sleep(0.15)

    chosen = new_wins[0] if new_wins else (wins[0] if wins else None)
    title = chosen["title"] if chosen else ""
    note = ""
    if exe_name == "chrome.exe" and "who's using chrome" in title.lower():
        note = (
            "Chrome opened the profile picker ('Who's using Chrome?'). "
            "Use skydive_capture_fast/smart to locate a profile card and click it with skydive_click "
            "(auto-escalates to foreground), then confirm the window title changed."
        )
    return {
        "ok": True,
        "pid": chosen["pid"] if chosen else int(proc.pid),
        "window_id": chosen["window_id"] if chosen else None,
        "title": title,
        "path": exe_path,
        "windows": new_wins or wins,
        "latency_ms": round((time.perf_counter() - t0) * 1000.0, 1),
        "transport": "win32_launch",
        **({"hint": note} if note else {}),
    }


def get_window_title(hwnd: int | None) -> str:
    if not hwnd:
        return ""
    try:
        import win32gui

        return win32gui.GetWindowText(int(hwnd)).strip()
    except Exception:
        return ""


def detect_obstacle(title: str, exe_name: str = "") -> dict[str, str] | None:
    """Detect common real-world UI blockers so any connected AI recovers immediately."""
    t = (title or "").lower()
    e = (exe_name or "").lower()
    if "who's using chrome" in t or ("chrome" in e and "profile" in t and "picker" in t):
        return {
            "type": "chrome_profile_picker",
            "hint": "Click any profile card in the Chrome profile picker (auto-escalates to foreground), wait ~1s, and verify the window title changed before continuing.",
        }
    if "restore pages" in t:
        return {
            "type": "restore_pages_popup",
            "hint": "Close the 'Restore pages?' popup (Esc or click X) and continue the task.",
        }
    if any(k in t for k in ("permission", "allow", "consent", "cookie")):
        return {
            "type": "prompt_or_dialog",
            "hint": "Inspect the visible prompt via skydive_capture_fast/smart and dismiss or accept appropriately unless it involves sensitive account security.",
        }
    if any(k in t for k in ("save as", "open file", "select folder", "choose file")):
        return {
            "type": "file_dialog",
            "hint": "Use skydive_inspect_window on this dialog's pid/window_id to interact with the filename box and button.",
        }
    return None


def _quick_region_sig(hwnd: int | None) -> int | None:
    """Tiny ~1ms perceptual signature of a window's pixels to detect whether an action actually worked."""
    if not hwnd:
        return None
    try:
        import mss
        import numpy as np
        import win32gui

        l, t, r, b = win32gui.GetWindowRect(int(hwnd))
        w, h = r - l, b - t
        if w < 40 or h < 40:
            return None
        mon = {"left": max(0, l), "top": max(0, t), "width": min(1920, w), "height": min(1080, h)}
        with mss.mss() as sct:
            raw = sct.grab(mon)
        arr = np.frombuffer(raw.bgra, dtype=np.uint8).reshape((raw.height, raw.width, 4))[::16, ::16, :3]
        return int(np.sum(arr.astype(np.uint32)))
    except Exception:
        return None


def wait_brief_change(
    hwnd: int | None,
    before_title: str,
    before_sig: int | None,
    wait_ms: int = 320,
) -> tuple[bool, bool, str]:
    """Check if window title or pixels changed shortly after an input event."""
    deadline = time.monotonic() + max(0.08, wait_ms / 1000.0)
    after_title = before_title
    title_changed = False
    screen_changed = False
    while time.monotonic() < deadline:
        after_title = get_window_title(hwnd)
        if after_title and after_title != before_title:
            title_changed = True
            screen_changed = True
            break
        time.sleep(0.08)
    if not screen_changed and before_sig is not None:
        after_sig = _quick_region_sig(hwnd)
        if after_sig is not None:
            # Tiny threshold handles blinking cursor noise
            screen_changed = abs(after_sig - before_sig) > 1500
    return title_changed, screen_changed, after_title


def extract_browser_ids(state_res: dict[str, Any]) -> tuple[str | None, str | None]:
    """Pull `(target_id, tab_id)` out of a `get_browser_state` response."""
    def _walk(obj: Any) -> tuple[str | None, str | None]:
        if isinstance(obj, dict):
            tid = obj.get("target_id")
            tab = obj.get("tab_id")
            if tid and tab:
                return str(tid), str(tab)
            for v in obj.values():
                r = _walk(v)
                if r[0] and r[1]:
                    return r
        elif isinstance(obj, list):
            for item in obj:
                r = _walk(item)
                if r[0] and r[1]:
                    return r
        return None, None

    return _walk(state_res)

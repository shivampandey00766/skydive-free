"""Hard privacy shield & UIA password-field guard for Antigravity Skydive (Phase 1).

Capabilities:
1. Editable JSON rules (`config/privacy_rules.json`) for denied processes & title regexes.
2. Fast Win32 visible-window inspection (<1 ms) + automatic black-box redaction on captured
   frames (`redact_bgra_frame` / `redact_png_file`) BEFORE bytes ever leave the machine.
3. Focused-element password detection (`is_password_field_focused`) via Windows UIA COM
   (`comtypes`) with graceful fallback when unavailable, plus denied-app typing blocks.
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import json
import re
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import cv2
import numpy as np

PROJECT_ROOT = Path(__file__).resolve().parent.parent
RULES_FILE = PROJECT_ROOT / "config" / "privacy_rules.json"

PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
DWMWA_CLOAKED = 14

kernel32 = ctypes.windll.kernel32
user32 = ctypes.windll.user32
dwmapi = ctypes.windll.dwmapi

kernel32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
kernel32.OpenProcess.restype = wt.HANDLE
kernel32.QueryFullProcessImageNameW.argtypes = [wt.HANDLE, wt.DWORD, wt.LPWSTR, ctypes.POINTER(wt.DWORD)]
kernel32.QueryFullProcessImageNameW.restype = wt.BOOL
kernel32.CloseHandle.argtypes = [wt.HANDLE]
dwmapi.DwmGetWindowAttribute.argtypes = [wt.HWND, wt.DWORD, ctypes.c_void_p, wt.DWORD]
dwmapi.DwmGetWindowAttribute.restype = ctypes.c_long

_rules_lock = threading.Lock()
_cached_rules: dict[str, Any] | None = None
_cached_mtime: float = -1.0
_compiled_patterns: list[re.Pattern[str]] = []


@dataclass(frozen=True)
class PrivacyMatch:
    blocked: bool
    reason: str
    pid: int = 0
    hwnd: int = 0
    process: str = ""
    title: str = ""
    bounds: tuple[int, int, int, int] = (0, 0, 0, 0)  # left, top, right, bottom


def default_rules() -> dict[str, Any]:
    return {
        "enabled": True,
        "redact_captures": True,
        "block_typing_in_denied_apps": True,
        "block_password_fields": True,
        "deny_processes": [],
        "deny_title_patterns": [],
        "redact_label": "PRIVACY SHIELD",
    }


def load_rules(force: bool = False) -> tuple[dict[str, Any], list[re.Pattern[str]]]:
    global _cached_rules, _cached_mtime, _compiled_patterns
    try:
        mtime = RULES_FILE.stat().st_mtime
    except OSError:
        return default_rules(), []
    with _rules_lock:
        if not force and _cached_rules is not None and mtime == _cached_mtime:
            return _cached_rules, _compiled_patterns
        try:
            raw = json.loads(RULES_FILE.read_text(encoding="utf-8"))
            rules = {**default_rules(), **(raw if isinstance(raw, dict) else {})}
        except (OSError, json.JSONDecodeError):
            rules = default_rules()
        pats: list[re.Pattern[str]] = []
        for p in rules.get("deny_title_patterns", []):
            try:
                pats.append(re.compile(str(p), re.I))
            except re.error:
                continue
        _cached_rules = rules
        _cached_mtime = mtime
        _compiled_patterns = pats
        return rules, pats


def get_process_name(pid: int) -> str:
    if pid <= 0:
        return ""
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(512)
        size = wt.DWORD(512)
        if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
            return Path(buf.value).name.lower()
        return ""
    finally:
        kernel32.CloseHandle(handle)


def _is_cloaked(hwnd: int) -> bool:
    cloaked = wt.DWORD(0)
    res = dwmapi.DwmGetWindowAttribute(hwnd, DWMWA_CLOAKED, ctypes.byref(cloaked), ctypes.sizeof(cloaked))
    return res == 0 and cloaked.value != 0


def match_window(process_name: str, title: str, rules: dict[str, Any] | None = None, patterns: list[re.Pattern[str]] | None = None) -> tuple[bool, str]:
    """Pure matching helper (easy to unit-test without mocking Win32)."""
    if rules is None or patterns is None:
        rules, patterns = load_rules()
    if not rules.get("enabled", True):
        return False, ""
    proc_l = (process_name or "").strip().lower()
    deny_procs = {str(p).strip().lower() for p in rules.get("deny_processes", [])}
    if proc_l and proc_l in deny_procs:
        return True, f"denied process: {proc_l}"
    title_s = title or ""
    for pat in patterns:
        if pat.search(title_s):
            return True, f"denied title pattern: {pat.pattern}"
    return False, ""


def find_denied_windows(monitor_bounds: tuple[int, int, int, int] | None = None) -> list[PrivacyMatch]:
    """Return visible non-cloaked top-level windows matching privacy deny-list."""
    rules, patterns = load_rules()
    if not rules.get("enabled", True):
        return []

    import win32gui
    import win32process

    matches: list[PrivacyMatch] = []

    def cb(hwnd: int, _extra: Any) -> bool:
        if not win32gui.IsWindowVisible(hwnd) or win32gui.IsIconic(hwnd):
            return True
        if _is_cloaked(hwnd):
            return True
        title = win32gui.GetWindowText(hwnd).strip()
        try:
            left, top, right, bottom = win32gui.GetWindowRect(hwnd)
        except Exception:
            return True
        if (right - left) < 24 or (bottom - top) < 24:
            return True
        if monitor_bounds is not None:
            ml, mt, mr, mb = monitor_bounds
            if right <= ml or left >= mr or bottom <= mt or top >= mb:
                return True
        try:
            _, pid = win32process.GetWindowThreadProcessId(hwnd)
        except Exception:
            pid = 0
        proc = get_process_name(pid)
        blocked, reason = match_window(proc, title, rules, patterns)
        if blocked:
            matches.append(
                PrivacyMatch(
                    blocked=True,
                    reason=reason,
                    pid=int(pid),
                    hwnd=int(hwnd),
                    process=proc,
                    title=title,
                    bounds=(int(left), int(top), int(right), int(bottom)),
                )
            )
        return True

    try:
        win32gui.EnumWindows(cb, None)
    except Exception:
        pass
    return matches


def check_target_pid_privacy(pid: int) -> PrivacyMatch:
    """Check whether a target pid is denied for typing / automation."""
    rules, patterns = load_rules()
    if not rules.get("enabled", True) or not rules.get("block_typing_in_denied_apps", True):
        return PrivacyMatch(blocked=False, reason="", pid=pid)
    proc = get_process_name(pid)
    blocked, reason = match_window(proc, "", rules, patterns)
    if blocked:
        return PrivacyMatch(blocked=True, reason=reason, pid=pid, process=proc)
    import win32gui
    import win32process

    found: list[PrivacyMatch] = []

    def cb(hwnd: int, _extra: Any) -> bool:
        try:
            _, wpid = win32process.GetWindowThreadProcessId(hwnd)
        except Exception:
            return True
        if wpid != pid or not win32gui.IsWindowVisible(hwnd):
            return True
        title = win32gui.GetWindowText(hwnd).strip()
        b, r = match_window(proc, title, rules, patterns)
        if b:
            found.append(PrivacyMatch(blocked=True, reason=r, pid=pid, hwnd=int(hwnd), process=proc, title=title))
            return False
        return True

    try:
        win32gui.EnumWindows(cb, None)
    except Exception:
        pass
    return found[0] if found else PrivacyMatch(blocked=False, reason="", pid=pid, process=proc)


def is_password_field_focused() -> tuple[bool, str]:
    """Detect focused password input via Windows UIA (`CurrentIsPassword`) in <5 ms."""
    rules, _ = load_rules()
    if not rules.get("enabled", True) or not rules.get("block_password_fields", True):
        return False, ""
    try:
        import comtypes
        import comtypes.client

        comtypes.CoInitialize()
        try:
            # Generate/cache UIAutomationClient wrapper on first call
            uia_mod = comtypes.client.GetModule("UIAutomationCore.dll")
            uia = comtypes.client.CreateObject(
                uia_mod.CUIAutomation, interface=uia_mod.IUIAutomation
            )
            elem = uia.GetFocusedElement()
            if elem and bool(elem.CurrentIsPassword):
                name = str(elem.CurrentName or "password input")
                return True, f"Focused element is a password field ({name})"
        finally:
            try:
                comtypes.CoUninitialize()
            except Exception:
                pass
    except Exception:
        return False, ""
    return False, ""


def redact_bgr_frame(
    frame_bgr: np.ndarray,
    monitor_left: int = 0,
    monitor_top: int = 0,
    extra_rects: list[tuple[int, int, int, int, str]] | None = None,
) -> tuple[np.ndarray, int]:
    """Black out denied-window rectangles in-place on a BGR numpy frame.

    Returns (redacted_frame, redacted_region_count).
    """
    rules, _ = load_rules()
    h, w = frame_bgr.shape[:2]
    rects: list[tuple[int, int, int, int, str]] = list(extra_rects or [])

    if rules.get("enabled", True) and rules.get("redact_captures", True):
        mon_bounds = (monitor_left, monitor_top, monitor_left + w, monitor_top + h)
        label = str(rules.get("redact_label", "PRIVACY SHIELD"))
        for m in find_denied_windows(monitor_bounds=mon_bounds):
            l, t, r, b = m.bounds
            rects.append((l - monitor_left, t - monitor_top, r - monitor_left, b - monitor_top, f"{label} ({m.process or 'blocked'})"))

    if not rects:
        return frame_bgr, 0

    out = frame_bgr.copy()
    count = 0
    for x0, y0, x1, y1, lbl in rects:
        cx0 = max(0, min(w, int(x0)))
        cy0 = max(0, min(h, int(y0)))
        cx1 = max(0, min(w, int(x1)))
        cy1 = max(0, min(h, int(y1)))
        if cx1 - cx0 < 12 or cy1 - cy0 < 12:
            continue
        # Solid obsidian blackout box + subtle border + clear shield label
        cv2.rectangle(out, (cx0, cy0), (cx1, cy1), (18, 19, 23), thickness=-1)
        cv2.rectangle(out, (cx0 + 1, cy0 + 1), (cx1 - 1, cy1 - 1), (66, 133, 244), thickness=2)
        if (cx1 - cx0) >= 140 and (cy1 - cy0) >= 44:
            tx = cx0 + 16
            ty = cy0 + min(34, (cy1 - cy0) // 2 + 6)
            cv2.putText(out, lbl[:42], (tx, ty), cv2.FONT_HERSHEY_SIMPLEX, 0.58, (235, 238, 245), 1, cv2.LINE_AA)
        count += 1
    return out, count


def check_text_or_field_privacy(pid: int, check_focused_uia: bool = True) -> tuple[bool, str]:
    """Unified pre-type privacy check (denied app/title + UIA IsPassword)."""
    win_match = check_target_pid_privacy(pid)
    if win_match.blocked:
        return True, f"Typing blocked by Privacy Shield ({win_match.reason}). Hand control to the user."
    if check_focused_uia:
        pw_blocked, pw_reason = is_password_field_focused()
        if pw_blocked:
            return True, f"Typing blocked: {pw_reason}. Hand control to the user."
    return False, ""


def save_rules(updates: dict[str, Any]) -> dict[str, Any]:
    rules, _ = load_rules(force=True)
    merged = {**rules, **updates}
    RULES_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = RULES_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(merged, indent=2) + "\n", encoding="utf-8")
    tmp.replace(RULES_FILE)
    load_rules(force=True)
    return merged


def privacy_status() -> dict[str, Any]:
    rules, _ = load_rules()
    active_denied = find_denied_windows()
    return {
        "enabled": bool(rules.get("enabled", True)),
        "redact_captures": bool(rules.get("redact_captures", True)),
        "block_typing_in_denied_apps": bool(rules.get("block_typing_in_denied_apps", True)),
        "block_password_fields": bool(rules.get("block_password_fields", True)),
        "deny_processes": rules.get("deny_processes", []),
        "deny_title_pattern_count": len(rules.get("deny_title_patterns", [])),
        "currently_denied_windows": [
            {"pid": m.pid, "process": m.process, "title": m.title, "reason": m.reason}
            for m in active_denied
        ],
        "rules_file": str(RULES_FILE),
        "checked_at": time.time(),
    }

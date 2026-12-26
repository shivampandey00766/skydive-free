"""Antigravity Skydive MCP server v2 — persistent cua-driver + sub-ms HUD IPC + batch tools.

Speed upgrades over v1:
- Persistent `cua-driver mcp` session (~5 ms warm calls vs cold subprocess spawn).
- Loopback TCP JSON-lines push to overlay/hud.py (<0.5 ms vs 150 ms disk polling).
- Reused thread-local mss capture + OpenCV fast JPEG encoding (`skydive_capture_fast`).
- Single-round-trip `skydive_batch`, `skydive_annotate_batch`, and `skydive_action_and_capture`.
- Non-blocking background audit log + in-memory cached safety gate.
"""

from __future__ import annotations

import base64
import json
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Literal

import cv2
import mss
import mss.tools
import numpy as np
from mcp.server.fastmcp import FastMCP

# Ensure sibling imports work when invoked as a script via MCP stdio
ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.cua_client import CUA_DRIVER_EXE, get_cua_client
from src.desktop_sandbox import get_bg_orchestrator, get_pip_capturer
from src.local_triage import (
    find_template_on_screen,
    wait_for_region_change,
    wait_for_region_stable,
)
from src.monitors import list_monitors_dict
from src.macro_compiler import (
    compile_macro,
    delete_macro,
    get_heal_history,
    list_macros,
    load_recent_audit_steps,
    replay_macro,
    rollback_macro,
)
from src.privacy import (
    check_target_pid_privacy,
    check_text_or_field_privacy,
    privacy_status,
    redact_bgr_frame,
    save_rules,
)
from src.recorder import get_recorder
from src.router import smart_act
from src.safety import (
    LOGS_DIR,
    capture_foreground_hwnd,
    check_fence,
    check_hotkey_safety,
    check_text_safety,
    clear_overlay,
    ensure_can_act,
    get_hud_client,
    get_run_epoch,
    log_action,
    mark_agent_input,
    push_cursor,
    push_ripple,
    read_overlay,
    read_state,
    restore_foreground_hwnd,
    update_overlay,
    write_state,
)
from src.step_verify import verify_post_condition, wait_for_window_title
from src.tutor import get_tutor
from src.vision_diff import get_vision_gate
from src.win_compat import (
    _quick_region_sig,
    detect_obstacle,
    extract_browser_ids,
    get_process_exe_name,
    get_window_title,
    is_bg_unavailable,
    is_chromium_or_electron,
    is_unverifiable_bg_effect,
    launch_app_fast,
    resolve_app_path,
    resolve_foreground_pid,
    resolve_window_id,
    wait_brief_change,
)

INBOX_FILE = LOGS_DIR / "inbox.jsonl"

AUTONOMOUS_PLAYBOOK = (
    "You control a real Windows PC through Antigravity Skydive. Operate like an autonomous, observant human:\n"
    "1. Check `skydive_status` first. Respect `paused`/`STOP` (only ask before resuming if stopped by user).\n"
    "2. Plan multi-step goals as a short checklist and finish EVERY step before reporting done.\n"
    "3. Handle routine obstacles WITHOUT asking the user: Chrome/Edge profile pickers ('Who's using Chrome?'), "
    "'Restore pages?' popups, cookie banners, 'Got it' tooltips, unfocused windows, or file dialogs. "
    "See them via `skydive_capture_fast`/`smart`, click through them, verify `title_changed`/`screen_changed`, and continue.\n"
    "4. NEVER trust `ok: true` blindly! Check `screen_changed`, `title_changed`, `obstacle`, and `next_hint` "
    "returned by every action, or grab a fresh `skydive_capture_fast` frame. If nothing changed, STOP repeating "
    "the same call—try another strategy (UIA via `skydive_inspect_window`, foreground click, hotkey, or fresh screenshot).\n"
    "5. Use `skydive_launch_app(name='chrome')` (resolves common aliases fast) and always pass `pid` (or let "
    "Skydive auto-resolve foreground `pid` / `window_id`). Only pause to ask the user for passwords, payments, "
    "or genuinely destructive/irreversible actions."
)

mcp = FastMCP("antigravity-skydive", instructions=AUTONOMOUS_PLAYBOOK)
_cua = get_cua_client()
_mss_local = threading.local()


def _get_mss() -> mss.mss:
    sct = getattr(_mss_local, "sct", None)
    if sct is None:
        sct = mss.mss()
        _mss_local.sct = sct
    return sct


def _call_cua(tool: str, arguments: dict[str, Any] | None = None, timeout: float = 25.0) -> dict[str, Any]:
    res = _cua.call(tool, arguments or {}, timeout=timeout)
    lat = res.get("latency_ms")
    if isinstance(lat, (int, float)):
        write_state({"latency_ms": lat}, persist=False)
    return res


def _is_background_unavailable(res: dict[str, Any]) -> bool:
    return is_bg_unavailable(res)


def _fast_grab_jpeg(
    max_width: int = 1280, quality: int = 74, monitor: int = 1
) -> tuple[bytes, int, int, int, int, float, int]:
    t0 = time.perf_counter()
    sct = _get_mss()
    idx = monitor if 0 <= monitor < len(sct.monitors) else 1
    mon = sct.monitors[idx]
    raw = sct.grab(mon)
    arr = np.frombuffer(raw.bgra, dtype=np.uint8).reshape((raw.height, raw.width, 4))[:, :, :3]
    arr, redacted = redact_bgr_frame(arr, monitor_left=int(mon.get("left", 0)), monitor_top=int(mon.get("top", 0)))
    out_w, out_h = raw.width, raw.height
    if max_width > 0 and raw.width > max_width:
        ratio = max_width / raw.width
        out_w = max_width
        out_h = max(1, int(round(raw.height * ratio)))
        arr = cv2.resize(arr, (out_w, out_h), interpolation=cv2.INTER_LINEAR)
    ok, enc = cv2.imencode(".jpg", arr, [int(cv2.IMWRITE_JPEG_QUALITY), max(25, min(95, quality))])
    if not ok:
        raise RuntimeError("cv2 JPEG encode failed")
    return enc.tobytes(), out_w, out_h, raw.width, raw.height, round((time.perf_counter() - t0) * 1000.0, 1), redacted


def _norm_annotation(item: dict[str, Any], now: float) -> dict[str, Any]:
    ttl = max(1.0, min(float(item.get("ttl_sec", 8.0)), 120.0))
    return {
        "kind": str(item.get("kind", "box")),
        "x": int(item.get("x", 0)),
        "y": int(item.get("y", 0)),
        "w": int(item.get("w", 140)),
        "h": int(item.get("h", 44)),
        "to_x": int(item.get("to_x", 0)),
        "to_y": int(item.get("to_y", 0)),
        "points": item.get("points") or [],
        "label": str(item.get("label", "")),
        "color": str(item.get("color", "#4285F4")),
        "created_at": now,
        "expires_at": now + ttl,
    }


def _set_acting(acting: bool, label: str = "") -> None:
    write_state({"acting": acting, "action_label": label}, persist=False)


# ---------------------------------------------------------------------------
# Status, Lifecycle & Mode Control
# ---------------------------------------------------------------------------
@mcp.tool()
def skydive_status() -> dict[str, Any]:
    """Return current mode, kill-switch status, HUD IPC connection, cua-driver status, and display size."""
    state = read_state()
    hud_connected = get_hud_client().ensure_connected()
    sct = _get_mss()
    mon = sct.monitors[1] if len(sct.monitors) > 1 else sct.monitors[0]
    return {
        "state": state,
        "hud_ipc_connected": hud_connected,
        "cua_driver_found": CUA_DRIVER_EXE.exists(),
        "cua_driver_warm": bool(_cua._ready),
        "cua_driver_path": str(CUA_DRIVER_EXE),
        "screen": {"width": mon["width"], "height": mon["height"], "left": mon["left"], "top": mon["top"]},
        "active_annotations": len(read_overlay().get("items", [])),
    }


@mcp.tool()
def skydive_start_overlay(restart: bool = False) -> dict[str, Any]:
    """Start the native Antigravity Skydive HUD overlay if not already running."""
    hud = get_hud_client()
    if hud.ensure_connected(force=True) and not restart:
        return {"ok": True, "already_running": True}
    exe = Path(sys.executable)
    pythonw = exe.with_name("pythonw.exe")
    launcher = str(pythonw if pythonw.exists() else exe)
    cmd = [launcher, str(ROOT / "overlay" / "hud.py")]
    if restart:
        cmd.append("--restart")
    base_flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    try:
        subprocess.Popen(cmd, cwd=str(ROOT), creationflags=base_flags | 0x01000000, close_fds=True)  # CREATE_BREAKAWAY_FROM_JOB
    except OSError:
        subprocess.Popen(cmd, cwd=str(ROOT), creationflags=base_flags, close_fds=True)
    deadline = time.monotonic() + 4.0
    while time.monotonic() < deadline:
        time.sleep(0.12)
        if hud.ensure_connected(force=True):
            return {"ok": True, "started": True}
    return {"ok": False, "error": "Overlay launched but IPC did not respond within 4s"}


@mcp.tool()
def skydive_stop_overlay() -> dict[str, Any]:
    """Shut down the running Antigravity Skydive HUD overlay cleanly."""
    ok = get_hud_client().send({"type": "shutdown"}, force_connect=True)
    return {"ok": ok}


@mcp.tool()
def skydive_set_mode(mode: Literal["show", "do", "paused"], reason: str = "") -> dict[str, Any]:
    """Switch between SHOW (visual guidance only), DO (active control), and PAUSED."""
    stopped = False if mode in ("show", "do") else read_state().get("stopped", False)
    status_text = f"{mode.upper()}" + (f" · {reason}" if reason else (" · guidance" if mode == "show" else " · active" if mode == "do" else ""))
    new_state = write_state({"mode": mode, "stopped": stopped, "reason": reason, "status_text": status_text, "acting": False, "action_label": ""})
    log_action("skydive_set_mode", {"mode": mode, "reason": reason}, status_text)
    return new_state


@mcp.tool()
def skydive_resume() -> dict[str, Any]:
    """Clear PAUSED/STOPPED state and return to DO mode."""
    new_state = write_state({"mode": "do", "stopped": False, "reason": "", "status_text": "DO · active", "acting": False, "action_label": ""})
    log_action("skydive_resume", {}, "resumed")
    return new_state


@mcp.tool()
def skydive_request_confirm(title: str, detail: str = "", timeout_sec: float = 30.0) -> dict[str, Any]:
    """Pop an inline Allow (Enter) / Deny (Esc) approval card under the HUD pill and wait for user response."""
    approved, reason, hud_ok = get_hud_client().request_confirm(title=title, detail=detail, timeout_sec=timeout_sec)
    log_action("skydive_request_confirm", {"title": title, "detail": detail}, f"approved={approved} ({reason})")
    return {"ok": True, "approved": approved, "reason": reason, "hud_available": hud_ok}


# ---------------------------------------------------------------------------
# Fast Screen Capture & Window Inspection
# ---------------------------------------------------------------------------
@mcp.tool()
def skydive_capture_screen(filename: str = "last_frame.png", monitor: int = 1) -> dict[str, Any]:
    """Capture a full-res PNG screenshot under logs/ with Privacy Shield redaction applied."""
    t0 = time.perf_counter()
    safe_name = Path(filename).name
    target = LOGS_DIR / safe_name
    sct = _get_mss()
    idx = monitor if 0 <= monitor < len(sct.monitors) else 1
    mon = sct.monitors[idx]
    raw = sct.grab(mon)
    arr = np.frombuffer(raw.bgra, dtype=np.uint8).reshape((raw.height, raw.width, 4))[:, :, :3]
    arr, redacted = redact_bgr_frame(arr, monitor_left=int(mon.get("left", 0)), monitor_top=int(mon.get("top", 0)))
    if redacted > 0:
        cv2.imwrite(str(target), arr)
    else:
        mss.tools.to_png(raw.rgb, raw.size, output=str(target))
    ms = round((time.perf_counter() - t0) * 1000.0, 1)
    return {"ok": True, "path": str(target), "width": raw.width, "height": raw.height, "redacted_regions": redacted, "latency_ms": ms}


@mcp.tool()
def skydive_capture_fast(
    max_width: int = 1280,
    quality: int = 74,
    monitor: int = 1,
    filename: str = "last_fast.jpg",
    include_base64: bool = False,
) -> dict[str, Any]:
    """Ultra-fast resized JPEG screenshot with Privacy Shield redaction applied before encoding."""
    jpg, out_w, out_h, orig_w, orig_h, ms, redacted = _fast_grab_jpeg(max_width=max_width, quality=quality, monitor=monitor)
    safe_name = Path(filename).name
    target = LOGS_DIR / safe_name
    target.write_bytes(jpg)
    res: dict[str, Any] = {
        "ok": True,
        "path": str(target),
        "width": out_w,
        "height": out_h,
        "screen_width": orig_w,
        "screen_height": orig_h,
        "bytes": len(jpg),
        "redacted_regions": redacted,
        "latency_ms": ms,
    }
    if include_base64:
        res["jpeg_base64"] = base64.b64encode(jpg).decode("ascii")
    return res


def _fast_enum_windows(on_screen_only: bool = True) -> dict[str, Any]:
    """Sub-millisecond Win32 EnumWindows listing (returns pid, window_id, title, bounds)."""
    import win32gui
    import win32process

    t0 = time.perf_counter()
    windows: list[dict[str, Any]] = []

    def cb(hwnd: int, _extra: Any) -> bool:
        if on_screen_only and not win32gui.IsWindowVisible(hwnd):
            return True
        title = win32gui.GetWindowText(hwnd).strip()
        if not title:
            return True
        left, top, right, bottom = win32gui.GetWindowRect(hwnd)
        w, h = right - left, bottom - top
        if on_screen_only and (w < 60 or h < 40):
            return True
        try:
            _, pid = win32process.GetWindowThreadProcessId(hwnd)
        except Exception:
            pid = 0
        windows.append(
            {
                "window_id": int(hwnd),
                "pid": int(pid),
                "title": title,
                "bounds": {"left": left, "top": top, "width": w, "height": h},
            }
        )
        return True

    win32gui.EnumWindows(cb, None)
    lat = round((time.perf_counter() - t0) * 1000.0, 2)
    write_state({"latency_ms": lat}, persist=False)
    return {"ok": True, "windows": windows, "count": len(windows), "latency_ms": lat, "transport": "win32"}


@mcp.tool()
def skydive_list_windows(on_screen_only: bool = True, fast: bool = True) -> dict[str, Any]:
    """List top-level Windows apps (<2 ms via Win32 EnumWindows when fast=True, else cua-driver)."""
    if fast:
        try:
            return _fast_enum_windows(on_screen_only=on_screen_only)
        except Exception:
            pass
    return _call_cua("list_windows", {"on_screen_only": on_screen_only})


@mcp.tool()
def skydive_inspect_window(pid: int, window_id: int | None = None) -> dict[str, Any]:
    """Inspect a window's structured Windows UIA accessibility tree via cua-driver (auto-resolves window_id)."""
    wid = window_id if window_id is not None else resolve_window_id(pid)
    args: dict[str, Any] = {"pid": pid}
    if wid is not None:
        args["window_id"] = wid
    res = _call_cua("get_window_state", args)
    if wid is not None:
        res["window_id"] = wid
    return res


# ---------------------------------------------------------------------------
# Visual Guidance: Ghost Cursor, Freehand Sketches & Smart Annotations
# ---------------------------------------------------------------------------
@mcp.tool()
def skydive_cursor_move(x: int, y: int, label: str = "", duration_ms: int = 160, visible: bool = True) -> dict[str, Any]:
    """Glide the dedicated Antigravity ghost cursor smoothly to (x, y) on screen (SHOW & DO modes)."""
    pushed = push_cursor(x=x, y=y, label=label, duration_ms=duration_ms, visible=visible)
    return {"ok": True, "ipc_pushed": pushed, "x": x, "y": y}


@mcp.tool()
def skydive_annotate(
    kind: Literal["box", "arrow", "ring", "note", "freehand"],
    x: int,
    y: int,
    w: int = 140,
    h: int = 44,
    to_x: int = 0,
    to_y: int = 0,
    points: list[list[int]] | None = None,
    label: str = "",
    color: str = "#4285F4",
    ttl_sec: float = 8.0,
    replace: bool = False,
) -> dict[str, Any]:
    """Draw a smooth anti-aliased visual annotation on the click-through overlay."""
    now = time.time()
    item = _norm_annotation(
        {
            "kind": kind,
            "x": x,
            "y": y,
            "w": w,
            "h": h,
            "to_x": to_x,
            "to_y": to_y,
            "points": points or [],
            "label": label,
            "color": color,
            "ttl_sec": ttl_sec,
        },
        now,
    )
    if get_hud_client().send({"type": "annotate", "items": [item], "replace": replace}):
        log_action("skydive_annotate", item, "ipc")
        return {"ok": True, "transport": "ipc"}
    existing = [] if replace else [i for i in read_overlay().get("items", []) if i.get("expires_at", 0) > now]
    existing.append(item)
    update_overlay(existing, replace=True)
    log_action("skydive_annotate", item, "file")
    return {"ok": True, "transport": "file", "count": len(existing)}


@mcp.tool()
def skydive_annotate_batch(items: list[dict[str, Any]], replace: bool = False) -> dict[str, Any]:
    """Push multiple boxes/arrows/rings/notes/freehand sketches in one instant IPC packet."""
    now = time.time()
    normed = [_norm_annotation(it, now) for it in items if isinstance(it, dict)]
    if get_hud_client().send({"type": "annotate", "items": normed, "replace": replace}):
        log_action("skydive_annotate_batch", {"count": len(normed)}, "ipc")
        return {"ok": True, "count": len(normed), "transport": "ipc"}
    existing = [] if replace else [i for i in read_overlay().get("items", []) if i.get("expires_at", 0) > now]
    existing.extend(normed)
    update_overlay(existing, replace=True)
    return {"ok": True, "count": len(existing), "transport": "file"}


@mcp.tool()
def skydive_freehand(
    points: list[list[int]],
    color: str = "#4285F4",
    label: str = "",
    ttl_sec: float = 10.0,
    replace: bool = False,
) -> dict[str, Any]:
    """Draw a Skydive-style smooth freehand stroke/circle/underline across the screen."""
    if not points or len(points) < 2:
        return {"ok": False, "error": "Provide at least 2 [x, y] points"}
    return skydive_annotate(
        kind="freehand",
        x=int(points[0][0]),
        y=int(points[0][1]),
        points=points,
        label=label,
        color=color,
        ttl_sec=ttl_sec,
        replace=replace,
    )


@mcp.tool()
def skydive_clear_annotations() -> dict[str, Any]:
    """Clear all active annotations from the screen overlay instantly."""
    clear_overlay()
    return {"ok": True}


# ---------------------------------------------------------------------------
# Desktop Control Actions (Safety-Gated + Background-First + Live Cursor/Ripples)
# ---------------------------------------------------------------------------
@mcp.tool()
def skydive_privacy_status() -> dict[str, Any]:
    """Return Privacy Shield rules and any currently visible windows being redacted."""
    return privacy_status()


@mcp.tool()
def skydive_privacy_update(
    enabled: bool | None = None,
    redact_captures: bool | None = None,
    block_typing_in_denied_apps: bool | None = None,
    block_password_fields: bool | None = None,
    deny_processes: list[str] | None = None,
    deny_title_patterns: list[str] | None = None,
) -> dict[str, Any]:
    """Update Privacy Shield configuration stored in config/privacy_rules.json."""
    updates: dict[str, Any] = {}
    if enabled is not None:
        updates["enabled"] = enabled
    if redact_captures is not None:
        updates["redact_captures"] = redact_captures
    if block_typing_in_denied_apps is not None:
        updates["block_typing_in_denied_apps"] = block_typing_in_denied_apps
    if block_password_fields is not None:
        updates["block_password_fields"] = block_password_fields
    if deny_processes is not None:
        updates["deny_processes"] = deny_processes
    if deny_title_patterns is not None:
        updates["deny_title_patterns"] = deny_title_patterns
    saved = save_rules(updates)
    log_action("skydive_privacy_update", updates, "updated")
    return {"ok": True, "rules": saved}


@mcp.tool()
def skydive_smart_act(
    pid: int,
    action: Literal["click", "double_click", "right_click", "type", "scroll"] = "click",
    ref: str = "",
    target_name: str = "",
    automation_id: str = "",
    control_type: str = "",
    text: str = "",
    x: int | None = None,
    y: int | None = None,
    window_id: int | None = None,
    direction: Literal["up", "down", "left", "right"] = "down",
    amount: int = 6,
    confirm: bool = False,
    annotate: bool = True,
) -> dict[str, Any]:
    """UI-first smart router: tries CDP ref -> UIA element -> background PostMessage -> foreground (restoring focus)."""
    rec = get_recorder()
    before = rec.capture_before() if rec.active else None
    res = smart_act(
        pid=pid,
        action=action,
        ref=ref,
        target_name=target_name,
        automation_id=automation_id,
        control_type=control_type,
        text=text,
        x=x,
        y=y,
        window_id=window_id,
        direction=direction,
        amount=amount,
        confirm=confirm,
        annotate=annotate,
    )
    if rec.active:
        rec.record_step(
            "skydive_smart_act",
            {"pid": pid, "action": action, "ref": ref, "target_name": target_name, "automation_id": automation_id, "text": text, "x": x, "y": y},
            res,
            before_data=before,
            after_data=rec.capture_before(),
        )
    return res


@mcp.tool()
def skydive_click(
    pid: int,
    x: int,
    y: int,
    button: Literal["left", "right"] = "left",
    double: bool = False,
    window_id: int | None = None,
    overlay_x: int | None = None,
    overlay_y: int | None = None,
    annotate: bool = True,
    label: str = "",
) -> dict[str, Any]:
    """Click inside a target window (background-first, focus-restoring escalation) with epoch fence & Privacy Shield."""
    epoch = get_run_epoch()
    allowed, msg = check_fence(epoch, require_do_mode=True)
    if not allowed:
        return {"ok": False, "blocked": True, "error": msg}
    wm = check_target_pid_privacy(pid)
    if wm.blocked:
        return {"ok": False, "blocked": True, "privacy_shield": True, "error": wm.reason}

    ox = x if overlay_x is None else overlay_x
    oy = y if overlay_y is None else overlay_y
    tool = "double_click" if double else ("right_click" if button == "right" else "click")
    r_kind = "double" if double else ("right" if button == "right" else "click")
    _set_acting(True, label or f"{tool.replace('_', ' ').title()} ({x},{y})")
    if annotate:
        push_cursor(ox, oy, label=label or tool.replace("_", " "), duration_ms=110)
        push_ripple(ox, oy, kind=r_kind)

    resolved_wid = window_id if window_id is not None else resolve_window_id(pid)
    before_title = get_window_title(resolved_wid)
    before_sig = _quick_region_sig(resolved_wid)
    exe_name = get_process_exe_name(pid)
    chromium = is_chromium_or_electron(pid)

    args: dict[str, Any] = {"pid": pid, "x": x, "y": y}
    if resolved_wid is not None:
        args["window_id"] = resolved_wid
    res = _call_cua(tool, args)
    used_mode = "background"
    need_fg = _is_background_unavailable(res) or (chromium and is_unverifiable_bg_effect(res))
    if need_fg:
        ok_now, msg_now = check_fence(epoch, require_do_mode=True)
        if not ok_now:
            _set_acting(False, "")
            return {"ok": False, "blocked": True, "error": msg_now}
        prev_hwnd = capture_foreground_hwnd()
        mark_agent_input()
        args["delivery_mode"] = "foreground"
        used_mode = "foreground"
        try:
            res = _call_cua(tool, args)
        finally:
            restore_foreground_hwnd(prev_hwnd)
    tc, sc, after_title = wait_brief_change(resolved_wid, before_title, before_sig)
    obs = detect_obstacle(after_title, exe_name)
    _set_acting(False, "")
    log_action(tool, args, json.dumps(res)[:300])
    out = {
        **res,
        "delivery_used": used_mode,
        "window_id": resolved_wid,
        "title_changed": tc,
        "screen_changed": sc,
        "after_title": after_title,
    }
    if obs:
        out["obstacle"] = obs
    elif res.get("ok") and not sc:
        out["next_hint"] = "Window title and pixels did not change after click. Capture a fresh screenshot to verify target coordinates or check if a modal/profile picker blocked the click."
    return out


@mcp.tool()
def skydive_scroll(
    pid: int,
    direction: Literal["up", "down", "left", "right"] = "down",
    amount: int = 6,
    window_id: int | None = None,
    x: int | None = None,
    y: int | None = None,
) -> dict[str, Any]:
    """Scroll inside a window (background-first, focus-restoring escalation) with animated chevron indicator."""
    epoch = get_run_epoch()
    allowed, msg = check_fence(epoch, require_do_mode=True)
    if not allowed:
        return {"ok": False, "blocked": True, "error": msg}
    _set_acting(True, f"Scroll {direction}")
    if x is not None and y is not None:
        push_cursor(x, y, label=f"scroll {direction}", duration_ms=90)
        push_ripple(x, y, kind="scroll", direction=direction)
    args: dict[str, Any] = {"pid": pid, "direction": direction, "amount": amount, "by": "line"}
    if window_id is not None:
        args["window_id"] = window_id
    if x is not None:
        args["x"] = x
    if y is not None:
        args["y"] = y
    res = _call_cua("scroll", args)
    if _is_background_unavailable(res):
        ok_now, msg_now = check_fence(epoch, require_do_mode=True)
        if not ok_now:
            _set_acting(False, "")
            return {"ok": False, "blocked": True, "error": msg_now}
        prev_hwnd = capture_foreground_hwnd()
        mark_agent_input()
        args["delivery_mode"] = "foreground"
        try:
            res = _call_cua("scroll", args)
        finally:
            restore_foreground_hwnd(prev_hwnd)
    _set_acting(False, "")
    log_action("skydive_scroll", args, json.dumps(res)[:300])
    return res


@mcp.tool()
def skydive_drag(
    pid: int,
    from_x: int,
    from_y: int,
    to_x: int,
    to_y: int,
    window_id: int | None = None,
) -> dict[str, Any]:
    """Drag from (from_x, from_y) to (to_x, to_y) with glowing trail feedback & focus restore."""
    epoch = get_run_epoch()
    allowed, msg = check_fence(epoch, require_do_mode=True)
    if not allowed:
        return {"ok": False, "blocked": True, "error": msg}
    _set_acting(True, "Dragging…")
    push_cursor(from_x, from_y, label="drag", duration_ms=80)
    push_ripple(from_x, from_y, kind="drag", to_x=to_x, to_y=to_y)
    push_cursor(to_x, to_y, label="drop", duration_ms=220)
    args: dict[str, Any] = {"pid": pid, "from_x": from_x, "from_y": from_y, "to_x": to_x, "to_y": to_y}
    if window_id is not None:
        args["window_id"] = window_id
    res = _call_cua("drag", args)
    if _is_background_unavailable(res):
        ok_now, msg_now = check_fence(epoch, require_do_mode=True)
        if not ok_now:
            _set_acting(False, "")
            return {"ok": False, "blocked": True, "error": msg_now}
        prev_hwnd = capture_foreground_hwnd()
        mark_agent_input()
        args["delivery_mode"] = "foreground"
        try:
            res = _call_cua("drag", args)
        finally:
            restore_foreground_hwnd(prev_hwnd)
    _set_acting(False, "")
    log_action("skydive_drag", args, json.dumps(res)[:300])
    return res


@mcp.tool()
def skydive_type(
    pid: int,
    text: str,
    window_id: int | None = None,
    confirm: bool = False,
    prompt_hud: bool = True,
) -> dict[str, Any]:
    """Type text into a target window via cua-driver, with Privacy Shield, IsPassword guard & risk gate."""
    epoch = get_run_epoch()
    allowed, msg = check_fence(epoch, require_do_mode=True)
    if not allowed:
        return {"ok": False, "blocked": True, "error": msg}
    p_blocked, p_reason = check_text_or_field_privacy(pid, check_focused_uia=True)
    if p_blocked:
        write_state({"mode": "paused", "acting": False, "reason": p_reason, "status_text": "Paused · password/privacy"}, persist=False)
        log_action("skydive_type", {"pid": pid, "text": "<blocked>"}, p_reason, "blocked")
        return {"ok": False, "blocked": True, "privacy_shield": True, "error": p_reason}
    verdict = check_text_safety(text)
    if verdict.level != "safe" and not confirm:
        if prompt_hud:
            approved, reason, hud_ok = get_hud_client().request_confirm(
                title="Confirm risky text input",
                detail=f'Type: "{text[:90]}"',
                timeout_sec=30.0,
            )
            if not (hud_ok and approved):
                log_action("skydive_type", {"pid": pid, "text": text}, f"denied: {reason}", verdict.level)
                return {"ok": False, "needs_confirmation": not hud_ok, "denied": hud_ok, "error": reason or verdict.reason}
        else:
            log_action("skydive_type", {"pid": pid, "text": text}, verdict.reason, verdict.level)
            return {"ok": False, "needs_confirmation": True, "error": verdict.reason}
    ok_now, msg_now = check_fence(epoch, require_do_mode=True)
    if not ok_now:
        return {"ok": False, "blocked": True, "error": msg_now}
    resolved_wid = window_id if window_id is not None else resolve_window_id(pid)
    _set_acting(True, f"Typing {len(text)} chars")
    args: dict[str, Any] = {"pid": pid, "text": text}
    if resolved_wid is not None:
        args["window_id"] = resolved_wid
    res = _call_cua("type_text", args)
    used_mode = "background"
    if _is_background_unavailable(res) or (is_chromium_or_electron(pid) and is_unverifiable_bg_effect(res)):
        ok_fg, msg_fg = check_fence(epoch, require_do_mode=True)
        if not ok_fg:
            _set_acting(False, "")
            return {"ok": False, "blocked": True, "error": msg_fg}
        prev_hwnd = capture_foreground_hwnd()
        mark_agent_input()
        args["delivery_mode"] = "foreground"
        used_mode = "foreground"
        try:
            res = _call_cua("type_text", args)
        finally:
            restore_foreground_hwnd(prev_hwnd)
    _set_acting(False, "")
    log_action("skydive_type", {"pid": pid, "len": len(text), "mode": used_mode}, json.dumps(res)[:300], verdict.level)
    return {**res, "delivery_used": used_mode, "window_id": resolved_wid}


@mcp.tool()
def skydive_press_key(pid: int, key: str, window_id: int | None = None) -> dict[str, Any]:
    """Press a single key inside a target window (background-first with foreground escalation)."""
    epoch = get_run_epoch()
    allowed, msg = check_fence(epoch, require_do_mode=True)
    if not allowed:
        return {"ok": False, "blocked": True, "error": msg}
    resolved_wid = window_id if window_id is not None else resolve_window_id(pid)
    _set_acting(True, f"Key: {key}")
    args: dict[str, Any] = {"pid": pid, "key": key}
    if resolved_wid is not None:
        args["window_id"] = resolved_wid
    res = _call_cua("press_key", args)
    used_mode = "background"
    if _is_background_unavailable(res) or (is_chromium_or_electron(pid) and is_unverifiable_bg_effect(res)):
        ok_fg, msg_fg = check_fence(epoch, require_do_mode=True)
        if not ok_fg:
            _set_acting(False, "")
            return {"ok": False, "blocked": True, "error": msg_fg}
        prev_hwnd = capture_foreground_hwnd()
        mark_agent_input()
        args["delivery_mode"] = "foreground"
        used_mode = "foreground"
        try:
            res = _call_cua("press_key", args)
        finally:
            restore_foreground_hwnd(prev_hwnd)
    _set_acting(False, "")
    log_action("skydive_press_key", {"pid": pid, "key": key, "mode": used_mode}, json.dumps(res)[:300])
    return {**res, "delivery_used": used_mode, "window_id": resolved_wid}


@mcp.tool()
def skydive_hotkey(
    keys: list[str],
    pid: int | None = None,
    window_id: int | None = None,
    confirm: bool = False,
    prompt_hud: bool = True,
) -> dict[str, Any]:
    """Send a hotkey combination (auto-resolves foreground pid/window_id & escalates to foreground)."""
    epoch = get_run_epoch()
    allowed, msg = check_fence(epoch, require_do_mode=True)
    if not allowed:
        return {"ok": False, "blocked": True, "error": msg}
    verdict = check_hotkey_safety(keys)
    if verdict.level != "safe" and not confirm:
        if prompt_hud:
            approved, reason, hud_ok = get_hud_client().request_confirm(
                title="Confirm disruptive hotkey",
                detail=f"Send: {'+'.join(keys)}",
                timeout_sec=30.0,
            )
            if not (hud_ok and approved):
                log_action("skydive_hotkey", {"keys": keys}, f"denied: {reason}", verdict.level)
                return {"ok": False, "needs_confirmation": not hud_ok, "denied": hud_ok, "error": reason or verdict.reason}
        else:
            log_action("skydive_hotkey", {"keys": keys}, verdict.reason, verdict.level)
            return {"ok": False, "needs_confirmation": True, "error": verdict.reason}
    target_pid = pid if pid is not None else resolve_foreground_pid()
    resolved_wid = window_id if window_id is not None else (resolve_window_id(target_pid) if target_pid else None)
    args: dict[str, Any] = {"keys": keys}
    if target_pid is not None:
        args["pid"] = int(target_pid)
    if resolved_wid is not None:
        args["window_id"] = int(resolved_wid)
    _set_acting(True, "+".join(keys))
    res = _call_cua("hotkey", args)
    used_mode = "background"
    if _is_background_unavailable(res) or (target_pid and is_chromium_or_electron(target_pid) and is_unverifiable_bg_effect(res)):
        ok_fg, msg_fg = check_fence(epoch, require_do_mode=True)
        if not ok_fg:
            _set_acting(False, "")
            return {"ok": False, "blocked": True, "error": msg_fg}
        prev_hwnd = capture_foreground_hwnd()
        mark_agent_input()
        args["delivery_mode"] = "foreground"
        used_mode = "foreground"
        try:
            res = _call_cua("hotkey", args)
        finally:
            restore_foreground_hwnd(prev_hwnd)
    _set_acting(False, "")
    log_action("skydive_hotkey", {"keys": keys, "pid": target_pid, "mode": used_mode}, json.dumps(res)[:300], verdict.level)
    return {**res, "pid": target_pid, "window_id": resolved_wid, "delivery_used": used_mode}


@mcp.tool()
def skydive_launch_app(
    name: str = "",
    path: str = "",
    additional_arguments: list[str] | None = None,
    urls: list[str] | None = None,
) -> dict[str, Any]:
    """Launch a Windows app fast (resolves aliases like 'chrome', 'brave', 'edge', 'notepad', 'code')."""
    allowed, msg = ensure_can_act(require_do_mode=True)
    if not allowed:
        return {"ok": False, "blocked": True, "error": msg}
    resolved_exe = resolve_app_path(name=name, path=path)
    label = name or (Path(path).name if path else "app")
    _set_acting(True, f"Launching {label}")
    if resolved_exe:
        res = launch_app_fast(resolved_exe, additional_arguments=additional_arguments, urls=urls)
    else:
        args: dict[str, Any] = {}
        if path:
            args["path"] = path
        elif name:
            args["name"] = name
        if additional_arguments:
            args["additional_arguments"] = additional_arguments
        if urls:
            args["urls"] = urls
        res = _call_cua("launch_app", args)
    _set_acting(False, "")
    log_action("skydive_launch_app", {"name": name, "path": resolved_exe or path, "urls": urls or []}, json.dumps(res)[:300])
    return res


# ---------------------------------------------------------------------------
# Ultra-Fast Compound Tools (Eliminate Multi-Turn LLM Round-Trips!)
# ---------------------------------------------------------------------------
def _build_ghost_plan_items(actions: list[dict[str, Any]], now: float) -> list[dict[str, Any]]:
    arrows: list[dict[str, Any]] = []
    badges: list[dict[str, Any]] = []
    prev_xy: tuple[int, int] | None = None
    step_num = 0
    for act in actions:
        op = str(act.get("op", "")).lower()
        if op == "wait":
            continue
        step_num += 1
        x = act.get("overlay_x", act.get("x"))
        y = act.get("overlay_y", act.get("y"))
        if x is None or y is None:
            continue
        ix, iy = int(x), int(y)
        lbl = str(act.get("label") or act.get("target_name") or op)
        if prev_xy is not None:
            arrows.append(
                {
                    "kind": "arrow",
                    "x": prev_xy[0],
                    "y": prev_xy[1],
                    "to_x": ix,
                    "to_y": iy,
                    "label": "",
                    "color": "#38BDF8",
                    "created_at": now,
                    "expires_at": now + 60.0,
                }
            )
        badges.append(
            {
                "kind": "ghost_step",
                "x": ix,
                "y": iy,
                "step_num": step_num,
                "sub_label": lbl[:28],
                "color": "#4285F4",
                "created_at": now,
                "expires_at": now + 60.0,
            }
        )
        prev_xy = (ix, iy)
    # Render connecting arrows first so numbered step badges always sit crisply on top
    return arrows + badges


@mcp.tool()
def skydive_batch(
    actions: list[dict[str, Any]],
    stop_on_error: bool = True,
    preview: bool = False,
    preview_timeout_sec: float = 30.0,
) -> dict[str, Any]:
    """Execute a multi-step action sequence in ONE tool call with live HUD progress strip.

    When `preview=True` (Ghost Plan Preview), draws numbered badges (1 -> 2 -> 3) with
    curved arrows and asks for inline Allow (Enter) / Deny (Esc) approval before running.

    Each action dict has `op`:
      - {"op": "cursor", "x": .., "y": .., "label": .., "duration_ms": 120}
      - {"op": "click", "pid": .., "x": .., "y": .., "button": "left", "double": false, "label": ..}
      - {"op": "smart_act", "pid": .., "action": "click|type|scroll", "ref": .., "target_name": ..}
      - {"op": "type", "pid": .., "text": ..}
      - {"op": "key", "pid": .., "key": "Return"}
      - {"op": "hotkey", "keys": ["ctrl", "l"]}
      - {"op": "scroll", "pid": .., "direction": "down", "amount": 6, "x": .., "y": ..}
      - {"op": "annotate", "kind": "box|ring|arrow|note|freehand|ghost_step", ...}
      - {"op": "wait", "ms": 200}
    Hard-stop epoch fence & Privacy Shield are checked before EVERY single step.
    """
    if preview:
        plan_items = _build_ghost_plan_items(actions, time.time())
        if plan_items:
            get_hud_client().send({"type": "annotate", "items": plan_items, "replace": True})
        summary = " → ".join(str(a.get("label") or a.get("op", "?")) for a in actions[:4])
        if len(actions) > 4:
            summary += f" (+{len(actions) - 4})"
        approved, reason, hud_ok = get_hud_client().request_confirm(
            title=f"Ghost Plan · {len(actions)} steps",
            detail=summary[:95],
            timeout_sec=preview_timeout_sec,
        )
        clear_overlay()
        if not approved:
            return {
                "ok": False,
                "cancelled": True,
                "preview": True,
                "hud_available": hud_ok,
                "error": reason or "Ghost Plan cancelled by user",
            }

    total = len(actions)
    results: list[dict[str, Any]] = []
    t0 = time.perf_counter()
    batch_epoch = get_run_epoch()

    try:
        for idx, act in enumerate(actions, start=1):
            op = str(act.get("op", "")).lower()
            lbl = str(act.get("label") or op)
            if op not in ("cursor", "annotate"):
                ok_ep, msg_ep = check_fence(batch_epoch, require_do_mode=(op != "wait"))
                if not ok_ep:
                    results.append({"step": idx, "op": op, "ok": False, "blocked": True, "error": msg_ep})
                    return {
                        "ok": False,
                        "completed": idx - 1,
                        "total": total,
                        "blocked": True,
                        "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1),
                        "results": results,
                    }
            write_state(
                {"acting": True, "action_label": lbl, "batch_progress": {"current": idx, "total": total, "label": lbl}},
                persist=False,
            )

            # Guidance-only ops allowed even in SHOW mode
            if op == "cursor":
                r = skydive_cursor_move(int(act["x"]), int(act["y"]), str(act.get("label", "")), int(act.get("duration_ms", 100)))
            elif op == "annotate":
                r = skydive_annotate(
                    kind=act.get("kind", "box"),
                    x=int(act.get("x", 0)),
                    y=int(act.get("y", 0)),
                    w=int(act.get("w", 140)),
                    h=int(act.get("h", 44)),
                    to_x=int(act.get("to_x", 0)),
                    to_y=int(act.get("to_y", 0)),
                    points=act.get("points"),
                    label=str(act.get("label", "")),
                    color=str(act.get("color", "#4285F4")),
                    ttl_sec=float(act.get("ttl_sec", 6.0)),
                    replace=bool(act.get("replace", False)),
                )
            elif op == "wait":
                ms = max(0, min(5000, int(act.get("ms", 150))))
                # Sleep in tight 10ms slices so hard-stop fence halts immediately
                end_t = time.monotonic() + ms / 1000.0
                while time.monotonic() < end_t:
                    ok_now, msg_now = check_fence(batch_epoch, require_do_mode=False)
                    if not ok_now:
                        results.append({"step": idx, "op": op, "ok": False, "blocked": True, "error": msg_now})
                        return {"ok": False, "completed": idx - 1, "total": total, "blocked": True, "results": results}
                    time.sleep(min(0.01, max(0.002, end_t - time.monotonic())))
                r = {"ok": True, "waited_ms": ms}
            elif op == "smart_act":
                r = smart_act(
                    pid=int(act["pid"]),
                    action=act.get("action", "click"),
                    ref=str(act.get("ref", "")),
                    target_name=str(act.get("target_name", "")),
                    automation_id=str(act.get("automation_id", "")),
                    control_type=str(act.get("control_type", "")),
                    text=str(act.get("text", "")),
                    x=act.get("x"),
                    y=act.get("y"),
                    window_id=act.get("window_id"),
                    direction=act.get("direction", "down"),
                    amount=int(act.get("amount", 6)),
                    confirm=bool(act.get("confirm", False)),
                    expected_epoch=batch_epoch,
                    annotate=bool(act.get("annotate", True)),
                )
            else:
                ok_act, msg_act = check_fence(batch_epoch, require_do_mode=True)
                if not ok_act:
                    results.append({"step": idx, "op": op, "ok": False, "blocked": True, "error": msg_act})
                    return {"ok": False, "completed": idx - 1, "total": total, "blocked": True, "results": results}
                if op == "click":
                    r = skydive_click(
                        pid=int(act["pid"]),
                        x=int(act["x"]),
                        y=int(act["y"]),
                        button=act.get("button", "left"),
                        double=bool(act.get("double", False)),
                        window_id=act.get("window_id"),
                        overlay_x=act.get("overlay_x"),
                        overlay_y=act.get("overlay_y"),
                        annotate=bool(act.get("annotate", True)),
                        label=str(act.get("label", "")),
                    )
                elif op == "type":
                    r = skydive_type(int(act["pid"]), str(act.get("text", "")), confirm=bool(act.get("confirm", False)))
                elif op == "key":
                    r = skydive_press_key(int(act["pid"]), str(act["key"]))
                elif op == "hotkey":
                    r = skydive_hotkey(
                        list(act.get("keys", [])),
                        pid=act.get("pid"),
                        window_id=act.get("window_id"),
                        confirm=bool(act.get("confirm", False)),
                    )
                elif op == "scroll":
                    r = skydive_scroll(
                        pid=int(act["pid"]),
                        direction=act.get("direction", "down"),
                        amount=int(act.get("amount", 6)),
                        window_id=act.get("window_id"),
                        x=act.get("x"),
                        y=act.get("y"),
                    )
                else:
                    r = {"ok": False, "error": f"Unknown op: {op}"}

            # Post-condition verification prevents blindly skipping past profile pickers or modals!
            if r.get("ok") and any(k in act for k in ("expect_title", "expect_uia_name", "expect_change")):
                vr = verify_post_condition(act, expected_epoch=batch_epoch)
                r["post_verify"] = vr
                if not vr.get("verified"):
                    r["ok"] = False
                    r["error"] = vr.get("error", "Post-condition failed")

            results.append({"step": idx, "op": op, **r})
            if not r.get("ok") and stop_on_error:
                return {
                    "ok": False,
                    "completed": idx,
                    "total": total,
                    "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1),
                    "results": results,
                }
        return {
            "ok": True,
            "completed": total,
            "total": total,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1),
            "results": results,
        }
    finally:
        write_state({"acting": False, "action_label": "", "batch_progress": None}, persist=False)


@mcp.tool()
def skydive_action_and_capture(
    action: dict[str, Any],
    settle_ms: int = 180,
    max_width: int = 1280,
    quality: int = 74,
) -> dict[str, Any]:
    """Execute one action (or batch op) and return a fresh fast JPEG capture in a single round-trip."""
    act_res = skydive_batch([action], stop_on_error=True)
    if settle_ms > 0:
        time.sleep(min(2000, settle_ms) / 1000.0)
    cap = skydive_capture_fast(max_width=max_width, quality=quality)
    return {"ok": act_res.get("ok", False), "action": act_res, "capture": cap}


# ---------------------------------------------------------------------------
# Fast CDP Browser Tools (Direct DOM Control via cua-driver)
# ---------------------------------------------------------------------------
@mcp.tool()
def skydive_browser_state(pid: int) -> dict[str, Any]:
    """Inspect a browser tab's live DOM state via cua-driver CDP."""
    return _call_cua("get_browser_state", {"pid": pid})


@mcp.tool()
def skydive_browser_prepare(pid: int, profile_mode: str = "existing_profile") -> dict[str, Any]:
    """Prepare a browser DevTools endpoint for ultra-fast DOM automation."""
    allowed, msg = ensure_can_act(require_do_mode=True)
    if not allowed:
        return {"ok": False, "blocked": True, "error": msg}
    return _call_cua("browser_prepare", {"pid": pid, "profile_mode": profile_mode})


@mcp.tool()
def skydive_browser_navigate(pid: int, url: str) -> dict[str, Any]:
    """Navigate a bound browser tab directly via CDP."""
    allowed, msg = ensure_can_act(require_do_mode=True)
    if not allowed:
        return {"ok": False, "blocked": True, "error": msg}
    _set_acting(True, f"Navigate → {url[:28]}")
    res = _call_cua("browser_navigate", {"pid": pid, "url": url})
    _set_acting(False, "")
    log_action("skydive_browser_navigate", {"pid": pid, "url": url}, json.dumps(res)[:300])
    return res


@mcp.tool()
def skydive_browser_click(
    pid: int,
    ref: str = "",
    x: int | None = None,
    y: int | None = None,
    target_id: str = "",
    tab_id: str = "",
) -> dict[str, Any]:
    """Click a browser DOM ref or viewport coordinate via CDP (auto-discovers target_id/tab_id)."""
    allowed, msg = ensure_can_act(require_do_mode=True)
    if not allowed:
        return {"ok": False, "blocked": True, "error": msg}
    tid, tab = target_id, tab_id
    if not (tid and tab):
        bstate = _call_cua("get_browser_state", {"pid": pid})
        d_tid, d_tab = extract_browser_ids(bstate)
        tid, tab = tid or (d_tid or ""), tab or (d_tab or "")
    if not (tid and tab):
        return {
            "ok": False,
            "error": "No active CDP target_id/tab_id found for this browser PID. Run skydive_browser_prepare or click visually via skydive_click.",
        }
    args: dict[str, Any] = {"target_id": tid, "tab_id": tab}
    if ref:
        args["ref"] = ref
    if x is not None and y is not None:
        args["x"] = x
        args["y"] = y
    _set_acting(True, f"Browser click {ref or f'{x},{y}'}")
    res = _call_cua("browser_click", args)
    _set_acting(False, "")
    log_action("skydive_browser_click", args, json.dumps(res)[:300])
    return res


@mcp.tool()
def skydive_browser_type(
    pid: int,
    text: str,
    ref: str = "",
    target_id: str = "",
    tab_id: str = "",
    confirm: bool = False,
) -> dict[str, Any]:
    """Type into a browser tab element via CDP Input domain, protected by Privacy Shield."""
    epoch = get_run_epoch()
    allowed, msg = check_fence(epoch, require_do_mode=True)
    if not allowed:
        return {"ok": False, "blocked": True, "error": msg}
    p_blocked, p_reason = check_text_or_field_privacy(pid, check_focused_uia=True)
    if p_blocked:
        write_state({"mode": "paused", "acting": False, "reason": p_reason, "status_text": "Paused · password/privacy"}, persist=False)
        log_action("skydive_browser_type", {"pid": pid, "text": "<blocked>"}, p_reason, "blocked")
        return {"ok": False, "blocked": True, "privacy_shield": True, "error": p_reason}
    verdict = check_text_safety(text)
    if verdict.level != "safe" and not confirm:
        return {"ok": False, "needs_confirmation": True, "error": verdict.reason}
    tid, tab = target_id, tab_id
    if not (tid and tab):
        bstate = _call_cua("get_browser_state", {"pid": pid})
        d_tid, d_tab = extract_browser_ids(bstate)
        tid, tab = tid or (d_tid or ""), tab or (d_tab or "")
    if not (tid and tab):
        return {
            "ok": False,
            "error": "No active CDP target_id/tab_id found for this browser PID. Use skydive_type / skydive_smart_act instead.",
        }
    args: dict[str, Any] = {"target_id": tid, "tab_id": tab, "text": text}
    if ref:
        args["ref"] = ref
    _set_acting(True, f"Browser typing ({len(text)})")
    res = _call_cua("browser_type", args)
    _set_acting(False, "")
    log_action("skydive_browser_type", {"pid": pid, "target_id": tid, "len": len(text)}, json.dumps(res)[:300], verdict.level)
    return res


@mcp.tool()
def skydive_start_snip() -> dict[str, Any]:
    """Open the interactive drag-to-snip overlay (Privacy Shield redacts inside selection)."""
    ok = get_hud_client().send({"type": "start_snip"}, force_connect=True)
    return {"ok": ok, "error": "" if ok else "HUD overlay is not running"}


@mcp.tool()
def skydive_open_command() -> dict[str, Any]:
    """Open the inline Quick-Command prompt bar right underneath the floating capsule."""
    ok = get_hud_client().send({"type": "open_command"}, force_connect=True)
    return {"ok": ok, "error": "" if ok else "HUD overlay is not running"}


@mcp.tool()
def skydive_poll_commands(limit: int = 20, clear: bool = True) -> dict[str, Any]:
    """Read queued quick commands & screen-snip events submitted via the HUD overlay."""
    if not INBOX_FILE.exists():
        return {"ok": True, "events": [], "count": 0}
    try:
        lines = [ln.strip() for ln in INBOX_FILE.read_text(encoding="utf-8").splitlines() if ln.strip()]
    except OSError as exc:
        return {"ok": False, "error": str(exc), "events": []}
    events: list[dict[str, Any]] = []
    for ln in lines[:max(1, limit)]:
        try:
            events.append(json.loads(ln))
        except json.JSONDecodeError:
            continue
    if clear:
        remaining = lines[max(1, limit):]
        try:
            if remaining:
                INBOX_FILE.write_text("\n".join(remaining) + "\n", encoding="utf-8")
            else:
                INBOX_FILE.unlink(missing_ok=True)
        except OSError:
            pass
    return {"ok": True, "events": events, "count": len(events)}


@mcp.tool()
def skydive_set_xray(enabled: bool = True) -> dict[str, Any]:
    """Toggle the lightweight on-demand Hover X-Ray UIA inspector on the overlay."""
    ok = get_hud_client().send({"type": "set_xray", "enabled": bool(enabled)}, force_connect=True)
    return {"ok": ok, "enabled": bool(enabled)}


@mcp.tool()
def skydive_tutor_start(steps: list[dict[str, Any]]) -> dict[str, Any]:
    """Start interactive 'Teach Me' mode in SHOW mode — highlights steps and auto-advances on click/ROI diff."""
    return get_tutor().start(steps)


@mcp.tool()
def skydive_tutor_status() -> dict[str, Any]:
    """Return current progress of the active 'Teach Me' tutorial session."""
    return {"ok": True, **get_tutor().status()}


@mcp.tool()
def skydive_capture_smart(
    force: bool = False,
    monitor: int = 1,
    filename: str = "last_smart.jpg",
    mad_threshold: float = 1.6,
) -> dict[str, Any]:
    """Event-driven smart capture: skips static screens, crops active ROI, and applies Privacy Shield."""
    gate = get_vision_gate()
    gate.mad_threshold = float(mad_threshold)
    sct = _get_mss()
    idx = monitor if 0 <= monitor < len(sct.monitors) else 1
    mon = sct.monitors[idx]
    raw = sct.grab(mon)
    arr = np.frombuffer(raw.bgra, dtype=np.uint8).reshape((raw.height, raw.width, 4))[:, :, :3]
    vr = gate.evaluate(
        arr,
        monitor_left=int(mon.get("left", 0)),
        monitor_top=int(mon.get("top", 0)),
        force=force,
        apply_privacy=True,
    )
    out_path = ""
    if vr.send_frame:
        target = LOGS_DIR / Path(filename).name
        target.write_bytes(vr.jpeg_bytes)
        out_path = str(target)
    return {
        "ok": True,
        "changed": vr.changed,
        "send_frame": vr.send_frame,
        "mode": vr.mode,
        "mad": vr.mad,
        "changed_ratio": vr.changed_ratio,
        "roi": list(vr.roi),
        "width": vr.width,
        "height": vr.height,
        "bytes": len(vr.jpeg_bytes),
        "redacted_regions": vr.redacted_regions,
        "compute_ms": vr.compute_ms,
        "path": out_path,
        "stats": gate.stats(),
    }


@mcp.tool()
def skydive_vision_stats() -> dict[str, Any]:
    """Return Smart Vision frame skip/ROI/full counters and bandwidth savings ratio."""
    return {"ok": True, **get_vision_gate().stats()}


@mcp.tool()
def skydive_find_template(
    template_path: str,
    threshold: float = 0.80,
    region: list[int] | None = None,
    monitor: int = 1,
) -> dict[str, Any]:
    """Local OpenCV template matcher (zero cloud tokens) returning bounds & center if matched."""
    reg = tuple(region[:4]) if isinstance(region, list) and len(region) == 4 else None
    return find_template_on_screen(template_path=template_path, threshold=threshold, region=reg, monitor=monitor)


@mcp.tool()
def skydive_wait_for_change(
    x: int,
    y: int,
    w: int,
    h: int,
    timeout_ms: int = 2000,
    diff_threshold: float = 4.5,
) -> dict[str, Any]:
    """Wait locally for a region to visually update (aborts immediately on hard-stop run_epoch)."""
    return wait_for_region_change(x=x, y=y, w=w, h=h, timeout_ms=timeout_ms, diff_threshold=diff_threshold)


@mcp.tool()
def skydive_wait_for_stable(
    x: int,
    y: int,
    w: int,
    h: int,
    quiet_ms: int = 280,
    timeout_ms: int = 2500,
) -> dict[str, Any]:
    """Wait locally until loading/animations inside a region settle."""
    return wait_for_region_stable(x=x, y=y, w=w, h=h, quiet_ms=quiet_ms, timeout_ms=timeout_ms)


@mcp.tool()
def skydive_tutor_stop() -> dict[str, Any]:
    """Stop the active 'Teach Me' tutorial session and clear highlights."""
    return {"ok": True, **get_tutor().stop()}


@mcp.tool()
def skydive_session_start(name: str = "") -> dict[str, Any]:
    """Start Time-Machine session recording (compact Privacy-Shield-redacted thumbnails)."""
    return get_recorder().start(name=name)


@mcp.tool()
def skydive_session_stop() -> dict[str, Any]:
    """Stop Time-Machine session recording and finalize timeline.json."""
    return get_recorder().stop()


@mcp.tool()
def skydive_session_timeline(limit: int = 30) -> dict[str, Any]:
    """Return recent recorded Time-Machine steps with latency, layer, and diff metadata."""
    return get_recorder().get_timeline(limit=limit)


@mcp.tool()
def skydive_session_export(out_path: str = "") -> dict[str, Any]:
    """Export the active/latest Time-Machine session as a self-contained dark HTML replay report."""
    return get_recorder().export_html(out_path=out_path)


@mcp.tool()
def skydive_macro_compile(
    name: str,
    from_session: bool = True,
    last_n: int = 25,
    steps: list[dict[str, Any]] | None = None,
    parameters: dict[str, str] | None = None,
    description: str = "",
) -> dict[str, Any]:
    """Compile a trace (explicit steps, active Time-Machine session, or audit log) into a zero-token macro skill."""
    if steps is not None:
        raw = steps
    elif from_session and get_recorder().get_timeline(limit=1)["total"] > 0:
        raw = get_recorder().get_timeline(limit=max(1, last_n))["steps"]
    else:
        raw = load_recent_audit_steps(last_n=last_n)
    return compile_macro(name=name, raw_steps=raw, parameters=parameters, description=description)


@mcp.tool()
def skydive_macro_list() -> dict[str, Any]:
    """List all compiled zero-token macro skills under macros/."""
    return list_macros()


@mcp.tool()
def skydive_macro_replay(
    name: str,
    params: dict[str, Any] | None = None,
    preview: bool = False,
    dry_run: bool = False,
    heal: Literal["ask", "off"] = "ask",
    confidence_threshold: float = 0.88,
    ambiguity_margin: float = 0.15,
) -> dict[str, Any]:
    """Replay a compiled macro locally (0 LLM tokens). Defaults to prompt-on-drift healing (`heal='ask'`)."""
    return replay_macro(
        name=name,
        params=params,
        preview=preview,
        dry_run=dry_run,
        heal=heal,
        confidence_threshold=confidence_threshold,
        ambiguity_margin=ambiguity_margin,
    )


@mcp.tool()
def skydive_macro_heal_history(name: str, limit: int = 30) -> dict[str, Any]:
    """Inspect proposed, rejected, applied, and rolled-back selector heals for a macro."""
    return get_heal_history(name=name, limit=limit)


@mcp.tool()
def skydive_macro_rollback(name: str, version_file: str = "") -> dict[str, Any]:
    """Restore a macro from its latest (or specified) backup snapshot in macros/.history/."""
    return rollback_macro(name=name, version_file=version_file)


@mcp.tool()
def skydive_list_monitors() -> dict[str, Any]:
    """List every connected monitor with physical bounds, DPI, scale factor, and primary flag."""
    return list_monitors_dict()


@mcp.tool()
def skydive_bg_enqueue(pid: int, action: dict[str, Any], app_label: str = "") -> dict[str, Any]:
    """Queue a strict focus-free background action (`click`/`type`/`scroll`/`key`) on a per-PID parallel worker."""
    return get_bg_orchestrator().enqueue(pid=pid, action=action, app_label=app_label)


@mcp.tool()
def skydive_bg_status() -> dict[str, Any]:
    """Return status and recent results across all parallel background worker queues."""
    return get_bg_orchestrator().status()


@mcp.tool()
def skydive_bg_cancel(pid: int | None = None) -> dict[str, Any]:
    """Cancel pending background actions for one PID or all background workers."""
    return get_bg_orchestrator().cancel(pid=pid)


@mcp.tool()
def skydive_pip_start(pid: int, width: int = 288, height: int = 162, fps: float = 2.0) -> dict[str, Any]:
    """Start an opt-in low-CPU Privacy-Shielded PiP thumbnail feed (`logs/pip_preview.jpg`) for a window."""
    return get_pip_capturer().start(pid=pid, width=width, height=height, fps=fps)


@mcp.tool()
def skydive_pip_stop() -> dict[str, Any]:
    """Stop the active PiP thumbnail feed."""
    return get_pip_capturer().stop()


@mcp.tool()
def skydive_wait_for_title(
    must_contain: list[str] | str,
    exclude: list[str] | None = None,
    timeout_ms: int = 8000,
) -> dict[str, Any]:
    """Wait until a visible window title matches `must_contain` (prevents skipping past modals/pickers)."""
    return wait_for_window_title(must_contain=must_contain, exclude=exclude, timeout_ms=timeout_ms)


@mcp.tool()
def skydive_macro_delete(name: str) -> dict[str, Any]:
    """Delete a compiled macro skill by name."""
    return delete_macro(name=name)


CORE_TOOL_NAMES: tuple[str, ...] = (
    "skydive_status",
    "skydive_start_overlay",
    "skydive_set_mode",
    "skydive_resume",
    "skydive_request_confirm",
    "skydive_capture_smart",
    "skydive_capture_fast",
    "skydive_list_windows",
    "skydive_inspect_window",
    "skydive_smart_act",
    "skydive_batch",
    "skydive_annotate_batch",
    "skydive_clear_annotations",
    "skydive_browser_state",
    "skydive_macro_list",
    "skydive_macro_replay",
)


def get_tool_catalog(profile: str = "full", search: str = "") -> list[dict[str, Any]]:
    """Return metadata & JSON schemas for registered Skydive tools."""
    core_set = set(CORE_TOOL_NAMES)
    q = search.strip().lower()
    items: list[dict[str, Any]] = []
    tools_map = getattr(mcp._tool_manager, "_tools", {})
    for name, tool in sorted(tools_map.items()):
        if profile == "core" and name not in core_set:
            continue
        desc = (getattr(tool, "description", "") or "").strip()
        if q and q not in name.lower() and q not in desc.lower():
            continue
        params = getattr(tool, "parameters", None) or {}
        items.append(
            {
                "name": name,
                "description": desc,
                "core": name in core_set,
                "inputSchema": params,
            }
        )
    return items


async def invoke_registered_tool(name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    """Invoke a registered tool off the event loop by exact name (or without `skydive_` prefix)."""
    import anyio

    tools_map = getattr(mcp._tool_manager, "_tools", {})
    resolved = name if name in tools_map else f"skydive_{name}"
    if resolved not in tools_map:
        return {
            "ok": False,
            "error": f"Unknown tool: {name!r}. Run `skydive tools` to list available tools.",
            "_http_status": 404,
        }
    tool = tools_map[resolved]
    args = arguments or {}

    def _run_sync() -> Any:
        # Validate arguments via FastMCP's pydantic model if present, without blocking asyncio.
        fn_meta = getattr(tool, "fn_metadata", None)
        if fn_meta is not None and hasattr(fn_meta, "arg_model"):
            parsed = fn_meta.arg_model.model_validate(args)
            kwargs = {k: getattr(parsed, k) for k in fn_meta.arg_model.model_fields}
            return tool.fn(**kwargs)
        return tool.fn(**args)

    try:
        raw = await anyio.to_thread.run_sync(_run_sync)
    except Exception as exc:
        return {"ok": False, "error": str(exc), "tool": resolved, "_http_status": 400}

    if isinstance(raw, dict):
        return raw
    return {"ok": True, "tool": resolved, "result": raw}


def run_direct_stdio() -> None:
    mcp.run(transport="stdio")


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Antigravity Skydive MCP server")
    parser.add_argument(
        "--direct",
        action="store_true",
        help="Run standalone in-process stdio MCP instead of proxying to the shared daemon.",
    )
    parser.add_argument(
        "--profile",
        choices=("full", "core"),
        default="full",
        help="Expose all tools (full) or a compact subset for small/free models (core).",
    )
    parser.add_argument(
        "--daemon",
        action="store_true",
        help="Run the shared HTTP + Streamable MCP daemon in the foreground.",
    )
    _args = parser.parse_args()

    if _args.daemon:
        from src.daemon import serve

        serve()
    elif _args.direct:
        run_direct_stdio()
    else:
        from src.mcp_proxy import run_stdio_proxy

        run_stdio_proxy(profile=_args.profile, fallback_direct=True)

"""Safety policy, fast cached shared state, HUD IPC bridge, and async audit logging."""

from __future__ import annotations

import json
import queue
import re
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from src.ipc import HudClient

PROJECT_ROOT = Path(__file__).resolve().parent.parent
LOGS_DIR = PROJECT_ROOT / "logs"
LOGS_DIR.mkdir(parents=True, exist_ok=True)

STATE_FILE = LOGS_DIR / "runtime_state.json"
OVERLAY_FILE = LOGS_DIR / "overlay_state.json"
AUDIT_LOG = LOGS_DIR / "actions.jsonl"

Mode = Literal["do", "show", "paused"]

HIGH_RISK_PATTERNS = [
    re.compile(r"\b(rm\s+-rf|del\s+/s|rmdir\s+/s|format\s+[a-z]:|diskpart)\b", re.I),
    re.compile(r"\b(reg\s+delete|remove-item.*hklm:|stop-computer|restart-computer)\b", re.I),
    re.compile(r"\b(shutdown|cipher\s+/w|bcdedit|net\s+user)\b", re.I),
    re.compile(r"\b(pay|checkout|purchase|transfer|wire|delete\s+account)\b", re.I),
]

HIGH_RISK_HOTKEYS = {
    frozenset({"ctrl", "alt", "delete"}),
    frozenset({"alt", "f4"}),
    frozenset({"win", "l"}),
}


@dataclass(frozen=True)
class SafetyVerdict:
    level: Literal["safe", "confirm", "blocked"]
    reason: str


def default_state() -> dict[str, Any]:
    return {
        "mode": "show",  # Safe default: guide first until user switches to "do"
        "stopped": False,
        "run_epoch": 0,  # Monotonic hard-stop fence counter incremented on STOP/PAUSE/takeover
        "status_text": "Ready",
        "action_label": "",
        "reason": "",
        "listening": False,
        "voice_level": None,  # 0.0..1.0 real mic RMS pushed by EnergyVAD
        "acting": False,
        "bg_label": "",  # e.g. "bg: Chrome" when parallel background workers run
        "latency_ms": None,
        "batch_progress": None,  # {"current": int, "total": int, "label": str} | None
        "edge_glow": True,
        "auto_pause_on_mouse": True,
        "cursor_visible": True,
        "collapsed": False,
        "last_agent_input_at": 0.0,
        "updated_at": time.time(),
    }


# ---------------------------------------------------------------------------
# In-memory state cache pushed live from HUD IPC (microsecond ensure_can_act)
# ---------------------------------------------------------------------------
_state_lock = threading.Lock()
_cached_state: dict[str, Any] | None = None
_cached_state_ts: float = 0.0
_is_hud_process: bool = False  # Set True inside overlay/hud.py to avoid loopback recursion


def _on_ipc_state(state: dict[str, Any]) -> None:
    global _cached_state, _cached_state_ts
    if not isinstance(state, dict):
        return
    with _state_lock:
        _cached_state = {**default_state(), **state}
        _cached_state_ts = time.monotonic()


_hud_client = HudClient(on_state=_on_ipc_state)


def mark_hud_process() -> None:
    global _is_hud_process
    _is_hud_process = True


def get_hud_client() -> HudClient:
    return _hud_client


# ---------------------------------------------------------------------------
# Non-blocking background audit logger (zero disk stall on click/type path)
# ---------------------------------------------------------------------------
_audit_q: queue.Queue[str | None] = queue.Queue(maxsize=4096)
_audit_started = False
_audit_start_lock = threading.Lock()


def _audit_worker() -> None:
    while True:
        batch: list[str] = []
        try:
            item = _audit_q.get(timeout=0.5)
            if item is None:
                break
            batch.append(item)
            while len(batch) < 64:
                try:
                    nxt = _audit_q.get_nowait()
                    if nxt is None:
                        break
                    batch.append(nxt)
                except queue.Empty:
                    break
        except queue.Empty:
            continue
        if batch:
            try:
                with AUDIT_LOG.open("a", encoding="utf-8") as fh:
                    fh.write("".join(batch))
            except OSError:
                pass


def _ensure_audit_thread() -> None:
    global _audit_started
    if _audit_started:
        return
    with _audit_start_lock:
        if not _audit_started:
            t = threading.Thread(target=_audit_worker, name="skydive-audit", daemon=True)
            t.start()
            _audit_started = True


def _write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, separators=(",", ":")), encoding="utf-8")
    tmp.replace(path)


def _read_state_disk() -> dict[str, Any]:
    if not STATE_FILE.exists():
        state = default_state()
        try:
            _write_json_atomic(STATE_FILE, state)
        except OSError:
            pass
        return state
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return default_state()
        return {**default_state(), **data}
    except (OSError, json.JSONDecodeError):
        return default_state()


def read_state(prefer_cache: bool = True) -> dict[str, Any]:
    global _cached_state, _cached_state_ts
    if not _is_hud_process and prefer_cache:
        if _hud_client.ensure_connected():
            with _state_lock:
                if _cached_state is not None:
                    return dict(_cached_state)
        # Brief 50 ms cache even without live HUD to avoid hammering disk in batches
        with _state_lock:
            if _cached_state is not None and (time.monotonic() - _cached_state_ts) < 0.05:
                return dict(_cached_state)
    state = _read_state_disk()
    with _state_lock:
        _cached_state = dict(state)
        _cached_state_ts = time.monotonic()
    return state


def write_state(updates: dict[str, Any], persist: bool = True) -> dict[str, Any]:
    global _cached_state, _cached_state_ts
    if _is_hud_process:
        with _state_lock:
            base = dict(_cached_state) if _cached_state is not None else _read_state_disk()
            merged = {**default_state(), **base, **updates, "updated_at": time.time()}
            _cached_state = dict(merged)
            _cached_state_ts = time.monotonic()
        if persist:
            try:
                _write_json_atomic(STATE_FILE, merged)
            except OSError:
                pass
        return merged

    # Agent / client process: push instantly over IPC if HUD is live
    if _hud_client.send({"type": "set_state", "updates": updates}):
        with _state_lock:
            base = dict(_cached_state) if _cached_state is not None else default_state()
            merged = {**default_state(), **base, **updates, "updated_at": time.time()}
            _cached_state = dict(merged)
            _cached_state_ts = time.monotonic()
        return merged

    # Fallback: persist to disk when HUD is offline
    current = _read_state_disk()
    merged = {**default_state(), **current, **updates, "updated_at": time.time()}
    with _state_lock:
        _cached_state = dict(merged)
        _cached_state_ts = time.monotonic()
    if persist:
        try:
            _write_json_atomic(STATE_FILE, merged)
        except OSError:
            pass
    return merged


def push_cursor(
    x: int,
    y: int,
    label: str = "",
    duration_ms: int = 160,
    visible: bool = True,
) -> bool:
    return _hud_client.send(
        {
            "type": "cursor",
            "x": int(x),
            "y": int(y),
            "label": label,
            "duration_ms": int(max(0, min(duration_ms, 1500))),
            "visible": bool(visible),
        }
    )


def push_ripple(
    x: int,
    y: int,
    kind: str = "click",
    color: str = "",
    to_x: int = 0,
    to_y: int = 0,
    direction: str = "",
) -> bool:
    return _hud_client.send(
        {
            "type": "ripple",
            "x": int(x),
            "y": int(y),
            "kind": kind,
            "color": color,
            "to_x": int(to_x),
            "to_y": int(to_y),
            "direction": direction,
        }
    )


def mark_agent_input() -> None:
    """Stamp synthetic foreground input so mouse-move takeover doesn't self-pause."""
    write_state({"last_agent_input_at": time.time()}, persist=False)


def log_action(tool: str, args: dict[str, Any], result: str, verdict: str = "safe") -> None:
    _ensure_audit_thread()
    entry = {
        "ts": time.time(),
        "tool": tool,
        "args": _redact(args),
        "verdict": verdict,
        "result": result[:500],
    }
    line = json.dumps(entry, ensure_ascii=False) + "\n"
    try:
        _audit_q.put_nowait(line)
    except queue.Full:
        pass


def _redact(args: dict[str, Any]) -> dict[str, Any]:
    clean: dict[str, Any] = {}
    for k, v in args.items():
        if any(s in k.lower() for s in ("password", "secret", "token", "key")):
            clean[k] = "<redacted>"
        elif isinstance(v, str) and len(v) > 200:
            clean[k] = v[:200] + "..."
        else:
            clean[k] = v
    return clean


def check_text_safety(text: str) -> SafetyVerdict:
    for pat in HIGH_RISK_PATTERNS:
        if pat.search(text):
            return SafetyVerdict(
                level="confirm",
                reason=f"High-risk pattern matched ({pat.pattern}); pass confirm=True after user approval.",
            )
    return SafetyVerdict(level="safe", reason="ok")


def check_hotkey_safety(keys: list[str]) -> SafetyVerdict:
    norm = frozenset(k.strip().lower() for k in keys if k.strip())
    if norm in HIGH_RISK_HOTKEYS:
        return SafetyVerdict(
            level="confirm",
            reason=f"Disruptive hotkey ({'+'.join(sorted(norm))}) requires confirm=True after user approval.",
        )
    return SafetyVerdict(level="safe", reason="ok")


def ensure_can_act(require_do_mode: bool = True) -> tuple[bool, str]:
    state = read_state(prefer_cache=True)
    if state.get("stopped"):
        return False, "Stopped by kill switch (Escx2 or STOP button). Call skydive_resume() or click Resume."
    if state.get("mode") == "paused":
        return False, f"Paused ({state.get('reason') or 'user takeover'}). Call skydive_resume() or click Resume."
    if require_do_mode and state.get("mode") != "do":
        return False, "Currently in SHOW mode (read-only guidance). Switch to DO mode with skydive_set_mode('do') to act."
    return True, "ok"


def get_run_epoch() -> int:
    """Return the current monotonic hard-stop fence epoch."""
    return int(read_state(prefer_cache=True).get("run_epoch", 0))


def bump_run_epoch(updates: dict[str, Any] | None = None, persist: bool = True) -> dict[str, Any]:
    """Atomically increment run_epoch to invalidate every in-flight batch/action step."""
    cur_epoch = int(read_state(prefer_cache=False if _is_hud_process else True).get("run_epoch", 0))
    payload = dict(updates or {})
    payload["run_epoch"] = cur_epoch + 1
    return write_state(payload, persist=persist)


def check_fence(expected_epoch: int, require_do_mode: bool = True) -> tuple[bool, str]:
    """Deterministic hard-stop fence checked immediately before every dispatched input."""
    state = read_state(prefer_cache=True)
    cur_epoch = int(state.get("run_epoch", 0))
    if cur_epoch != expected_epoch:
        return False, f"Hard-stop fence tripped (epoch {expected_epoch} -> {cur_epoch}): {state.get('reason') or 'interrupted'}."
    if state.get("stopped"):
        return False, "Stopped by kill switch (Escx2 or STOP button). Call skydive_resume() or click Resume."
    if state.get("mode") == "paused":
        return False, f"Paused ({state.get('reason') or 'user takeover'}). Call skydive_resume() or click Resume."
    if require_do_mode and state.get("mode") != "do":
        return False, "Currently in SHOW mode (read-only guidance). Switch to DO mode with skydive_set_mode('do') to act."
    return True, "ok"


def capture_foreground_hwnd() -> int:
    """Return the OS foreground HWND so foreground escalations can restore it cleanly."""
    try:
        import ctypes

        return int(ctypes.windll.user32.GetForegroundWindow() or 0)
    except Exception:
        return 0


def restore_foreground_hwnd(hwnd: int) -> bool:
    """Best-effort focus restoration after a transient foreground escalation."""
    if not hwnd:
        return False
    try:
        import ctypes

        user32 = ctypes.windll.user32
        if int(user32.GetForegroundWindow() or 0) == hwnd:
            return True
        if user32.IsWindow(hwnd):
            return bool(user32.SetForegroundWindow(hwnd))
    except Exception:
        pass
    return False


def update_overlay(items: list[dict[str, Any]], replace: bool = True) -> None:
    if not _is_hud_process and _hud_client.send({"type": "annotate", "items": items, "replace": replace}):
        return
    payload = {"updated_at": time.time(), "items": items}
    try:
        _write_json_atomic(OVERLAY_FILE, payload)
    except OSError:
        pass


def clear_overlay() -> None:
    if not _is_hud_process and _hud_client.send({"type": "clear_annotations"}):
        return
    try:
        _write_json_atomic(OVERLAY_FILE, {"updated_at": time.time(), "items": []})
    except OSError:
        pass


def read_overlay() -> dict[str, Any]:
    if not OVERLAY_FILE.exists():
        return {"updated_at": 0.0, "items": []}
    try:
        return json.loads(OVERLAY_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"updated_at": 0.0, "items": []}

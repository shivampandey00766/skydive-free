"""Parallel background worker orchestrator & Privacy-Shielded PiP preview (Phase 5).

Capabilities:
1. `BackgroundOrchestrator`: per-PID serialized daemon queues enforcing strict
   `delivery_mode="background"` so multiple background apps can be driven without
   ever stealing foreground focus from your mouse/keyboard. Respects Phase 1's
   Privacy Shield and `run_epoch` hard-stop fence before every single job!
2. `PiPCapturer`: lightweight opt-in thumbnail feed (`288x162` JPEG, ~2 Hz, 0% CPU
   when off) capturing a target window rect through Phase 1 Privacy Shield into
   `logs/pip_preview.jpg` for sandboxed/virtual-desktop monitoring.
"""

from __future__ import annotations

import queue
import threading
import time
from pathlib import Path
from typing import Any

import cv2
import mss
import numpy as np

from src.cua_client import get_cua_client
from src.privacy import check_target_pid_privacy, check_text_or_field_privacy, redact_bgr_frame
from src.safety import (
    LOGS_DIR,
    check_fence,
    get_run_epoch,
    log_action,
    write_state,
)

PIP_FILE = LOGS_DIR / "pip_preview.jpg"


class BackgroundOrchestrator:
    """Runs background-only action queues per target PID in parallel."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._queues: dict[int, queue.Queue[dict[str, Any]]] = {}
        self._threads: dict[int, threading.Thread] = {}
        self._labels: dict[int, str] = {}
        self._results: dict[int, list[dict[str, Any]]] = {}
        self._completed = 0
        self._failed = 0
        self._cancelled = 0

    def _sync_badge(self) -> None:
        with self._lock:
            active_labels = [
                f"{self._labels.get(pid, f'pid:{pid}')}"
                for pid, q in self._queues.items()
                if not q.empty() or (pid in self._threads and self._threads[pid].is_alive())
            ]
        badge = ""
        if active_labels:
            shown = ", ".join(active_labels[:2])
            extra = f" +{len(active_labels) - 2}" if len(active_labels) > 2 else ""
            badge = f"bg: {shown}{extra}"
        write_state({"bg_label": badge}, persist=False)

    def enqueue(self, pid: int, action: dict[str, Any], app_label: str = "") -> dict[str, Any]:
        """Queue a single strict background action against `pid`."""
        epoch = get_run_epoch()
        ok, msg = check_fence(epoch, require_do_mode=True)
        if not ok:
            return {"ok": False, "blocked": True, "error": msg}

        wm = check_target_pid_privacy(pid)
        if wm.blocked:
            return {"ok": False, "blocked": True, "privacy_shield": True, "error": wm.reason}

        job = {
            "pid": int(pid),
            "action": dict(action),
            "epoch": epoch,
            "queued_at": time.time(),
        }
        with self._lock:
            q = self._queues.get(pid)
            if q is None:
                q = queue.Queue()
                self._queues[pid] = q
            if app_label:
                self._labels[pid] = str(app_label)[:18]
            elif pid not in self._labels:
                self._labels[pid] = f"pid:{pid}"
            q.put(job)
            qsize = q.qsize()
            th = self._threads.get(pid)
            if th is None or not th.is_alive():
                th = threading.Thread(target=self._worker, args=(pid,), name=f"skydive-bg-{pid}", daemon=True)
                self._threads[pid] = th
                th.start()
        self._sync_badge()
        return {"ok": True, "pid": pid, "queued": qsize, "app_label": self._labels.get(pid, "")}

    def _worker(self, pid: int) -> None:
        cua = get_cua_client()
        try:
            while True:
                with self._lock:
                    q = self._queues.get(pid)
                if q is None:
                    break
                try:
                    job = q.get(timeout=0.35)
                except queue.Empty:
                    break

                epoch = int(job["epoch"])
                ok, msg = check_fence(epoch, require_do_mode=True)
                if not ok:
                    with self._lock:
                        self._cancelled += 1
                        self._results.setdefault(pid, []).append({"ok": False, "blocked": True, "error": msg})
                    continue

                act = job["action"]
                op = str(act.get("op", "click")).lower()
                if op == "type":
                    pb, pr = check_text_or_field_privacy(pid, check_focused_uia=True)
                    if pb:
                        with self._lock:
                            self._cancelled += 1
                            self._results.setdefault(pid, []).append({"ok": False, "privacy_shield": True, "error": pr})
                        continue
                    res = cua.call("type_text", {"pid": pid, "text": str(act.get("text", "")), "delivery_mode": "background"})
                elif op == "scroll":
                    args: dict[str, Any] = {
                        "pid": pid,
                        "direction": str(act.get("direction", "down")),
                        "amount": int(act.get("amount", 4)),
                        "by": "line",
                        "delivery_mode": "background",
                    }
                    if act.get("window_id") is not None:
                        args["window_id"] = int(act["window_id"])
                    res = cua.call("scroll", args)
                elif op == "key":
                    res = cua.call("press_key", {"pid": pid, "key": str(act.get("key", "")), "delivery_mode": "background"})
                else:
                    args = {
                        "pid": pid,
                        "x": int(act.get("x", 0)),
                        "y": int(act.get("y", 0)),
                        "delivery_mode": "background",
                    }
                    if act.get("window_id") is not None:
                        args["window_id"] = int(act["window_id"])
                    res = cua.call("click", args)

                with self._lock:
                    if res.get("ok"):
                        self._completed += 1
                    else:
                        self._failed += 1
                    buf = self._results.setdefault(pid, [])
                    buf.append({"op": op, "ts": time.time(), **res})
                    if len(buf) > 20:
                        del buf[:-20]
                log_action("skydive_bg_worker", {"pid": pid, "op": op}, str(res)[:240])
        finally:
            self._sync_badge()

    def cancel(self, pid: int | None = None) -> dict[str, Any]:
        cleared = 0
        with self._lock:
            targets = [int(pid)] if pid is not None else list(self._queues.keys())
            for t in targets:
                q = self._queues.get(t)
                if not q:
                    continue
                while True:
                    try:
                        q.get_nowait()
                        cleared += 1
                        self._cancelled += 1
                    except queue.Empty:
                        break
        self._sync_badge()
        return {"ok": True, "cleared": cleared}

    def status(self) -> dict[str, Any]:
        with self._lock:
            queues = {
                str(pid): {
                    "label": self._labels.get(pid, f"pid:{pid}"),
                    "pending": q.qsize(),
                    "alive": bool(pid in self._threads and self._threads[pid].is_alive()),
                    "recent": list(self._results.get(pid, [])[-3:]),
                }
                for pid, q in self._queues.items()
            }
            return {
                "ok": True,
                "completed": self._completed,
                "failed": self._failed,
                "cancelled": self._cancelled,
                "workers": queues,
            }


def _find_window_rect(pid: int) -> tuple[int, int, int, int] | None:
    import win32gui
    import win32process

    found: list[tuple[int, int, int, int]] = []

    def cb(hwnd: int, _extra: Any) -> bool:
        if not win32gui.IsWindowVisible(hwnd) or win32gui.IsIconic(hwnd):
            return True
        try:
            _, wpid = win32process.GetWindowThreadProcessId(hwnd)
        except Exception:
            return True
        if wpid != pid:
            return True
        l, t, r, b = win32gui.GetWindowRect(hwnd)
        if (r - l) >= 100 and (b - t) >= 80:
            found.append((int(l), int(t), int(r), int(b)))
        return True

    try:
        win32gui.EnumWindows(cb, None)
    except Exception:
        return None
    if not found:
        return None
    found.sort(key=lambda rect: (rect[2] - rect[0]) * (rect[3] - rect[1]), reverse=True)
    return found[0]


def capture_pip_thumbnail(
    frame_bgr: np.ndarray,
    width: int = 288,
    height: int = 162,
    monitor_left: int = 0,
    monitor_top: int = 0,
) -> tuple[bytes, int]:
    """Redact via Privacy Shield and scale cleanly into a compact PiP JPEG."""
    clean, redacted = redact_bgr_frame(frame_bgr, monitor_left=monitor_left, monitor_top=monitor_top)
    thumb = cv2.resize(clean, (max(64, int(width)), max(36, int(height))), interpolation=cv2.INTER_AREA)
    ok, enc = cv2.imencode(".jpg", thumb, [int(cv2.IMWRITE_JPEG_QUALITY), 68])
    return (enc.tobytes() if ok else b""), redacted


class PiPCapturer:
    """Opt-in low-overhead (~2 Hz) PiP thumbnail feed for sandboxed/background apps."""

    def __init__(self) -> None:
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._pid: int | None = None
        self._last_path = ""
        self._last_ts = 0.0

    @property
    def active(self) -> bool:
        return self._thread is not None and self._thread.is_alive() and not self._stop.is_set()

    def start(self, pid: int, width: int = 288, height: int = 162, fps: float = 2.0) -> dict[str, Any]:
        self.stop()
        self._stop.clear()
        self._pid = int(pid)
        interval = max(0.25, 1.0 / max(0.5, min(6.0, fps)))
        self._thread = threading.Thread(
            target=self._loop, args=(int(pid), int(width), int(height), interval), name="skydive-pip", daemon=True
        )
        self._thread.start()
        return {"ok": True, "active": True, "pid": int(pid), "path": str(PIP_FILE), "fps": fps}

    def stop(self) -> dict[str, Any]:
        self._stop.set()
        th = self._thread
        if th and th.is_alive():
            th.join(timeout=0.5)
        self._thread = None
        return {"ok": True, "active": False}

    def _loop(self, pid: int, width: int, height: int, interval: float) -> None:
        with mss.mss() as sct:
            while not self._stop.is_set():
                rect = _find_window_rect(pid)
                if rect:
                    l, t, r, b = rect
                    try:
                        raw = sct.grab({"left": l, "top": t, "width": max(16, r - l), "height": max(16, b - t)})
                        arr = np.frombuffer(raw.bgra, dtype=np.uint8).reshape((raw.height, raw.width, 4))[:, :, :3]
                        jpg, _ = capture_pip_thumbnail(arr, width=width, height=height, monitor_left=l, monitor_top=t)
                        if jpg:
                            tmp = PIP_FILE.with_suffix(".jpg.tmp")
                            tmp.write_bytes(jpg)
                            tmp.replace(PIP_FILE)
                            self._last_path = str(PIP_FILE)
                            self._last_ts = time.time()
                    except Exception:
                        pass
                time.sleep(interval)

    def status(self) -> dict[str, Any]:
        return {"ok": True, "active": self.active, "pid": self._pid, "path": self._last_path, "updated_at": self._last_ts}


_shared_bg = BackgroundOrchestrator()
_shared_pip = PiPCapturer()


def get_bg_orchestrator() -> BackgroundOrchestrator:
    return _shared_bg


def get_pip_capturer() -> PiPCapturer:
    return _shared_pip

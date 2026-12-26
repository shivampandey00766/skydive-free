"""Interactive 'Teach Me' step verifier for SHOW mode (Phase 2).

Draws step-by-step guidance annotations on the overlay and watches lightly
(~8-10 Hz ROI-only check, tiny CPU footprint) for either a real user click inside
the target bounds or a small pixel change in the target ROI. On completion it
triggers a crisp emerald ripple and advances straight to the next step!
Respects Phase 1's hard-stop `run_epoch` fence so STOP/Escx2 halts immediately.
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import threading
import time
from typing import Any

import cv2
import mss
import numpy as np

from src.safety import (
    get_hud_client,
    get_run_epoch,
    push_cursor,
    push_ripple,
    read_state,
    write_state,
)

VK_LBUTTON = 0x01


class _POINT(ctypes.Structure):
    _fields_ = [("x", wt.LONG), ("y", wt.LONG)]


class TutorRunner:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._status: dict[str, Any] = {"active": False, "current": 0, "total": 0, "completed": False, "steps": []}

    def status(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._status)

    def stop(self) -> dict[str, Any]:
        self._stop.set()
        th = self._thread
        if th and th.is_alive():
            th.join(timeout=0.5)
        with self._lock:
            self._status = {**self._status, "active": False}
        get_hud_client().send({"type": "clear_annotations"})
        write_state({"batch_progress": None, "action_label": ""}, persist=False)
        return self.status()

    def start(self, steps: list[dict[str, Any]], poll_hz: float = 10.0) -> dict[str, Any]:
        if not steps:
            return {"ok": False, "error": "Provide at least 1 tutorial step."}
        self.stop()
        self._stop.clear()
        clean_steps = [dict(s) for s in steps if isinstance(s, dict)]
        start_epoch = get_run_epoch()
        write_state({"mode": "show", "stopped": False, "status_text": "Teach Me · SHOW"}, persist=False)
        with self._lock:
            self._status = {
                "active": True,
                "current": 1,
                "total": len(clean_steps),
                "completed": False,
                "current_label": str(clean_steps[0].get("label", "Step 1")),
                "epoch": start_epoch,
                "steps": clean_steps,
            }
        self._thread = threading.Thread(
            target=self._run,
            args=(clean_steps, start_epoch, max(0.05, 1.0 / max(1.0, poll_hz))),
            name="skydive-tutor",
            daemon=True,
        )
        self._thread.start()
        return {"ok": True, **self.status()}

    def _draw_step(self, step: dict[str, Any], idx: int, total: int) -> None:
        x = int(step.get("x", 0))
        y = int(step.get("y", 0))
        w = max(24, int(step.get("w", 120)))
        h = max(24, int(step.get("h", 44)))
        label = str(step.get("label", f"Step {idx}"))
        cx, cy = x + w // 2, y + h // 2
        now = time.time()
        items: list[dict[str, Any]] = [
            {
                "kind": "box",
                "x": x,
                "y": y,
                "w": w,
                "h": h,
                "label": f"Step {idx}/{total}: {label}",
                "color": "#4285F4",
                "created_at": now,
                "expires_at": now + 180.0,
            },
            {
                "kind": "ghost_step",
                "x": max(18, x - 20),
                "y": max(18, y - 10),
                "step_num": idx,
                "color": "#4285F4",
                "created_at": now,
                "expires_at": now + 180.0,
            },
        ]
        # Add subtle curved pointer arrow when target isn't right at left margin
        if x > 140:
            items.append(
                {
                    "kind": "arrow",
                    "x": max(24, x - 110),
                    "y": max(40, cy - 30),
                    "to_x": x - 8,
                    "to_y": cy,
                    "label": "",
                    "color": "#38BDF8",
                    "created_at": now,
                    "expires_at": now + 180.0,
                }
            )
        get_hud_client().send({"type": "annotate", "items": items, "replace": True})
        push_cursor(cx, cy, label=f"Step {idx}", duration_ms=180)
        write_state(
            {"batch_progress": {"current": idx, "total": total, "label": f"Teach: {label}"}},
            persist=False,
        )

    def _run(self, steps: list[dict[str, Any]], start_epoch: int, interval: float) -> None:
        user32 = ctypes.WinDLL("user32")
        user32.GetCursorPos.argtypes = [ctypes.POINTER(wt.POINT)]
        user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
        user32.GetAsyncKeyState.restype = ctypes.c_short
        pt = wt.POINT()
        was_down = False
        total = len(steps)

        try:
            with mss.mss() as sct:
                for idx, step in enumerate(steps, start=1):
                    if self._stop.is_set():
                        return
                    if int(read_state().get("run_epoch", 0)) != start_epoch:
                        return
                    with self._lock:
                        self._status["current"] = idx
                        self._status["current_label"] = str(step.get("label", f"Step {idx}"))
                    self._draw_step(step, idx, total)

                    x = int(step.get("x", 0))
                    y = int(step.get("y", 0))
                    w = max(24, int(step.get("w", 120)))
                    h = max(24, int(step.get("h", 44)))
                    verify = str(step.get("verify", "click_or_diff")).lower()
                    timeout_s = max(3.0, min(180.0, float(step.get("timeout_sec", 60.0))))
                    diff_thresh = float(step.get("diff_threshold", 9.0))
                    roi = {"left": max(0, x), "top": max(0, y), "width": w, "height": h}

                    baseline: np.ndarray | None = None
                    if verify in ("diff", "click_or_diff"):
                        try:
                            raw = sct.grab(roi)
                            baseline = cv2.cvtColor(np.frombuffer(raw.bgra, dtype=np.uint8).reshape((raw.height, raw.width, 4)), cv2.COLOR_BGRA2GRAY)
                        except Exception:
                            baseline = None

                    deadline = time.monotonic() + timeout_s
                    completed_step = False
                    while not self._stop.is_set() and time.monotonic() < deadline:
                        if int(read_state().get("run_epoch", 0)) != start_epoch:
                            return
                        st = read_state()
                        if st.get("stopped"):
                            return

                        # 1. Detect real click inside target box
                        down = bool(user32.GetAsyncKeyState(VK_LBUTTON) & 0x8000)
                        if verify in ("click", "click_or_diff") and down and not was_down:
                            user32.GetCursorPos(ctypes.byref(pt))
                            if x - 6 <= pt.x <= x + w + 6 and y - 6 <= pt.y <= y + h + 6:
                                completed_step = True
                                was_down = down
                                break
                        was_down = down

                        # 2. Detect visual ROI change (lightweight grayscale MAD)
                        if verify in ("diff", "click_or_diff") and baseline is not None:
                            try:
                                raw = sct.grab(roi)
                                cur = cv2.cvtColor(np.frombuffer(raw.bgra, dtype=np.uint8).reshape((raw.height, raw.width, 4)), cv2.COLOR_BGRA2GRAY)
                                if cur.shape == baseline.shape:
                                    mad = float(np.mean(np.abs(cur.astype(np.float32) - baseline.astype(np.float32))))
                                    if mad >= diff_thresh:
                                        completed_step = True
                                        break
                            except Exception:
                                pass

                        time.sleep(interval)

                    if not completed_step:
                        with self._lock:
                            self._status = {**self._status, "active": False, "timed_out_at": idx}
                        return

                    # Celebrate completion cleanly!
                    push_ripple(x + w // 2, y + h // 2, kind="double", color="#32C875")
                    time.sleep(0.28)

                with self._lock:
                    self._status = {**self._status, "active": False, "completed": True}
                get_hud_client().send({"type": "clear_annotations"})
                write_state({"batch_progress": None, "status_text": "Teach Me · done!"}, persist=False)
        finally:
            with self._lock:
                self._status["active"] = False
            if int(read_state().get("run_epoch", 0)) == start_epoch:
                write_state({"batch_progress": None}, persist=False)


_shared_tutor = TutorRunner()


def get_tutor() -> TutorRunner:
    return _shared_tutor

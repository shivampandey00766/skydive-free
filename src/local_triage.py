"""Hybrid local visual triage (OpenCV template matching & ROI change waits, Phase 3).

Runs locally in milliseconds with zero cloud/LLM tokens and minimal CPU so agents
never blind-sleep or spend vision calls just to check whether a button appeared
or a window finished updating.
"""

from __future__ import annotations

import time
from typing import Any

import cv2
import mss
import numpy as np

from src.privacy import redact_bgr_frame
from src.safety import check_fence, get_run_epoch


def find_template_in_frame(
    frame_bgr: np.ndarray,
    template_bgr: np.ndarray,
    threshold: float = 0.80,
    region: tuple[int, int, int, int] | None = None,
) -> dict[str, Any]:
    """Locate `template_bgr` inside `frame_bgr` using normalized cross-correlation."""
    t0 = time.perf_counter()
    offset_x, offset_y = 0, 0
    hay = frame_bgr
    if region is not None:
        rx, ry, rw, rh = [int(v) for v in region]
        h, w = frame_bgr.shape[:2]
        x0, y0 = max(0, rx), max(0, ry)
        x1, y1 = min(w, rx + max(1, rw)), min(h, ry + max(1, rh))
        hay = frame_bgr[y0:y1, x0:x1]
        offset_x, offset_y = x0, y0

    th, tw = template_bgr.shape[:2]
    hh, hw = hay.shape[:2]
    if th > hh or tw > hw or th < 2 or tw < 2:
        return {"ok": False, "found": False, "score": 0.0, "error": "Template larger than search region"}

    hay_g = cv2.cvtColor(hay, cv2.COLOR_BGR2GRAY)
    tpl_g = cv2.cvtColor(template_bgr, cv2.COLOR_BGR2GRAY)
    res = cv2.matchTemplate(hay_g, tpl_g, cv2.TM_CCOEFF_NORMED)
    _, max_val, _, max_loc = cv2.minMaxLoc(res)
    score = float(max_val)
    found = score >= float(threshold)
    x = int(max_loc[0] + offset_x)
    y = int(max_loc[1] + offset_y)
    return {
        "ok": True,
        "found": found,
        "score": round(score, 4),
        "bounds": [x, y, x + tw, y + th] if found else None,
        "center": [x + tw // 2, y + th // 2] if found else None,
        "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
    }


def find_template_on_screen(
    template_path: str,
    threshold: float = 0.80,
    region: tuple[int, int, int, int] | None = None,
    monitor: int = 1,
) -> dict[str, Any]:
    tpl = cv2.imread(template_path, cv2.IMREAD_COLOR)
    if tpl is None:
        return {"ok": False, "found": False, "error": f"Could not load template: {template_path}"}
    with mss.mss() as sct:
        idx = monitor if 0 <= monitor < len(sct.monitors) else 1
        mon = sct.monitors[idx]
        raw = sct.grab(mon)
        arr = np.frombuffer(raw.bgra, dtype=np.uint8).reshape((raw.height, raw.width, 4))[:, :, :3]
        arr, _ = redact_bgr_frame(arr, monitor_left=int(mon.get("left", 0)), monitor_top=int(mon.get("top", 0)))
    return find_template_in_frame(arr, tpl, threshold=threshold, region=region)


def wait_for_region_change(
    x: int,
    y: int,
    w: int,
    h: int,
    timeout_ms: int = 2000,
    diff_threshold: float = 4.5,
    poll_ms: int = 40,
) -> dict[str, Any]:
    """Wait until a screen region changes beyond `diff_threshold` (or hard-stop trips)."""
    t0 = time.perf_counter()
    epoch = get_run_epoch()
    roi = {"left": max(0, int(x)), "top": max(0, int(y)), "width": max(8, int(w)), "height": max(8, int(h))}
    deadline = time.monotonic() + max(50, min(15000, int(timeout_ms))) / 1000.0
    sleep_s = max(0.015, min(0.2, int(poll_ms) / 1000.0))

    with mss.mss() as sct:
        raw0 = sct.grab(roi)
        base = cv2.cvtColor(np.frombuffer(raw0.bgra, dtype=np.uint8).reshape((raw0.height, raw0.width, 4)), cv2.COLOR_BGRA2GRAY)
        while time.monotonic() < deadline:
            ok_ep, msg_ep = check_fence(epoch, require_do_mode=False)
            if not ok_ep:
                return {"ok": False, "changed": False, "blocked": True, "error": msg_ep}
            time.sleep(sleep_s)
            raw = sct.grab(roi)
            cur = cv2.cvtColor(np.frombuffer(raw.bgra, dtype=np.uint8).reshape((raw.height, raw.width, 4)), cv2.COLOR_BGRA2GRAY)
            if cur.shape == base.shape:
                mad = float(np.mean(cv2.absdiff(cur, base)))
                if mad >= float(diff_threshold):
                    return {
                        "ok": True,
                        "changed": True,
                        "mad": round(mad, 3),
                        "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1),
                    }
    return {
        "ok": True,
        "changed": False,
        "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1),
    }


def wait_for_region_stable(
    x: int,
    y: int,
    w: int,
    h: int,
    quiet_ms: int = 280,
    timeout_ms: int = 2500,
    diff_threshold: float = 1.8,
) -> dict[str, Any]:
    """Wait until animations/loading inside an ROI settle for `quiet_ms`."""
    t0 = time.perf_counter()
    roi = {"left": max(0, int(x)), "top": max(0, int(y)), "width": max(8, int(w)), "height": max(8, int(h))}
    deadline = time.monotonic() + max(100, min(15000, int(timeout_ms))) / 1000.0
    quiet_s = max(0.08, int(quiet_ms) / 1000.0)
    last_change = time.monotonic()

    with mss.mss() as sct:
        raw0 = sct.grab(roi)
        prev = cv2.cvtColor(np.frombuffer(raw0.bgra, dtype=np.uint8).reshape((raw0.height, raw0.width, 4)), cv2.COLOR_BGRA2GRAY)
        while time.monotonic() < deadline:
            time.sleep(0.04)
            raw = sct.grab(roi)
            cur = cv2.cvtColor(np.frombuffer(raw.bgra, dtype=np.uint8).reshape((raw.height, raw.width, 4)), cv2.COLOR_BGRA2GRAY)
            if cur.shape == prev.shape and float(np.mean(cv2.absdiff(cur, prev))) >= diff_threshold:
                last_change = time.monotonic()
            prev = cur
            if (time.monotonic() - last_change) >= quiet_s:
                return {"ok": True, "stable": True, "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1)}
    return {"ok": True, "stable": False, "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1)}

"""Event-driven Smart Vision gate for Antigravity Skydive (Phase 3).

Prevents burning cloud/vision tokens on unchanged desktops:
- Downscales each frame to a tiny 320px grayscale thumb (<0.5 ms CPU).
- Computes mean absolute diff (MAD) + dirty-contour bounding box.
- Emits NOTHING when screen is static (`changed=False, send_frame=False`).
- Crops tightly around the active dirty ROI when change covers <55% of display.
- Always applies Phase 1 Privacy Shield redaction before encoding JPEG bytes.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from typing import Any

import cv2
import numpy as np

from src.privacy import redact_bgr_frame


@dataclass
class VisionResult:
    changed: bool
    send_frame: bool
    mad: float
    changed_ratio: float
    mode: str  # "skip" | "roi" | "full"
    roi: tuple[int, int, int, int]  # x, y, w, h in original frame pixels
    width: int
    height: int
    redacted_regions: int
    jpeg_bytes: bytes
    compute_ms: float


class SmartVisionGate:
    """Thread-safe stateful frame differ with adaptive ROI cropping."""

    def __init__(
        self,
        mad_threshold: float = 1.6,
        pixel_delta: int = 16,
        roi_max_fraction: float = 0.55,
        roi_padding: int = 36,
        max_width: int = 1280,
        quality: int = 72,
        thumb_width: int = 320,
    ) -> None:
        self.mad_threshold = float(mad_threshold)
        self.pixel_delta = int(pixel_delta)
        self.roi_max_fraction = float(roi_max_fraction)
        self.roi_padding = int(roi_padding)
        self.max_width = int(max_width)
        self.quality = max(25, min(95, int(quality)))
        self.thumb_width = max(80, int(thumb_width))
        self._lock = threading.Lock()
        self._prev_gray: np.ndarray | None = None
        self.frames_seen = 0
        self.frames_skipped = 0
        self.frames_roi = 0
        self.frames_full = 0

    def reset(self) -> None:
        with self._lock:
            self._prev_gray = None

    def stats(self) -> dict[str, Any]:
        with self._lock:
            return {
                "frames_seen": self.frames_seen,
                "frames_skipped": self.frames_skipped,
                "frames_roi": self.frames_roi,
                "frames_full": self.frames_full,
                "saved_ratio": round(self.frames_skipped / max(1, self.frames_seen), 3),
            }

    def evaluate(
        self,
        frame_bgr: np.ndarray,
        monitor_left: int = 0,
        monitor_top: int = 0,
        force: bool = False,
        apply_privacy: bool = True,
    ) -> VisionResult:
        t0 = time.perf_counter()
        orig_h, orig_w = frame_bgr.shape[:2]

        # Build lightweight grayscale thumbnail for sub-ms change detection
        scale = min(1.0, self.thumb_width / float(max(1, orig_w)))
        tw = max(1, int(round(orig_w * scale)))
        th = max(1, int(round(orig_h * scale)))
        small_bgr = cv2.resize(frame_bgr, (tw, th), interpolation=cv2.INTER_AREA) if scale < 1.0 else frame_bgr
        gray = cv2.cvtColor(small_bgr, cv2.COLOR_BGR2GRAY)

        with self._lock:
            self.frames_seen += 1
            prev = self._prev_gray
            self._prev_gray = gray

            if prev is None or prev.shape != gray.shape or force:
                mad = 255.0 if prev is None else float(np.mean(cv2.absdiff(gray, prev)))
                mode = "full"
                roi = (0, 0, orig_w, orig_h)
                changed_ratio = 1.0
                self.frames_full += 1
            else:
                diff = cv2.absdiff(gray, prev)
                mad = float(np.mean(diff))
                if mad < self.mad_threshold:
                    self.frames_skipped += 1
                    return VisionResult(
                        changed=False,
                        send_frame=False,
                        mad=round(mad, 3),
                        changed_ratio=0.0,
                        mode="skip",
                        roi=(0, 0, 0, 0),
                        width=0,
                        height=0,
                        redacted_regions=0,
                        jpeg_bytes=b"",
                        compute_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                    )
                _, mask = cv2.threshold(diff, self.pixel_delta, 255, cv2.THRESH_BINARY)
                nz = cv2.findNonZero(mask)
                if nz is None:
                    self.frames_skipped += 1
                    return VisionResult(
                        changed=False,
                        send_frame=False,
                        mad=round(mad, 3),
                        changed_ratio=0.0,
                        mode="skip",
                        roi=(0, 0, 0, 0),
                        width=0,
                        height=0,
                        redacted_regions=0,
                        jpeg_bytes=b"",
                        compute_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                    )
                bx, by, bw, bh = cv2.boundingRect(nz)
                changed_ratio = float(bw * bh) / float(max(1, tw * th))
                if changed_ratio <= self.roi_max_fraction:
                    inv = 1.0 / scale
                    rx0 = max(0, int(bx * inv) - self.roi_padding)
                    ry0 = max(0, int(by * inv) - self.roi_padding)
                    rx1 = min(orig_w, int((bx + bw) * inv) + self.roi_padding)
                    ry1 = min(orig_h, int((by + bh) * inv) + self.roi_padding)
                    roi = (rx0, ry0, max(16, rx1 - rx0), max(16, ry1 - ry0))
                    mode = "roi"
                    self.frames_roi += 1
                else:
                    roi = (0, 0, orig_w, orig_h)
                    mode = "full"
                    self.frames_full += 1

        # Redact denied windows BEFORE cropping/encoding any bytes
        work = frame_bgr
        redacted = 0
        if apply_privacy:
            work, redacted = redact_bgr_frame(work, monitor_left=monitor_left, monitor_top=monitor_top)

        if mode == "roi":
            rx, ry, rw, rh = roi
            work = work[ry : ry + rh, rx : rx + rw]

        out_h, out_w = work.shape[:2]
        if self.max_width > 0 and out_w > self.max_width:
            r = self.max_width / float(out_w)
            out_w = self.max_width
            out_h = max(1, int(round(out_h * r)))
            work = cv2.resize(work, (out_w, out_h), interpolation=cv2.INTER_LINEAR)

        ok, enc = cv2.imencode(".jpg", work, [int(cv2.IMWRITE_JPEG_QUALITY), self.quality])
        jpg = enc.tobytes() if ok else b""
        return VisionResult(
            changed=True,
            send_frame=bool(jpg),
            mad=round(mad, 3),
            changed_ratio=round(changed_ratio, 3),
            mode=mode,
            roi=roi,
            width=out_w,
            height=out_h,
            redacted_regions=redacted,
            jpeg_bytes=jpg,
            compute_ms=round((time.perf_counter() - t0) * 1000.0, 2),
        )


_shared_gate = SmartVisionGate()


def get_vision_gate() -> SmartVisionGate:
    return _shared_gate

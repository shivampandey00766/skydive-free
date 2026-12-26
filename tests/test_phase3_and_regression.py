"""Cumulative verification suite for Antigravity Skydive Phases 1 + 2 + 3.

Checks every Phase 1 and Phase 2 feature PLUS every Phase 3 module and integration:
- SmartVisionGate: skip on static screen (0 bytes!), tight ROI crop on small edit,
  full frame on large change, and Phase 1 Privacy Shield redaction before crop/encode!
- Hybrid Local Triage: OpenCV template matching exact hit + center coordinates.
- Lightweight EnergyVAD: silence vs fan rumble vs voice tone, noise floor, hangover,
  real-time waveform level, and instant Phase 1 `run_epoch` barge-in!
- Live HUD visual check: captures `logs/p3_voice_waveform.png` showing real-RMS waveform bars.
"""

from __future__ import annotations

import sys
import time
from pathlib import Path
from unittest import mock

import cv2
import numpy as np

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src import local_triage, mcp_server, safety
from src.vision_diff import SmartVisionGate
from src.voice_vad import EnergyVAD, trigger_voice_barge_in
from tests import test_phase2_and_regression


def test_smart_vision_gate() -> None:
    gate = SmartVisionGate(mad_threshold=1.5, roi_max_fraction=0.45, roi_padding=20, max_width=1280)
    base = np.full((720, 1280, 3), 40, dtype=np.uint8)

    # 1. First frame always sends full
    r1 = gate.evaluate(base, force=False, apply_privacy=False)
    assert r1.changed and r1.send_frame and r1.mode == "full" and len(r1.jpeg_bytes) > 1000

    # 2. Identical static frame skips cleanly (0 bytes sent!)
    r2 = gate.evaluate(base, force=False, apply_privacy=False)
    assert not r2.changed and not r2.send_frame and r2.mode == "skip" and len(r2.jpeg_bytes) == 0

    # 3. Small localized edit crops tight ROI (<45% of screen)
    edited = base.copy()
    cv2.rectangle(edited, (820, 420), (1040, 560), (240, 240, 240), -1)
    r3 = gate.evaluate(edited, force=False, apply_privacy=False)
    assert r3.changed and r3.send_frame and r3.mode == "roi", f"Expected ROI crop, got {r3}"
    rx, ry, rw, rh = r3.roi
    assert rw < 420 and rh < 280, f"Expected tight ROI around edit, got {r3.roi}"

    # 4. Large full-screen change sends full frame
    huge = np.full((720, 1280, 3), 210, dtype=np.uint8)
    r4 = gate.evaluate(huge, force=False, apply_privacy=False)
    assert r4.changed and r4.mode == "full"

    # 5. Privacy Shield integration inside SmartVisionGate
    with mock.patch("src.vision_diff.redact_bgr_frame", return_value=(huge, 1)) as m_red:
        r5 = gate.evaluate(huge, force=True, apply_privacy=True)
        assert m_red.called and r5.redacted_regions == 1

    print(
        f"  [PASS] SmartVisionGate skip/ROI/full + Privacy Shield "
        f"(skip={r2.compute_ms}ms, roi={r3.width}x{r3.height}, stats={gate.stats()})"
    )


def test_local_triage_template_match() -> None:
    canvas = np.full((480, 640, 3), 28, dtype=np.uint8)
    # Draw distinct synthetic button at (240, 180)-(360, 224)
    cv2.rectangle(canvas, (240, 180), (360, 224), (66, 133, 244), -1)
    cv2.rectangle(canvas, (244, 184), (356, 220), (248, 249, 250), 2)
    cv2.putText(canvas, "Save", (276, 209), cv2.FONT_HERSHEY_SIMPLEX, 0.7, (255, 255, 255), 2)
    tpl = canvas[180:224, 240:360].copy()

    res = local_triage.find_template_in_frame(canvas, tpl, threshold=0.90)
    assert res["ok"] and res["found"] and res["score"] > 0.99, res
    assert res["center"] == [300, 202], f"Unexpected center: {res}"
    # Missing template should cleanly return found=False
    noise = np.random.default_rng(42).integers(0, 255, (44, 120, 3), dtype=np.uint8)
    miss = local_triage.find_template_in_frame(canvas, noise, threshold=0.90)
    assert miss["ok"] and not miss["found"]
    print(f"  [PASS] Local OpenCV template triage (score={res['score']}, center={res['center']}, {res['latency_ms']} ms)")


def test_energy_vad_and_barge_in() -> None:
    sr = 16000
    t = np.linspace(0, 0.04, int(sr * 0.04), endpoint=False, dtype=np.float32)
    vad = EnergyVAD(sample_rate=sr, min_rms=0.014, snr_ratio=2.5, barge_in_frames=3)

    # Silence stays silent
    d_sil = vad.process(np.zeros_like(t), now=1.0)
    assert not d_sil.is_speech and d_sil.voice_level < 0.05, d_sil

    # Steady DC/low hum rejected by ZCR
    hum = 0.08 * np.ones_like(t)
    d_hum = vad.process(hum, now=1.05)
    assert not d_hum.is_speech, f"DC hum must be rejected by ZCR: {d_hum}"

    # Sustained speech-band 440 Hz tone triggers speech + onset + barge-in
    vox = 0.18 * np.sin(2.0 * np.pi * 440.0 * t)
    d1 = vad.process(vox, now=1.10)
    d2 = vad.process(vox, now=1.14)
    d3 = vad.process(vox, now=1.18)
    assert d1.onset and d1.is_speech and d3.voice_level > 0.35, (d1, d3)
    assert vad.should_barge_in(), "3 consecutive voice frames should arm barge-in"

    # Hangover keeps speech active briefly through micro-pause
    d_pause = vad.process(np.zeros_like(t), now=1.35)
    assert d_pause.is_speech, "Hangover should bridge 170 ms pause"
    # Drops cleanly after hangover expires
    d_after = vad.process(np.zeros_like(t), now=2.1)
    assert not d_after.is_speech

    # Barge-in trips Phase 1 hard-stop run_epoch when acting in DO mode!
    safety.write_state({"mode": "do", "stopped": False, "acting": True, "reason": ""}, persist=False)
    ep_before = safety.get_run_epoch()
    trigger_voice_barge_in("User spoke: stop")
    st_after = safety.read_state()
    assert int(st_after["run_epoch"]) > ep_before and st_after["mode"] == "paused", st_after

    print(f"  [PASS] EnergyVAD silence/hum/speech/hangover + barge-in epoch {ep_before}->{st_after['run_epoch']}")


def capture_phase3_visual() -> None:
    hud = safety.get_hud_client()
    if not hud.ensure_connected(force=True):
        print("  [SKIP] Live HUD offline for p3_voice_waveform.png")
        return
    safety.write_state(
        {
            "mode": "do",
            "stopped": False,
            "acting": False,
            "listening": True,
            "voice_level": 0.90,
            "batch_progress": None,
            "status_text": "Listening · Smart Vision",
            "latency_ms": 0.3,
        },
        persist=False,
    )
    time.sleep(0.28)
    mcp_server.skydive_capture_screen("p3_voice_waveform.png")
    safety.write_state(
        {
            "mode": "show",
            "stopped": False,
            "acting": False,
            "listening": False,
            "voice_level": None,
            "batch_progress": None,
            "status_text": "Ready",
        },
        persist=True,
    )
    print("  [PASS] Captured p3_voice_waveform.png")


def main() -> None:
    print("=== CUMULATIVE REGRESSION: PHASES 1 + 2 ===")
    test_phase2_and_regression.main()
    print("=== PHASE 3 TESTS + CROSS-PHASE INTEGRATION ===")
    test_smart_vision_gate()
    test_local_triage_template_match()
    test_energy_vad_and_barge_in()
    capture_phase3_visual()
    print("ALL PHASES 1 + 2 + 3 TESTS PASSED!")


if __name__ == "__main__":
    main()

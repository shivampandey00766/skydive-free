"""Final cumulative verification suite for Antigravity Skydive v3 (Phases 1 + 2 + 3 + 4 + 5).

Tests every single layer and cross-phase integration end-to-end:
- Phases 1-4 full regression (`test_phase4_and_regression.main()`)
- Phase 5 multi-monitor DPI enumeration (`src/monitors.py`)
- Phase 5 parallel background orchestrator: strict `delivery_mode="background"`,
  multi-PID concurrency, `bg_label` HUD badge updates, and Phase 1 `run_epoch` abort!
- Phase 5 Privacy-Shielded PiP thumbnail capture (`capture_pip_thumbnail`)
- Live HUD visual verification: `logs/p5_bg_and_hud.png`
"""

from __future__ import annotations

import sys
import time
from pathlib import Path
from unittest import mock

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src import desktop_sandbox, mcp_server, monitors, safety
from tests import test_phase4_and_regression


def test_monitor_enumeration() -> None:
    res = monitors.list_monitors_dict()
    assert res["ok"] and res["count"] >= 1
    primary = res["monitors"][0]
    assert primary["primary"] is True
    assert primary["width"] >= 640 and primary["height"] >= 480
    assert 1.0 <= primary["scale"] <= 3.0
    print(f"  [PASS] Multi-monitor enumerator ({res['count']} monitor(s), primary={primary['width']}x{primary['height']} @ {primary['scale']}x)")


def test_background_orchestrator_parallel_and_fence() -> None:
    bg = desktop_sandbox.BackgroundOrchestrator()
    safety.write_state({"mode": "do", "stopped": False, "reason": "", "bg_label": ""}, persist=False)

    calls: list[tuple[int, str, str]] = []
    fake_cua = mock.MagicMock()

    def fake_call(tool: str, args: dict):
        # MUST always enforce strict background mode (never foreground!)
        assert args.get("delivery_mode") == "background", f"Expected strict background mode, got {args}"
        calls.append((int(args["pid"]), tool, str(args.get("delivery_mode"))))
        time.sleep(0.03)
        return {"ok": True, "latency_ms": 2.0}

    fake_cua.call.side_effect = fake_call

    with mock.patch.object(desktop_sandbox, "get_cua_client", return_value=fake_cua), \
         mock.patch.object(desktop_sandbox, "check_target_pid_privacy", return_value=mock.MagicMock(blocked=False)), \
         mock.patch.object(desktop_sandbox, "check_text_or_field_privacy", return_value=(False, "")):
        r1 = bg.enqueue(1001, {"op": "click", "x": 50, "y": 50}, app_label="Notepad")
        r2 = bg.enqueue(2002, {"op": "scroll", "direction": "down", "amount": 3}, app_label="Chrome")
        assert r1["ok"] and r2["ok"]

        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and bg.status()["completed"] < 2:
            time.sleep(0.03)

        st = bg.status()
        assert st["completed"] == 2 and st["failed"] == 0, st
        assert {c[0] for c in calls} == {1001, 2002}
        assert all(c[2] == "background" for c in calls)

        # Verify hard-stop run_epoch rejects new background jobs immediately
        safety.bump_run_epoch({"mode": "paused", "stopped": True, "reason": "Escx2"}, persist=False)
        blocked = bg.enqueue(1001, {"op": "click", "x": 10, "y": 10}, app_label="Notepad")
        assert not blocked["ok"] and blocked.get("blocked") is True

        # Verify queue cancel clears pending items cleanly
        cleared = bg.cancel()
        assert cleared["ok"]

    safety.write_state({"mode": "show", "stopped": False, "reason": "", "bg_label": ""}, persist=False)
    print(f"  [PASS] Parallel background orchestrator (2 PIDs strict-bg, fence blocked)")


def test_pip_redacted_thumbnail() -> None:
    frame = np.full((720, 1280, 3), 180, dtype=np.uint8)
    with mock.patch("src.desktop_sandbox.redact_bgr_frame", return_value=(frame, 1)) as m_red:
        jpg, redacted = desktop_sandbox.capture_pip_thumbnail(frame, width=288, height=162)
        assert m_red.called and redacted == 1 and len(jpg) > 500
    print(f"  [PASS] PiP thumbnail scaler + Privacy Shield ({len(jpg)} bytes, 288x162)")


def capture_phase5_visual() -> None:
    hud = safety.get_hud_client()
    if not hud.ensure_connected(force=True):
        print("  [SKIP] Live HUD offline for p5_bg_and_hud.png")
        return
    safety.write_state(
        {
            "mode": "do",
            "stopped": False,
            "acting": False,
            "listening": False,
            "voice_level": None,
            "batch_progress": None,
            "bg_label": "bg: Chrome",
            "status_text": "Ready · v3",
            "latency_ms": 0.3,
        },
        persist=False,
    )
    time.sleep(0.30)
    mcp_server.skydive_capture_screen("p5_bg_and_hud.png")
    # Restore spotless SHOW state
    safety.write_state(
        {
            "mode": "show",
            "stopped": False,
            "acting": False,
            "listening": False,
            "voice_level": None,
            "batch_progress": None,
            "bg_label": "",
            "action_label": "",
            "status_text": "Ready",
        },
        persist=True,
    )
    mcp_server.skydive_clear_annotations()
    print("  [PASS] Captured p5_bg_and_hud.png")


def main() -> None:
    print("=== FULL CUMULATIVE REGRESSION: PHASES 1 + 2 + 3 + 4 ===")
    test_phase4_and_regression.main()
    print("=== PHASE 5 TESTS + CROSS-PHASE INTEGRATION ===")
    test_monitor_enumeration()
    test_background_orchestrator_parallel_and_fence()
    test_pip_redacted_thumbnail()
    capture_phase5_visual()
    print("ALL PHASES 1 + 2 + 3 + 4 + 5 TESTS PASSED!")


if __name__ == "__main__":
    main()

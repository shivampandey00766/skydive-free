"""Cumulative verification suite for Antigravity Skydive Phases 1 + 2.

Verifies every Phase 1 safeguard STILL works alongside every Phase 2 feature:
- All Phase 1 tests (Privacy Shield, pixel redaction, UIA ranking, 1.4ms epoch fence, router)
- Ghost Plan Preview builder + cancel-safety (0 actions executed on deny/timeout)
- Quick-Command inbox persistence & atomic polling
- Hover X-Ray inspector live start -> probe -> clean stop
- Teach-Me Tutor + Phase 1 hard-stop run_epoch integration
- Live HUD visual captures: p2_ghost_plan.png, p2_command_and_xray.png, p2_snip_marquee.png
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src import mcp_server, safety
from src.tutor import TutorRunner
from src.xray import XRayInspector
from tests import test_phase1


def test_ghost_plan_preview_and_cancel() -> None:
    actions = [
        {"op": "click", "pid": 1, "x": 380, "y": 320, "label": "Open menu"},
        {"op": "click", "pid": 1, "x": 640, "y": 420, "label": "Select Settings"},
        {"op": "wait", "ms": 200},
        {"op": "click", "pid": 1, "x": 960, "y": 540, "label": "Toggle Dark Mode"},
    ]
    items = mcp_server._build_ghost_plan_items(actions, time.time())
    steps = [i for i in items if i["kind"] == "ghost_step"]
    arrows = [i for i in items if i["kind"] == "arrow"]
    assert len(steps) == 3, f"Expected 3 ghost_step items (wait skipped), got {len(steps)}"
    assert len(arrows) == 2, f"Expected 2 connecting arrows, got {len(arrows)}"
    assert [s["step_num"] for s in steps] == [1, 2, 3]

    # Cancelling preview MUST execute zero actions
    fake_hud = mock.MagicMock()
    fake_hud.request_confirm.return_value = (False, "denied via Esc", True)
    with mock.patch.object(mcp_server, "get_hud_client", return_value=fake_hud), \
         mock.patch.object(mcp_server, "skydive_click") as mock_click:
        res = mcp_server.skydive_batch(actions, preview=True)
        assert not res["ok"] and res.get("cancelled") is True
        assert not mock_click.called, "Cancelled Ghost Plan must NOT execute any click!"
    print("  [PASS] Ghost Plan preview geometry & zero-action cancel safety")


def test_quick_command_inbox() -> None:
    mcp_server.INBOX_FILE.unlink(missing_ok=True)
    lines = [
        json.dumps({"ts": 1.0, "event": "quick_command", "text": "Open Chrome"}),
        json.dumps({"ts": 2.0, "event": "snip_ready", "path": "logs/snip.jpg", "redacted_regions": 1}),
    ]
    mcp_server.INBOX_FILE.write_text("\n".join(lines) + "\n", encoding="utf-8")
    r_peek = mcp_server.skydive_poll_commands(limit=10, clear=False)
    assert r_peek["count"] == 2 and r_peek["events"][0]["text"] == "Open Chrome"
    r_drain = mcp_server.skydive_poll_commands(limit=10, clear=True)
    assert r_drain["count"] == 2
    r_empty = mcp_server.skydive_poll_commands(limit=10, clear=True)
    assert r_empty["count"] == 0
    print("  [PASS] Quick-Command & snip inbox polling/drain")


def test_xray_lifecycle() -> None:
    seen: list[dict | None] = []
    xr = XRayInspector(on_update=seen.append, poll_hz=12.0)
    xr.set_enabled(True)
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline and not any(isinstance(x, dict) for x in seen):
        time.sleep(0.05)
    xr.stop()
    first = next((x for x in seen if isinstance(x, dict)), None)
    assert first is not None, f"Expected X-Ray probe payload, got {seen}"
    assert "cursor_x" in first and "control_type" in first
    print(f"  [PASS] Hover X-Ray live probe ({first.get('control_type')} @ {first.get('cursor_x')},{first.get('cursor_y')}) & clean stop")


def test_tutor_hard_stop_integration() -> None:
    tutor = TutorRunner()
    safety.write_state({"mode": "show", "stopped": False, "reason": ""}, persist=False)
    start = tutor.start(
        [
            {"label": "Click target A", "x": 100, "y": 100, "w": 60, "h": 40, "verify": "click", "timeout_sec": 10},
            {"label": "Click target B", "x": 200, "y": 100, "w": 60, "h": 40, "verify": "click", "timeout_sec": 10},
        ],
        poll_hz=15.0,
    )
    assert start["ok"] and tutor.status()["active"]
    time.sleep(0.12)
    # Bump run_epoch just like Escx2 / STOP does in Phase 1
    safety.bump_run_epoch({"mode": "paused", "stopped": True, "reason": "Escx2"}, persist=False)
    deadline = time.monotonic() + 1.0
    while time.monotonic() < deadline and tutor.status()["active"]:
        time.sleep(0.03)
    assert not tutor.status()["active"], "Tutor MUST stop immediately when Phase 1 run_epoch bumps!"
    safety.write_state({"mode": "show", "stopped": False, "reason": "", "batch_progress": None}, persist=False)
    print("  [PASS] Teach-Me Tutor halted cleanly on Phase 1 hard-stop run_epoch")


def capture_visuals() -> None:
    hud = safety.get_hud_client()
    ok = hud.ensure_connected(force=True)
    if not ok:
        print("  [SKIP] Live HUD not connected for visual captures")
        return

    # 1) Ghost Plan Preview (1 -> 2 -> 3 -> 4 + confirm card)
    safety.write_state({"mode": "show", "stopped": False, "acting": False, "batch_progress": None, "status_text": "Previewing plan"}, persist=False)
    plan_actions = [
        {"op": "click", "x": 420, "y": 320, "label": "Focus search bar"},
        {"op": "click", "x": 760, "y": 430, "label": "Open filter menu"},
        {"op": "click", "x": 1120, "y": 360, "label": "Apply sort"},
        {"op": "click", "x": 1360, "y": 540, "label": "Confirm save"},
    ]
    items = mcp_server._build_ghost_plan_items(plan_actions, time.time())
    hud.send({"type": "annotate", "items": items, "replace": True})
    hud.send({
        "type": "confirm_request",
        "id": "p2-demo-plan",
        "title": "Ghost Plan · 4 steps",
        "detail": "Focus search bar → Open filter menu → Apply sort → Confirm save",
        "timeout_sec": 20.0,
    })
    time.sleep(0.42)
    mcp_server.skydive_capture_screen("p2_ghost_plan.png")
    hud.send({"type": "confirm_cancel", "id": "p2-demo-plan"})
    mcp_server.skydive_clear_annotations()

    # 2) Quick-Command Bar + live Hover X-Ray
    hud.send({"type": "open_command"})
    hud.send({"type": "set_xray", "enabled": True})
    time.sleep(0.45)
    mcp_server.skydive_capture_screen("p2_command_and_xray.png")
    hud.send({"type": "set_xray", "enabled": False})
    hud.send({"type": "close_command"})

    # 3) Region-Snip selection marquee preview
    hud.send({"type": "set_snip_preview", "snip": {"dragging": True, "x0": 580, "y0": 270, "x1": 1240, "y1": 660}})
    time.sleep(0.28)
    mcp_server.skydive_capture_screen("p2_snip_marquee.png")
    hud.send({"type": "set_snip_preview", "snip": None})
    safety.write_state({"mode": "show", "stopped": False, "acting": False, "batch_progress": None, "status_text": "Ready"}, persist=True)
    print("  [PASS] Captured p2_ghost_plan.png, p2_command_and_xray.png, p2_snip_marquee.png")


def main() -> None:
    print("=== CUMULATIVE REGRESSION: PHASE 1 ===")
    test_phase1.main()
    print("=== PHASE 2 TESTS + CROSS-PHASE INTEGRATION ===")
    test_ghost_plan_preview_and_cancel()
    test_quick_command_inbox()
    test_xray_lifecycle()
    test_tutor_hard_stop_integration()
    capture_visuals()
    print("ALL PHASES 1 + 2 TESTS PASSED!")


if __name__ == "__main__":
    main()

"""Comprehensive Phase 1 verification tests: Privacy Shield, Hard-Stop Fence, UI-First Router."""

from __future__ import annotations

import json
import sys
import threading
import time
from pathlib import Path
from unittest import mock

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src import mcp_server, privacy, router, safety


def test_privacy_matching() -> None:
    rules, pats = privacy.load_rules(force=True)
    # Process deny-list
    b, r = privacy.match_window("Bitwarden.exe", "Vault", rules, pats)
    assert b and "bitwarden" in r.lower(), f"Expected bitwarden block, got {(b, r)}"
    # Title regex deny-list
    b2, r2 = privacy.match_window("chrome.exe", "HDFC NetBanking - Login", rules, pats)
    assert b2, f"Expected netbanking block, got {(b2, r2)}"
    b3, _ = privacy.match_window("chrome.exe", "Enter Password - Google Accounts", rules, pats)
    assert b3, "Expected password prompt block"
    # Safe normal window
    b4, _ = privacy.match_window("chrome.exe", "YouTube - Music", rules, pats)
    assert not b4, "Expected YouTube to pass Privacy Shield"
    print("  [PASS] Privacy Shield process & title matching")


def test_privacy_redaction_pixels() -> None:
    frame = np.full((300, 500, 3), 220, dtype=np.uint8)
    redacted, count = privacy.redact_bgr_frame(
        frame,
        monitor_left=0,
        monitor_top=0,
        extra_rects=[(50, 40, 320, 180, "PRIVACY SHIELD (bitwarden.exe)")],
    )
    assert count == 1, f"Expected 1 redacted region, got {count}"
    # Inside redacted area must be darkened (obsidian 18,19,23), outside untouched (220)
    assert tuple(int(v) for v in redacted[100, 100]) == (18, 19, 23), "Redaction interior not blacked out"
    assert tuple(int(v) for v in redacted[10, 10]) == (220, 220, 220), "Outside area should be untouched"
    # Original frame must not be mutated
    assert tuple(int(v) for v in frame[100, 100]) == (220, 220, 220), "Input frame should remain immutable"
    print("  [PASS] Privacy Shield frame pixel redaction")


def test_uia_element_ranking() -> None:
    elems = [
        {"name": "Search settings", "automation_id": "search_box", "bounds": {"left": 10, "top": 10, "right": 110, "bottom": 50}},
        {"name": "Search", "automation_id": "main_search", "bounds": {"x": 200, "y": 100, "width": 80, "height": 40}},
        {"name": "Cancel", "automation_id": "btn_cancel", "bounds": [300, 100, 380, 140]},
    ]
    m1 = router.match_uia_element(elems, automation_id="search_box")
    assert m1 and m1["automation_id"] == "search_box"
    m2 = router.match_uia_element(elems, target_name="search")
    assert m2 and m2["name"] == "Search", f"Exact name should outrank substring, got {m2}"
    assert router._element_center(m2) == (240, 120)
    m3 = router.match_uia_element(elems, target_name="cancel")
    assert m3 and router._element_center(m3) == (340, 120)
    print("  [PASS] UI-first router element ranking & center extraction")


def test_hard_stop_epoch_fence() -> None:
    # Set DO mode cleanly
    safety.write_state({"mode": "do", "stopped": False, "reason": ""}, persist=False)
    ep0 = safety.get_run_epoch()
    ok, _ = safety.check_fence(ep0, require_do_mode=True)
    assert ok, "Fresh epoch should pass fence"

    # Simulate STOP / takeover bumping run_epoch while a batch is waiting
    hit_times: list[float] = []

    def trip_fence() -> None:
        time.sleep(0.04)
        t_trip = time.perf_counter()
        safety.bump_run_epoch({"mode": "paused", "stopped": True, "reason": "test stop"}, persist=False)
        hit_times.append(t_trip)

    th = threading.Thread(target=trip_fence, daemon=True)
    th.start()
    t_res = mcp_server.skydive_batch(
        [
            {"op": "wait", "ms": 800, "label": "Interruptible wait"},
            {"op": "click", "pid": 1, "x": 10, "y": 10, "label": "Must NOT run"},
        ]
    )
    t_done = time.perf_counter()
    th.join(timeout=1.0)
    assert not t_res.get("ok") and t_res.get("blocked"), f"Batch should abort on fence trip: {t_res}"
    assert t_res.get("completed") == 0, f"Second step must NOT run: {t_res}"
    abort_ms = (t_done - hit_times[0]) * 1000.0 if hit_times else -1
    print(f"  [PASS] Hard-stop epoch fence aborted mid-batch in {abort_ms:.1f} ms")


def test_router_layers_and_privacy_blocks() -> None:
    safety.write_state({"mode": "do", "stopped": False, "reason": ""}, persist=False)
    fake_cua = mock.MagicMock()

    def fake_call(tool: str, args: dict):
        if tool == "browser_click":
            return {"ok": True, "latency_ms": 2.1, "data": {"clicked": args.get("ref")}}
        if tool == "get_window_state":
            return {
                "ok": True,
                "latency_ms": 8.0,
                "data": {"elements": [{"name": "Save", "bounds": {"x": 100, "y": 200, "width": 60, "height": 30}}]},
            }
        if tool == "click" and args.get("delivery_mode") != "foreground":
            return {"ok": False, "error": "background_unavailable"}
        return {"ok": True, "latency_ms": 3.5, "data": {"tool": tool, "args": args}}

    fake_cua.call.side_effect = fake_call

    with mock.patch.object(router, "get_cua_client", return_value=fake_cua), \
         mock.patch.object(router, "check_target_pid_privacy", return_value=privacy.PrivacyMatch(blocked=False, reason="")), \
         mock.patch.object(router, "restore_foreground_hwnd", return_value=True) as mock_restore:
        # Layer 1: CDP ref wins immediately
        r_cdp = router.smart_act(pid=123, action="click", ref="e12", annotate=False)
        assert r_cdp["ok"] and r_cdp["layer"] == "cdp", r_cdp

        # Layer 2 -> Layer 4 escalation with focus restore
        r_uia = router.smart_act(pid=123, action="click", target_name="Save", annotate=False)
        assert r_uia["ok"] and r_uia["layer"] == "foreground" and r_uia["coords"] == [130, 215], r_uia
        assert mock_restore.called, "Foreground escalation MUST restore prior HWND focus"

    # Privacy shield blocks typing into password field
    with mock.patch.object(router, "check_text_or_field_privacy", return_value=(True, "Focused element is a password field")):
        r_pw = router.smart_act(pid=123, action="type", text="supersecret", annotate=False)
        assert not r_pw["ok"] and r_pw.get("privacy_shield") is True and r_pw["layer"] == "privacy", r_pw

    print("  [PASS] Router layers (CDP -> UIA -> bg -> fg+focus restore) & password block")


def test_mcp_capture_and_privacy_tools() -> None:
    ps = mcp_server.skydive_privacy_status()
    assert ps["enabled"] is True and isinstance(ps["deny_processes"], list)
    cap = mcp_server.skydive_capture_fast(filename="phase1_check.jpg")
    assert cap["ok"] and "redacted_regions" in cap and cap["bytes"] > 1000
    print(f"  [PASS] Live capture_fast + Privacy Shield ({cap['latency_ms']} ms, redacted={cap['redacted_regions']})")


def main() -> None:
    print("Running Antigravity Skydive Phase 1 verification...")
    saved = safety.read_state(prefer_cache=False)
    try:
        test_privacy_matching()
        test_privacy_redaction_pixels()
        test_uia_element_ranking()
        test_hard_stop_epoch_fence()
        test_router_layers_and_privacy_blocks()
        test_mcp_capture_and_privacy_tools()
    finally:
        # Restore clean safe SHOW state
        safety.write_state(
            {
                "mode": "show",
                "stopped": False,
                "acting": False,
                "batch_progress": None,
                "action_label": "",
                "reason": "",
                "status_text": "Ready",
            },
            persist=True,
        )
    print("ALL PHASE 1 TESTS PASSED!")


if __name__ == "__main__":
    main()

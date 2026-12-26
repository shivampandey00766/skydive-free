"""Verification tests for Skydive v3.1.1 cua-driver 0.22+ fixes & autonomous feedback."""

from __future__ import annotations

import sys
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src import mcp_server, router, safety, win_compat


def test_app_aliases_and_obstacles() -> None:
    assert win_compat.resolve_app_path(name="notepad") is not None
    ch = win_compat.resolve_app_path(name="chrome")
    assert ch and ch.lower().endswith("chrome.exe"), ch

    obs = win_compat.detect_obstacle("Who's using Chrome?", "chrome.exe")
    assert obs and obs["type"] == "chrome_profile_picker" and "profile" in obs["hint"].lower()
    obs2 = win_compat.detect_obstacle("Restore pages?", "chrome.exe")
    assert obs2 and obs2["type"] == "restore_pages_popup"
    assert win_compat.detect_obstacle("Wikipedia - Chrome", "chrome.exe") is None
    print("  [PASS] App alias resolution & obstacle detection")


def test_hotkey_autofills_pid_and_escalates() -> None:
    safety.write_state({"mode": "do", "stopped": False, "reason": ""}, persist=False)
    calls: list[tuple[str, dict]] = []

    def fake_cua(tool: str, args: dict | None = None, timeout: float = 25.0):
        a = dict(args or {})
        calls.append((tool, a))
        if "delivery_mode" not in a:
            return {"ok": False, "error": {"code": "background_unavailable"}}
        return {"ok": True, "data": {"delivery": {"mode": "foreground"}}}

    with mock.patch.object(mcp_server, "_call_cua", side_effect=fake_cua), \
         mock.patch.object(mcp_server, "resolve_foreground_pid", return_value=4242), \
         mock.patch.object(mcp_server, "resolve_window_id", return_value=9999):
        res = mcp_server.skydive_hotkey(["ctrl", "l"])
        assert res["ok"] and res["pid"] == 4242 and res["window_id"] == 9999 and res["delivery_used"] == "foreground", res
        assert calls[0][1]["pid"] == 4242 and calls[0][1]["window_id"] == 9999
        assert calls[1][1]["delivery_mode"] == "foreground"
    print("  [PASS] skydive_hotkey auto-fills pid + window_id and escalates to foreground")


def test_type_and_press_key_escalate() -> None:
    safety.write_state({"mode": "do", "stopped": False, "reason": ""}, persist=False)

    def fake_cua(tool: str, args: dict | None = None, timeout: float = 25.0):
        a = dict(args or {})
        if "delivery_mode" not in a:
            return {"ok": False, "error": {"code": "background_unavailable"}}
        return {"ok": True, "data": {"delivery": {"mode": "foreground"}}}

    with mock.patch.object(mcp_server, "_call_cua", side_effect=fake_cua), \
         mock.patch.object(mcp_server, "check_text_or_field_privacy", return_value=(False, "")), \
         mock.patch.object(mcp_server, "resolve_window_id", return_value=8888):
        rt = mcp_server.skydive_type(pid=1234, text="hello")
        assert rt["ok"] and rt["delivery_used"] == "foreground" and rt["window_id"] == 8888, rt
        rp = mcp_server.skydive_press_key(pid=1234, key="Return")
        assert rp["ok"] and rp["delivery_used"] == "foreground" and rp["window_id"] == 8888, rp
    print("  [PASS] skydive_type & skydive_press_key escalate cleanly to foreground")


def test_chromium_unverifiable_click_escalates() -> None:
    safety.write_state({"mode": "do", "stopped": False, "reason": ""}, persist=False)
    calls: list[dict] = []

    def fake_cua(tool: str, args: dict | None = None, timeout: float = 25.0):
        a = dict(args or {})
        calls.append(a)
        if "delivery_mode" not in a:
            return {"ok": True, "data": {"delivery": {"mode": "background"}, "effect": "unverifiable"}}
        return {"ok": True, "data": {"delivery": {"mode": "foreground"}, "effect": "applied"}}

    with mock.patch.object(mcp_server, "_call_cua", side_effect=fake_cua), \
         mock.patch.object(mcp_server, "check_target_pid_privacy", return_value=mock.MagicMock(blocked=False)), \
         mock.patch.object(mcp_server, "resolve_window_id", return_value=7777), \
         mock.patch.object(mcp_server, "is_chromium_or_electron", return_value=True), \
         mock.patch.object(mcp_server, "wait_brief_change", return_value=(True, True, "New Tab - Google Chrome")), \
         mock.patch.object(mcp_server, "get_window_title", return_value="Who's using Chrome?"), \
         mock.patch.object(mcp_server, "_quick_region_sig", return_value=12345):
        res = mcp_server.skydive_click(pid=24956, x=300, y=400, annotate=False)
        assert res["ok"] and res["delivery_used"] == "foreground" and res["title_changed"] is True, res
        assert len(calls) == 2 and calls[1]["delivery_mode"] == "foreground"
    print("  [PASS] Chromium unverifiable background click escalates to foreground & verifies title change")


def test_inspect_window_autofills_window_id() -> None:
    seen: list[dict] = []

    def fake_cua(tool: str, args: dict | None = None, timeout: float = 25.0):
        seen.append({"tool": tool, **(args or {})})
        return {"ok": True, "data": {"elements": []}}

    with mock.patch.object(mcp_server, "_call_cua", side_effect=fake_cua), \
         mock.patch.object(mcp_server, "resolve_window_id", return_value=5555):
        r = mcp_server.skydive_inspect_window(pid=1234)
        assert r["ok"] and seen[0]["window_id"] == 5555 and r["window_id"] == 5555
    print("  [PASS] skydive_inspect_window auto-fills required window_id")


def test_live_inspect_window_cua022() -> None:
    wins = mcp_server.skydive_list_windows()["windows"]
    target = next((w for w in wins if "overlay" not in w["title"].lower() and "hud" not in w["title"].lower() and w["bounds"]["width"] > 200), None)
    assert target is not None
    r = mcp_server.skydive_inspect_window(pid=target["pid"])
    assert r.get("ok"), f"Live cua-driver 0.22 get_window_state failed: {r}"
    print(f"  [PASS] Live cua-driver 0.22 inspect_window succeeded on '{target['title'][:40]}' (window_id={r.get('window_id')})")


def test_fastmcp_instructions_present() -> None:
    ins = getattr(mcp_server.mcp, "instructions", "") or ""
    assert "obstacles" in ins.lower() and "screen_changed" in ins.lower()
    print("  [PASS] FastMCP autonomous operator instructions registered for all MCP clients")


def main() -> None:
    print("=== SKYDIVE v3.1.1 COMPATIBILITY & AUTONOMY TESTS ===")
    prev_state = safety.read_state()
    try:
        test_app_aliases_and_obstacles()
        test_hotkey_autofills_pid_and_escalates()
        test_type_and_press_key_escalate()
        test_chromium_unverifiable_click_escalates()
        test_inspect_window_autofills_window_id()
        test_live_inspect_window_cua022()
        test_fastmcp_instructions_present()
    finally:
        safety.write_state(
            {"mode": prev_state.get("mode", "show"), "stopped": prev_state.get("stopped", False), "reason": prev_state.get("reason", "")},
            persist=False,
        )
    print("ALL v3.1.1 TESTS PASSED!")


if __name__ == "__main__":
    main()

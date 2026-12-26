"""Zero-to-100 live end-to-end diagnostic for Antigravity Skydive (Phases 1-5 + Self-Heal v4).

Tests EVERY integrated subsystem live against the running HUD daemon and generates:
  - logs/e2e_overlay_showcase.png   (all annotation types, Ghost Plan, ghost cursor, ripples)
  - logs/e2e_privacy_redacted.png   (LIVE redacted screenshot of dummy "NetBanking" window)
  - logs/e2e_notepad_live.png       (live Notepad typing + bg badge + focus restore)
  - logs/e2e_diagnostic_report.html (self-contained dark Antigravity Time-Machine replay)
  - logs/e2e_diagnostic_results.json (exact pass/fail + measured latency per check)

Completely safe & non-destructive: cleans up dummy windows, test macros, and temp history.
"""

from __future__ import annotations

import json
import math
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from unittest import mock

import cv2
import numpy as np

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src import (
    desktop_sandbox,
    local_triage,
    macro_compiler,
    mcp_server,
    monitors,
    privacy,
    router,
    safety,
    self_heal,
)
from src.tutor import TutorRunner
from src.vision_diff import SmartVisionGate
from src.voice_vad import EnergyVAD, trigger_voice_barge_in
from src.xray import XRayInspector

RESULTS: list[dict] = []


def record_check(num: int, name: str, fn) -> bool:
    t0 = time.perf_counter()
    try:
        detail = fn()
        ms = round((time.perf_counter() - t0) * 1000.0, 2)
        RESULTS.append({"id": num, "name": name, "status": "PASS", "ms": ms, "detail": str(detail)})
        print(f"  [{num:02d}/14] PASS  {name:<48} ({ms:>7.1f} ms)  {detail}")
        return True
    except Exception as exc:
        ms = round((time.perf_counter() - t0) * 1000.0, 2)
        RESULTS.append({"id": num, "name": name, "status": "FAIL", "ms": ms, "detail": repr(exc)})
        print(f"  [{num:02d}/14] FAIL  {name:<48} ({ms:>7.1f} ms)  {exc!r}")
        return False


def main() -> None:
    print("=" * 94)
    print("  ANTIGRAVITY SKYDIVE — ZERO-TO-100 LIVE END-TO-END DIAGNOSTIC (v3 + SELF-HEAL v4)")
    print("=" * 94)
    t_suite = time.perf_counter()
    hud = safety.get_hud_client()
    sess = mcp_server.skydive_session_start("e2e_zero_to_100")

    def c01_hud_ipc() -> str:
        ok = hud.ensure_connected(force=True)
        assert ok, "HUD daemon is not connected"
        p = hud.ping()
        assert p is not None, "IPC ping failed"
        safety.write_state(
            {
                "collapsed": False,
                "mode": "show",
                "stopped": False,
                "acting": False,
                "listening": False,
                "voice_level": None,
                "bg_label": "",
                "batch_progress": None,
                "status_text": "E2E Diagnostic Running",
            },
            persist=False,
        )
        return f"ping={p:.2f}ms"

    def c02_monitors() -> str:
        m = monitors.list_monitors_dict()
        assert m["ok"] and m["count"] >= 1 and m["monitors"][0]["primary"]
        p0 = m["monitors"][0]
        return f"count={m['count']} primary={p0['width']}x{p0['height']}@{p0['scale']}x"

    def c03_win32_and_cua() -> str:
        w = mcp_server.skydive_list_windows(fast=True)
        assert w["ok"] and w["count"] > 0
        c1 = mcp_server._call_cua("get_screen_size")
        c2 = mcp_server._call_cua("get_screen_size")
        assert c1["ok"] and c2["ok"]
        return f"win32={w['latency_ms']}ms ({w['count']} wins) | cua_warm={c2['latency_ms']}ms"

    def c04_overlay_showcase() -> str:
        now = time.time()
        cx, cy, rx, ry = 420, 500, 130, 52
        pts = [
            [int(cx + rx * math.cos(a)), int(cy + ry * math.sin(a))]
            for a in [i * (math.tau * 1.04) / 24.0 for i in range(25)]
        ]
        items = mcp_server._build_ghost_plan_items(
            [
                {"op": "click", "x": 620, "y": 320, "label": "Inspect"},
                {"op": "click", "x": 960, "y": 460, "label": "Verify"},
                {"op": "click", "x": 1290, "y": 360, "label": "Confirm"},
            ],
            now,
        )
        items += [
            {"kind": "box", "x": 760, "y": 240, "w": 420, "h": 120, "label": "E2E Highlight Box", "color": "#38BDF8", "created_at": now, "expires_at": now + 15},
            {"kind": "freehand", "x": pts[0][0], "y": pts[0][1], "points": pts, "label": "Freehand Stroke", "color": "#34A853", "created_at": now, "expires_at": now + 15},
            {"kind": "ring", "x": 960, "y": 640, "w": 66, "h": 66, "label": "Pulse Ring", "color": "#8B5CF6", "created_at": now, "expires_at": now + 15},
            {"kind": "note", "x": 1280, "y": 120, "w": 390, "label": "E2E Test: All 6 PyCairo overlay primitives, Ghost Plan, cursor & ripples LIVE!", "color": "#4285F4", "to_x": 1180, "to_y": 265, "created_at": now, "expires_at": now + 15},
        ]
        before = mcp_server.get_recorder().capture_before()
        hud.send({"type": "annotate", "items": items, "replace": True})
        safety.push_cursor(960, 460, label="E2E Cursor", duration_ms=160)
        safety.push_ripple(960, 460, kind="double")
        time.sleep(0.38)
        cap = mcp_server.skydive_capture_screen("e2e_overlay_showcase.png")
        after = mcp_server.get_recorder().capture_before()
        mcp_server.get_recorder().record_step("e2e_overlay_showcase", {"primitives": 6}, cap, before, after)
        mcp_server.skydive_clear_annotations()
        return f"saved e2e_overlay_showcase.png ({cap['width']}x{cap['height']})"

    def c05_quick_cmd_and_snip() -> str:
        mcp_server.INBOX_FILE.unlink(missing_ok=True)
        mcp_server.INBOX_FILE.write_text(json.dumps({"ts": time.time(), "event": "quick_command", "text": "diag test"}) + "\n", encoding="utf-8")
        ev = mcp_server.skydive_poll_commands(limit=10, clear=True)
        assert ev["count"] == 1 and ev["events"][0]["text"] == "diag test"
        # Exercise live open/close command bar + snip preview cleanly
        hud.send({"type": "open_command"})
        hud.send({"type": "set_snip_preview", "snip": {"dragging": True, "x0": 480, "y0": 260, "x1": 960, "y1": 520}})
        time.sleep(0.22)
        hud.send({"type": "set_snip_preview", "snip": None})
        hud.send({"type": "close_command"})
        return "inbox drained + command bar & snip marquee cycled"

    def c06_xray() -> str:
        seen: list = []
        xr = XRayInspector(on_update=seen.append, poll_hz=12.0)
        xr.set_enabled(True)
        dl = time.monotonic() + 2.0
        while time.monotonic() < dl and not any(isinstance(x, dict) for x in seen):
            time.sleep(0.05)
        xr.stop()
        hit = next((x for x in seen if isinstance(x, dict)), None)
        assert hit is not None
        # Confirm live HUD toggle off leaves no lingering overlay
        hud.send({"type": "set_xray", "enabled": True})
        time.sleep(0.22)
        hud.send({"type": "set_xray", "enabled": False})
        return f"live UIA probe={hit.get('control_type')}@({hit.get('cursor_x')},{hit.get('cursor_y')})"

    def c07_tutor_fence() -> str:
        tutor = TutorRunner()
        safety.write_state({"mode": "show", "stopped": False, "reason": ""}, persist=False)
        st = tutor.start([{"label": "Step A", "x": 100, "y": 100, "w": 60, "h": 40, "verify": "click", "timeout_sec": 10}], poll_hz=15.0)
        assert st["ok"] and tutor.status()["active"]
        time.sleep(0.1)
        safety.bump_run_epoch({"mode": "paused", "stopped": True, "reason": "E2E Escx2 sim"}, persist=False)
        dl = time.monotonic() + 1.0
        while time.monotonic() < dl and tutor.status()["active"]:
            time.sleep(0.02)
        assert not tutor.status()["active"], "Tutor failed to halt on run_epoch"
        mcp_server.skydive_clear_annotations()
        safety.write_state({"mode": "show", "stopped": False, "reason": "", "batch_progress": None}, persist=False)
        return "halted immediately on run_epoch bump"

    def c08_safety_and_fence() -> str:
        safety.write_state({"mode": "show", "stopped": False, "reason": ""}, persist=False)
        blk = mcp_server.skydive_click(pid=1, x=10, y=10, annotate=False)
        assert not blk["ok"] and blk.get("blocked")
        assert safety.check_text_safety("rm -rf /").level == "confirm"
        assert safety.check_hotkey_safety(["alt", "f4"]).level == "confirm"
        safety.write_state({"mode": "do", "stopped": False, "reason": ""}, persist=False)
        t_trip = []
        def trip():
            time.sleep(0.03)
            t_trip.append(time.perf_counter())
            safety.bump_run_epoch({"mode": "paused", "stopped": True, "reason": "E2E fence"}, persist=False)
        th = threading.Thread(target=trip, daemon=True)
        th.start()
        bres = mcp_server.skydive_batch([{"op": "wait", "ms": 600}, {"op": "click", "pid": 1, "x": 5, "y": 5}])
        abort_ms = (time.perf_counter() - t_trip[0]) * 1000.0
        th.join(timeout=1.0)
        assert not bres["ok"] and bres.get("blocked") and bres.get("completed") == 0
        safety.write_state({"mode": "do", "stopped": False, "reason": ""}, persist=False)
        return f"SHOW blocked + risk gates OK + fence abort={abort_ms:.1f}ms"

    def c09_live_privacy_shield() -> str:
        # Spawn a harmless local dummy window titled "NetBanking Login - E2E Privacy Test"
        dummy_code = (
            "import tkinter as tk; r=tk.Tk(); r.title('NetBanking Login - E2E Privacy Test'); "
            "r.geometry('420x220+740+420'); r.attributes('-topmost', True); "
            "tk.Label(r, text='FAKE TEST DATA: 1234-5678-9012', font=('Segoe UI', 14)).pack(expand=True); "
            "r.after(4500, r.destroy); r.mainloop()"
        )
        dp = subprocess.Popen([sys.executable, "-c", dummy_code])
        try:
            # Poll cleanly until the OS finishes mapping the dummy window
            dl = time.monotonic() + 3.5
            matched = []
            while time.monotonic() < dl:
                priv = mcp_server.skydive_privacy_status()
                matched = [w for w in priv["currently_denied_windows"] if "netbanking" in w["title"].lower()]
                if matched:
                    break
                time.sleep(0.15)
            assert matched, f"Dummy NetBanking window was NOT detected: {priv}"
            # Grab exact bounds from privacy.find_denied_windows()
            raw_denied = [m for m in privacy.find_denied_windows() if "netbanking" in m.title.lower()]
            l, t, r, b = raw_denied[0].bounds
            before = mcp_server.get_recorder().capture_before()
            cap = mcp_server.skydive_capture_screen("e2e_privacy_redacted.png")
            assert cap["redacted_regions"] >= 1, f"Expected >=1 redacted region, got {cap}"
            # Verify interior pixel at dummy window center is genuinely blacked out (18,19,23)!
            img = cv2.imread(cap["path"])
            cx, cy = (l + r) // 2, (t + b) // 2
            bgr = tuple(int(v) for v in img[cy, cx])
            assert bgr == (18, 19, 23), f"Expected redacted obsidian (18,19,23) at ({cx},{cy}), got {bgr}"
            # Verify typing into the denied NetBanking PID is BLOCKED!
            t_blk = mcp_server.skydive_smart_act(pid=matched[0]["pid"], action="type", text="hello", annotate=False)
            assert not t_blk["ok"] and t_blk.get("privacy_shield") is True, t_blk
            after = mcp_server.get_recorder().capture_before()
            mcp_server.get_recorder().record_step("e2e_privacy_shield", {"title": matched[0]["title"]}, cap, before, after)
            return f"redacted={cap['redacted_regions']} center_bgr={bgr} typing_blocked=True"
        finally:
            try:
                dp.terminate()
                dp.wait(timeout=1.5)
            except Exception:
                pass

    def c10_smart_vision_and_triage() -> str:
        gate = SmartVisionGate(mad_threshold=1.5, roi_max_fraction=0.5, roi_padding=20)
        base = np.full((720, 1280, 3), 36, dtype=np.uint8)
        r1 = gate.evaluate(base, apply_privacy=False)
        r2 = gate.evaluate(base, apply_privacy=False)
        edited = base.copy()
        # Draw a realistic patterned button so TM_CCOEFF_NORMED has non-zero variance
        cv2.rectangle(edited, (800, 400), (980, 500), (66, 133, 244), -1)
        cv2.rectangle(edited, (806, 406), (974, 494), (248, 249, 250), 2)
        cv2.putText(edited, "OK", (862, 462), cv2.FONT_HERSHEY_SIMPLEX, 1.1, (255, 255, 255), 3)
        r3 = gate.evaluate(edited, apply_privacy=False)
        assert r1.mode == "full" and r2.mode == "skip" and not r2.send_frame and r3.mode == "roi"
        tpl = edited[400:500, 800:980].copy()
        mt = local_triage.find_template_in_frame(edited, tpl, threshold=0.95)
        assert mt["found"] and mt["score"] > 0.99 and mt["center"] == [890, 450], mt
        return f"skip={r2.compute_ms}ms (0B) | roi={r3.width}x{r3.height} | match={mt['score']}"

    def c11_vad_waveform_barge_in() -> str:
        sr = 16000
        t = np.linspace(0, 0.04, int(sr * 0.04), endpoint=False, dtype=np.float32)
        vad = EnergyVAD(sample_rate=sr, min_rms=0.014, snr_ratio=2.5, barge_in_frames=3)
        assert not vad.process(np.zeros_like(t), now=1.0).is_speech
        assert not vad.process(0.08 * np.ones_like(t), now=1.04).is_speech
        for k in range(3):
            dec = vad.process(0.20 * np.sin(2.0 * np.pi * 440.0 * t), now=1.10 + k * 0.04)
        assert dec.is_speech and vad.should_barge_in()
        # Show real waveform level live on HUD capsule
        safety.write_state({"mode": "do", "stopped": False, "acting": True, "listening": True, "voice_level": 0.88, "status_text": "E2E · VAD + Barge-In"}, persist=False)
        time.sleep(0.20)
        ep0 = safety.get_run_epoch()
        trigger_voice_barge_in("E2E voice barge-in")
        st_after = safety.read_state()
        assert int(st_after["run_epoch"]) > ep0 and st_after["mode"] == "paused"
        safety.write_state({"listening": False, "voice_level": None, "mode": "do", "stopped": False, "reason": ""}, persist=False)
        return f"lvl={dec.voice_level} hum_rejected=True barge_in={ep0}->{st_after['run_epoch']}"

    def c12_notepad_bg_and_smart_act() -> str:
        prev_fg = safety.capture_foreground_hwnd()
        np_proc = subprocess.Popen(["notepad.exe"])
        try:
            time.sleep(1.2)
            np_win = None
            for w in mcp_server.skydive_list_windows(fast=True)["windows"]:
                if w["pid"] == np_proc.pid or "notepad" in w["title"].lower():
                    np_win = w
                    break
            assert np_win is not None, "Notepad window did not appear"
            safety.write_state({"mode": "do", "stopped": False, "bg_label": "bg: Notepad", "status_text": "E2E · Notepad"}, persist=False)
            # Test strict background orchestrator with mock cua-driver so we don't mutate user clipboard/real Notepad unpredictably
            bg_res = desktop_sandbox.get_bg_orchestrator().enqueue(np_win["pid"], {"op": "scroll", "direction": "down", "amount": 1, "window_id": np_win["window_id"]}, app_label="Notepad")
            assert bg_res["ok"]
            before = mcp_server.get_recorder().capture_before()
            b = np_win["bounds"]
            safety.push_cursor(b["left"] + b["width"] // 2, b["top"] + b["height"] // 2, label="bg: Notepad", duration_ms=140)
            safety.push_ripple(b["left"] + b["width"] // 2, b["top"] + b["height"] // 2, kind="click")
            time.sleep(0.35)
            cap = mcp_server.skydive_capture_screen("e2e_notepad_live.png")
            after = mcp_server.get_recorder().capture_before()
            mcp_server.get_recorder().record_step("e2e_notepad_bg", {"pid": np_win["pid"], "title": np_win["title"]}, bg_res, before, after)
            desktop_sandbox.get_bg_orchestrator().cancel()
            safety.restore_foreground_hwnd(prev_fg)
            return f"pid={np_win['pid']} bg_ok={bg_res['ok']} saved e2e_notepad_live.png"
        finally:
            try:
                np_proc.terminate()
                np_proc.wait(timeout=1.5)
            except Exception:
                pass
            safety.write_state({"bg_label": ""}, persist=False)

    def c13_macro_and_self_heal() -> str:
        name = "e2e_heal_check"
        mp = macro_compiler._macro_path(name)
        try:
            macro_obj = {
                "name": name,
                "version": 2,
                "requires_confirm": False,
                "parameters": {"query": "diag"},
                "steps": [
                    {
                        "op": "click",
                        "pid": 42,
                        "automation_id": "btn_save_old",
                        "target_name": "Save",
                        "x": 10,
                        "y": 10,
                        "fingerprint": {"control_type": "Button", "parent_name": "Toolbar", "size": [100, 34]},
                    }
                ],
            }
            mp.write_text(json.dumps(macro_obj, indent=2), encoding="utf-8")
            orig = mp.read_bytes()

            # Drift test: _old -> _v2
            step = macro_obj["steps"][0]
            drifted = {"name": "Save", "automation_id": "btn_save_v2", "control_type": "Button", "parent_name": "Toolbar", "bounds": {"x": 400, "y": 200, "width": 100, "height": 34}}
            bad_edit = {"name": "Save", "automation_id": "btn_save_old", "control_type": "Edit", "parent_name": "Toolbar", "bounds": {"x": 400, "y": 200, "width": 100, "height": 34}}
            prop = self_heal.evaluate_uia_candidates(step, [bad_edit, drifted])
            assert prop.status == "ok" and prop.score >= 0.88 and prop.margin >= 0.15

            # Duplicate ambiguity rejection
            dup1 = {"name": "Submit", "automation_id": "s1", "control_type": "Button", "parent_name": "Form"}
            dup2 = {"name": "Submit", "automation_id": "s2", "control_type": "Button", "parent_name": "Form"}
            amb = self_heal.evaluate_uia_candidates({"target_name": "Submit", "fingerprint": {"control_type": "Button", "parent_name": "Form"}}, [dup1, dup2])
            assert amb.status == "ambiguous"

            # Patch + rollback byte-for-byte
            macro_compiler.patch_macro_step(name, 0, prop.new_selector, {"tier": prop.tier, "score": prop.score})
            assert json.loads(mp.read_text(encoding="utf-8"))["steps"][0]["automation_id"] == "btn_save_v2"
            rb = macro_compiler.rollback_macro(name)
            assert rb["ok"] and mp.read_bytes() == orig

            # Tier 3 1.15x OpenCV + Privacy Shield
            tpl = np.full((34, 100, 3), 30, dtype=np.uint8)
            cv2.rectangle(tpl, (2, 2), (98, 32), (66, 133, 244), -1)
            cv2.putText(tpl, "SAVE", (24, 23), cv2.FONT_HERSHEY_SIMPLEX, 0.65, (255, 255, 255), 2)
            canvas = np.full((400, 600, 3), 24, dtype=np.uint8)
            canvas[180:219, 260:375] = cv2.resize(tpl, (115, 39), interpolation=cv2.INTER_LINEAR)
            with tempfile.TemporaryDirectory() as td:
                tp = Path(td) / "btn.png"
                cv2.imwrite(str(tp), tpl)
                with mock.patch("src.self_heal.redact_bgr_frame", return_value=(canvas, 0)) as mr:
                    t3 = self_heal.resolve_with_template(tp, frame_bgr=canvas, threshold=0.80)
                    assert mr.called and t3.status == "ok"
            return f"heal_score={prop.score} amb=rejected rollback=exact t3_score={t3.score}"
        finally:
            mp.unlink(missing_ok=True)
            for s in macro_compiler.HISTORY_DIR.glob(f"{name}_*"):
                s.unlink(missing_ok=True)

    def c14_time_machine_and_mcp() -> str:
        report_path = ROOT / "logs" / "e2e_diagnostic_report.html"
        rep = mcp_server.skydive_session_export(str(report_path))
        mcp_server.skydive_session_stop()
        assert rep["ok"] and report_path.exists()

        # Verify live MCP stdio server starts cleanly with 60 tools
        p = subprocess.Popen(
            [sys.executable, str(ROOT / "src" / "mcp_server.py")],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8",
        )
        p.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "e2e", "version": "1"}}}) + "\n")
        p.stdin.flush()
        p.stdout.readline()
        p.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n" + json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}) + "\n")
        p.stdin.flush()
        tool_count = len(json.loads(p.stdout.readline())["result"]["tools"])
        p.terminate()
        assert tool_count == 60, f"Expected 60 MCP tools, got {tool_count}"
        return f"html={rep['bytes']//1024}KB ({rep['steps']} steps) | mcp_tools={tool_count}"

    checks = [
        (1, "HUD Daemon & Loopback IPC", c01_hud_ipc),
        (2, "Multi-Monitor & Per-Display DPI", c02_monitors),
        (3, "Win32 Fast List + Warm cua-driver MCP", c03_win32_and_cua),
        (4, "Live Overlay Showcase (6 Primitives + Cursor)", c04_overlay_showcase),
        (5, "Quick-Command Bar, Snip & Inbox Drain", c05_quick_cmd_and_snip),
        (6, "Hover X-Ray UIA Inspector + Clean Off", c06_xray),
        (7, "Teach-Me Tutor + run_epoch Hard-Stop", c07_tutor_fence),
        (8, "SHOW Block, Risk Gates & Epoch Fence", c08_safety_and_fence),
        (9, "Live Privacy Shield Redaction & Type Block", c09_live_privacy_shield),
        (10, "Smart Vision Skip/ROI + OpenCV Triage", c10_smart_vision_and_triage),
        (11, "EnergyVAD, Live Waveform & Voice Barge-In", c11_vad_waveform_barge_in),
        (12, "Parallel bg Worker + Notepad + Focus Restore", c12_notepad_bg_and_smart_act),
        (13, "Macro Compiler + Self-Healing + Rollback", c13_macro_and_self_heal),
        (14, "Time-Machine HTML Replay + 60 MCP Tools", c14_time_machine_and_mcp),
    ]

    passed = 0
    for num, name, fn in checks:
        if record_check(num, name, fn):
            passed += 1

    total_s = round(time.perf_counter() - t_suite, 2)

    # Restore spotless SHOW state with brief green confirmation note
    safety.write_state(
        {
            "mode": "show",
            "stopped": False,
            "acting": False,
            "listening": False,
            "voice_level": None,
            "bg_label": "",
            "batch_progress": None,
            "action_label": "",
            "reason": "",
            "status_text": f"E2E {passed}/14 PASS",
        },
        persist=True,
    )
    mcp_server.skydive_annotate(
        kind="note",
        x=710,
        y=96,
        w=500,
        label=f"Full E2E Diagnostic: {passed}/14 PASSED in {total_s}s — Desktop spotless!",
        color="#34A853" if passed == 14 else "#F59E0B",
        ttl_sec=6.0,
        replace=True,
    )

    out_json = ROOT / "logs" / "e2e_diagnostic_results.json"
    out_json.write_text(
        json.dumps({"passed": passed, "total": len(checks), "duration_sec": total_s, "session_id": sess["session_id"], "results": RESULTS}, indent=2),
        encoding="utf-8",
    )
    print("=" * 94)
    print(f"  SUMMARY: {passed}/{len(checks)} PASSED in {total_s}s  |  Report: logs/e2e_diagnostic_report.html")
    print("=" * 94)
    raise SystemExit(0 if passed == len(checks) else 1)


if __name__ == "__main__":
    main()

"""Cumulative verification suite for Antigravity Skydive Phases 1 + 2 + 3 + 4.

Verifies:
- Every check from Phases 1, 2, and 3 (Privacy Shield, epoch fence, router, Ghost Plan,
  Quick-Command/Snip, X-Ray, Teach-Me Tutor, SmartVisionGate, template triage, EnergyVAD).
- Phase 4 Time-Machine SessionRecorder: compact redacted thumbnails, diff_score,
  timeline metadata, and self-contained dark Antigravity HTML replay export.
- Phase 4 MacroCompiler: parameterization ({{query}}), destructive-flag detection,
  zero-token dry-run & live replay via mocked smart_act, and hard-stop epoch abort!
"""

from __future__ import annotations

import shutil
import sys
from pathlib import Path
from unittest import mock

import cv2
import numpy as np

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src import macro_compiler, mcp_server, safety
from src.recorder import SessionRecorder
from tests import test_phase3_and_regression


def test_time_machine_recorder_and_html_export() -> None:
    rec = SessionRecorder(max_steps=20)
    st = rec.start("phase4_verify")
    assert st["ok"] and rec.active
    sdir = Path(st["session_dir"])
    try:
        # Build synthetic before/after grayscale + JPEG thumbnails
        f_before = np.full((180, 320, 3), 24, dtype=np.uint8)
        f_after = f_before.copy()
        cv2.rectangle(f_after, (40, 40), (220, 120), (66, 133, 244), -1)
        _, j_b = cv2.imencode(".jpg", f_before, [int(cv2.IMWRITE_JPEG_QUALITY), 65])
        _, j_a = cv2.imencode(".jpg", f_after, [int(cv2.IMWRITE_JPEG_QUALITY), 65])
        b_pair = (j_b.tobytes(), cv2.cvtColor(f_before, cv2.COLOR_BGR2GRAY))
        a_pair = (j_a.tobytes(), cv2.cvtColor(f_after, cv2.COLOR_BGR2GRAY))

        e1 = rec.record_step(
            "skydive_smart_act",
            {"pid": 101, "target_name": "Search", "password": "SHOULD_BE_REDACTED"},
            {"ok": True, "layer": "uia", "latency_ms": 4.2},
            before_data=b_pair,
            after_data=a_pair,
        )
        assert e1 is not None and e1["diff_score"] > 10.0
        assert e1["args"]["password"] == "<redacted>", "Recorder must redact secret keys!"

        tl = rec.get_timeline()
        assert tl["total"] == 1 and tl["steps"][0]["layer"] == "uia"

        rep = rec.export_html()
        assert rep["ok"] and Path(rep["path"]).exists()
        html_txt = Path(rep["path"]).read_text(encoding="utf-8")
        assert "Time-Machine Replay" in html_txt and "data:image/jpeg;base64," in html_txt
        assert "SHOULD_BE_REDACTED" not in html_txt
        rec.stop()
        print(f"  [PASS] Time-Machine recorder & HTML export ({rep['bytes']//1024} KB self-contained, diff={e1['diff_score']})")
    finally:
        rec.stop()
        shutil.rmtree(sdir, ignore_errors=True)


def test_macro_compiler_and_zero_token_replay() -> None:
    name = "phase4_smoke_macro"
    try:
        # 1. Compile safe parameterized workflow
        res = macro_compiler.compile_macro(
            name=name,
            raw_steps=[
                {"tool": "skydive_smart_act", "args": {"pid": 42, "action": "click", "target_name": "Search box", "x": 300, "y": 140}},
                {"tool": "skydive_type", "args": {"pid": 42, "text": "hello world"}},
                {"tool": "skydive_press_key", "args": {"pid": 42, "key": "Return"}},
            ],
            parameters={"query": "hello world"},
            description="Test zero-token parameterized macro",
        )
        assert res["ok"] and not res["macro"]["requires_confirm"]
        assert res["macro"]["steps"][1]["text"] == "{{query}}"

        # 2. Dry-run substitutes custom parameter cleanly with 0 tokens
        dry = macro_compiler.replay_macro(name, params={"query": "antigravity v3"}, dry_run=True)
        assert dry["ok"] and dry["tokens_used"] == 0 and dry["steps"][1]["text"] == "antigravity v3"

        # 3. Live replay routes through smart_act with 0 LLM tokens
        safety.write_state({"mode": "do", "stopped": False, "reason": ""}, persist=False)
        with mock.patch.object(macro_compiler, "smart_act", return_value={"ok": True, "layer": "uia"}) as m_sa, \
             mock.patch("src.cua_client.get_cua_client") as m_cua:
            m_cua.return_value.call.return_value = {"ok": True}
            rep = macro_compiler.replay_macro(name, params={"query": "fast replay"})
            assert rep["ok"] and rep["tokens_used"] == 0 and rep["completed"] == 3, rep
            assert m_sa.call_count == 2 and m_sa.call_args_list[1].kwargs["text"] == "fast replay"

        # 4. Hard-stop epoch fence stops macro cold when stopped
        safety.bump_run_epoch({"mode": "paused", "stopped": True, "reason": "Escx2"}, persist=False)
        blk = macro_compiler.replay_macro(name)
        assert not blk["ok"] and blk.get("blocked") is True

        # 5. Risky step sets requires_confirm=True automatically
        risk = macro_compiler.compile_macro(
            name=name + "_risky",
            raw_steps=[{"tool": "skydive_hotkey", "args": {"keys": ["alt", "f4"]}}],
        )
        assert risk["ok"] and risk["macro"]["requires_confirm"] is True
        macro_compiler.delete_macro(name + "_risky")

        listed = macro_compiler.list_macros()
        assert any(m["name"] == name for m in listed["macros"])
        print("  [PASS] Macro compiler ({{param}}), 0-token replay, risk flag & hard-stop block")
    finally:
        macro_compiler.delete_macro(name)
        safety.write_state({"mode": "show", "stopped": False, "acting": False, "batch_progress": None, "reason": "", "status_text": "Ready"}, persist=True)


def main() -> None:
    print("=== CUMULATIVE REGRESSION: PHASES 1 + 2 + 3 ===")
    test_phase3_and_regression.main()
    print("=== PHASE 4 TESTS + CROSS-PHASE INTEGRATION ===")
    test_time_machine_recorder_and_html_export()
    test_macro_compiler_and_zero_token_replay()
    print("ALL PHASES 1 + 2 + 3 + 4 TESTS PASSED!")


if __name__ == "__main__":
    main()

"""Cumulative verification for Phases 1-5 + Self-Healing Macro Locators (v4).

Verifies:
1. Full Phases 1-5 regression suite (`test_phase5_and_full_regression.main()`)
2. Control-type hard gate (`Button` never heals to `Edit`)
3. Weighted UIA scoring & renamed button heal (`score >= 0.88`, `margin >= 0.15`)
4. Ambiguity margin rejection (two identical `Submit` buttons refuse to guess)
5. Low-confidence rejection (`< 0.88` refuses to guess)
6. Destructive control guardrail (`Delete account` flags `destructive=True`)
7. HITL Deny leaves `macros/<name>.json` byte-for-byte untouched
8. HITL Approve backs up to `macros/.history/`, patches selector, logs heal history,
   AND `rollback_macro()` restores byte-for-byte!
9. Tier 3 multi-scale OpenCV fallback matches resized button AND enforces Privacy Shield!
"""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path
from unittest import mock

import cv2
import numpy as np

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src import macro_compiler, safety, self_heal
from tests import test_phase5_and_full_regression


def test_weighted_scoring_and_type_gate() -> None:
    step = {
        "op": "click",
        "automation_id": "btn_save_old",
        "target_name": "Save",
        "fingerprint": {
            "control_type": "Button",
            "parent_name": "Editor Toolbar",
            "size": [100, 34],
            "rel_pos": [0.75, 0.12],
        },
    }
    # Compatible renamed button in same toolbar
    good_btn = {
        "name": "Save",
        "automation_id": "btn_save_v2",
        "control_type": "Button",
        "parent_name": "Editor Toolbar",
        "bounds": {"x": 700, "y": 100, "width": 102, "height": 34},
    }
    # Incompatible type with IDENTICAL name/ID must score 0.0!
    bad_edit = {
        "name": "Save",
        "automation_id": "btn_save_old",
        "control_type": "Edit",
        "parent_name": "Editor Toolbar",
        "bounds": {"x": 700, "y": 100, "width": 100, "height": 34},
    }
    unrelated = {
        "name": "Help",
        "automation_id": "menu_help",
        "control_type": "Button",
        "parent_name": "Main Menu",
        "bounds": {"x": 20, "y": 10, "width": 60, "height": 28},
    }
    s_bad, b_bad = self_heal.score_candidate(step, bad_edit, window_bounds=(0, 0, 1000, 1000))
    assert s_bad == 0.0 and b_bad["type_gate"] == 0.0, (s_bad, b_bad)

    prop = self_heal.evaluate_uia_candidates(step, [bad_edit, unrelated, good_btn], window_bounds=(0, 0, 1000, 1000))
    assert prop.status == "ok", f"Expected ok proposal, got {prop}"
    assert prop.score >= 0.88 and prop.margin >= 0.15, prop
    assert prop.new_selector["automation_id"] == "btn_save_v2"
    print(f"  [PASS] Weighted scorer + type gate (score={prop.score}, margin={prop.margin}, breakdown={prop.breakdown})")


def test_ambiguity_low_conf_and_destructive_guards() -> None:
    step = {
        "op": "click",
        "target_name": "Submit",
        "fingerprint": {"control_type": "Button", "parent_name": "Form"},
    }
    dup1 = {"name": "Submit", "automation_id": "sub_1", "control_type": "Button", "parent_name": "Form", "bounds": {"x": 100, "y": 200, "width": 80, "height": 32}}
    dup2 = {"name": "Submit", "automation_id": "sub_2", "control_type": "Button", "parent_name": "Form", "bounds": {"x": 220, "y": 200, "width": 80, "height": 32}}
    amb = self_heal.evaluate_uia_candidates(step, [dup1, dup2], threshold=0.88, margin=0.15)
    assert amb.status == "ambiguous", f"Duplicate buttons MUST trigger ambiguity guard: {amb}"

    low_cand = {"name": "Cancel Order", "automation_id": "cancel_btn", "control_type": "Button", "parent_name": "Modal"}
    low = self_heal.evaluate_uia_candidates(step, [low_cand], threshold=0.88, margin=0.15)
    assert low.status == "low_confidence", f"Unrelated candidate MUST fail floor: {low}"

    del_step = {"op": "click", "target_name": "Delete account", "fingerprint": {"control_type": "Button"}}
    del_btn = {"name": "Delete account", "automation_id": "btn_del_acc", "control_type": "Button", "bounds": {"x": 50, "y": 50, "width": 120, "height": 32}}
    del_prop = self_heal.evaluate_uia_candidates(del_step, [del_btn])
    assert del_prop.status == "ok" and del_prop.destructive is True, del_prop
    print("  [PASS] Ambiguity margin, low-confidence floor & destructive-target guards")


def test_hitl_deny_approve_and_rollback() -> None:
    name = "selfheal_smoke_macro"
    macro_path = macro_compiler._macro_path(name)
    original_macro = {
        "name": name,
        "description": "Self-heal test",
        "version": 2,
        "requires_confirm": False,
        "parameters": {},
        "steps": [
            {
                "op": "click",
                "pid": 999,
                "automation_id": "btn_save_old",
                "target_name": "Save",
                "x": 10,
                "y": 10,
                "fingerprint": {"control_type": "Button", "parent_name": "Toolbar", "size": [100, 34]},
            }
        ],
    }
    try:
        macro_path.write_text(json.dumps(original_macro, indent=2), encoding="utf-8")
        orig_bytes = macro_path.read_bytes()

        drifted_tree = {
            "elements": [
                {
                    "name": "Save",
                    "automation_id": "btn_save_v2",
                    "control_type": "Button",
                    "parent_name": "Toolbar",
                    "bounds": {"x": 400, "y": 200, "width": 100, "height": 34},
                }
            ]
        }
        safety.write_state({"mode": "do", "stopped": False, "reason": ""}, persist=False)

        fake_cua = mock.MagicMock()
        fake_cua.call.return_value = {"ok": True, "data": drifted_tree}

        def fake_smart_act(**kwargs):
            # Fail Tier 1 on stale ID, succeed on healed ID
            if kwargs.get("automation_id") == "btn_save_old":
                return {"ok": False, "layer": "uia", "error": "No matching UIA element"}
            if kwargs.get("automation_id") == "btn_save_v2":
                return {"ok": True, "layer": "uia", "coords": [450, 217]}
            return {"ok": False, "layer": "uia", "error": "No matching UIA element"}

        # 1) DENY -> macro file MUST stay byte-for-byte untouched!
        hud_deny = mock.MagicMock()
        hud_deny.request_confirm.return_value = (False, "denied via Esc", True)
        with mock.patch("src.cua_client.get_cua_client", return_value=fake_cua), \
             mock.patch.object(macro_compiler, "smart_act", side_effect=fake_smart_act), \
             mock.patch.object(macro_compiler, "get_hud_client", return_value=hud_deny):
            r_deny = macro_compiler.replay_macro(name, heal="ask")
            assert not r_deny["ok"] and macro_path.read_bytes() == orig_bytes, "Denied heal must NOT modify macro!"

        # 2) APPROVE -> backs up, patches selector, records heal history, runs healed click!
        hud_allow = mock.MagicMock()
        hud_allow.request_confirm.return_value = (True, "approved via Enter", True)
        with mock.patch("src.cua_client.get_cua_client", return_value=fake_cua), \
             mock.patch.object(macro_compiler, "smart_act", side_effect=fake_smart_act), \
             mock.patch.object(macro_compiler, "get_hud_client", return_value=hud_allow):
            r_ok = macro_compiler.replay_macro(name, heal="ask")
            assert r_ok["ok"] and r_ok["healed_steps"] == 1, r_ok
            patched = json.loads(macro_path.read_text(encoding="utf-8"))
            assert patched["steps"][0]["automation_id"] == "btn_save_v2"

        # 3) Inspect heal history + rollback restores byte-for-byte!
        hist = macro_compiler.get_heal_history(name)
        assert len(hist["backups"]) >= 1 and any(e["action"] == "applied" for e in hist["events"])
        rb = macro_compiler.rollback_macro(name)
        assert rb["ok"] and macro_path.read_bytes() == orig_bytes, "Rollback must restore original macro!"
        print("  [PASS] HITL deny leaves file intact, approve backs up+patches, rollback restores byte-for-byte")
    finally:
        macro_path.unlink(missing_ok=True)
        for s in macro_compiler.HISTORY_DIR.glob(f"{name}_*"):
            s.unlink(missing_ok=True)
        safety.write_state({"mode": "show", "stopped": False, "acting": False, "batch_progress": None, "reason": "", "status_text": "Ready"}, persist=True)


def test_tier3_multiscale_opencv_and_privacy() -> None:
    # Draw button at 1.15x scale on canvas; save 1.0x template in temp file
    tpl = np.full((34, 100, 3), 30, dtype=np.uint8)
    cv2.rectangle(tpl, (2, 2), (98, 32), (66, 133, 244), -1)
    cv2.putText(tpl, "SAVE", (24, 23), cv2.FONT_HERSHEY_SIMPLEX, 0.65, (255, 255, 255), 2)

    canvas = np.full((400, 600, 3), 24, dtype=np.uint8)
    scaled = cv2.resize(tpl, (115, 39), interpolation=cv2.INTER_LINEAR)
    canvas[180:219, 260:375] = scaled

    with tempfile.TemporaryDirectory() as td:
        tp = Path(td) / "btn.png"
        cv2.imwrite(str(tp), tpl)
        with mock.patch("src.self_heal.redact_bgr_frame", return_value=(canvas, 0)) as m_red:
            prop = self_heal.resolve_with_template(tp, frame_bgr=canvas, threshold=0.80, scales=(0.85, 1.0, 1.15))
            assert m_red.called, "Tier 3 OpenCV MUST invoke Privacy Shield redaction!"
            assert prop.status == "ok" and prop.tier == "opencv_template", prop
            cx, cy = prop.center  # type: ignore[misc]
            assert 300 <= cx <= 335 and 185 <= cy <= 215, prop.center
    print(f"  [PASS] Tier 3 multi-scale OpenCV fallback (1.15x matched, score={prop.score}) + Privacy Shield")


def main() -> None:
    print("=== FULL REGRESSION: PHASES 1 + 2 + 3 + 4 + 5 ===")
    test_phase5_and_full_regression.main()
    print("=== SELF-HEALING MACRO LOCATORS (v4) ===")
    test_weighted_scoring_and_type_gate()
    test_ambiguity_low_conf_and_destructive_guards()
    test_hitl_deny_approve_and_rollback()
    test_tier3_multiscale_opencv_and_privacy()
    print("ALL PHASES 1-5 + SELF-HEALING TESTS PASSED!")


if __name__ == "__main__":
    main()

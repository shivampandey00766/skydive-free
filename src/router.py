"""UI-first deterministic action router for Antigravity Skydive (Phase 1).

Tries the fastest, most reliable layer first before falling back to pixels:
  1. CDP DOM ref (`browser_click` / `browser_type` when `ref` is supplied)
  2. Windows UIA accessibility tree lookup (`target_name` or `automation_id`)
  3. Background `PostMessage` coordinates (`delivery_mode="background"`)
  4. Foreground pixel escalation (ONLY on `background_unavailable`, with
     automatic prior-HWND focus restoration)

Every dispatch is protected by the hard-stop epoch fence and Privacy Shield.
"""

from __future__ import annotations

import json
import time
from typing import Any, Literal

from src.cua_client import get_cua_client
from src.privacy import check_target_pid_privacy, check_text_or_field_privacy
from src.safety import (
    capture_foreground_hwnd,
    check_fence,
    check_text_safety,
    get_hud_client,
    get_run_epoch,
    log_action,
    mark_agent_input,
    push_cursor,
    push_ripple,
    restore_foreground_hwnd,
    write_state,
)
from src.win_compat import (
    _quick_region_sig,
    detect_obstacle,
    extract_browser_ids,
    get_process_exe_name,
    get_window_title,
    is_bg_unavailable,
    is_chromium_or_electron,
    is_unverifiable_bg_effect,
    resolve_window_id,
    wait_brief_change,
)


def _is_bg_unavailable(res: dict[str, Any]) -> bool:
    return is_bg_unavailable(res)


def _extract_elements(uia_data: Any) -> list[dict[str, Any]]:
    if isinstance(uia_data, dict):
        if isinstance(uia_data.get("elements"), list):
            return uia_data["elements"]
        sc = uia_data.get("structuredContent")
        if isinstance(sc, dict) and isinstance(sc.get("elements"), list):
            return sc["elements"]
        inner = uia_data.get("data")
        if isinstance(inner, dict) and isinstance(inner.get("elements"), list):
            return inner["elements"]
    return []


def _element_center(elem: dict[str, Any]) -> tuple[int, int] | None:
    for key in ("bounds", "rect", "bounding_rect", "frame"):
        b = elem.get(key)
        if isinstance(b, dict):
            if "left" in b and "right" in b and "top" in b and "bottom" in b:
                return int((b["left"] + b["right"]) / 2), int((b["top"] + b["bottom"]) / 2)
            if "x" in b and "y" in b and "width" in b and "height" in b:
                return int(b["x"] + b["width"] / 2), int(b["y"] + b["height"] / 2)
            if "x" in b and "y" in b and "w" in b and "h" in b:
                return int(b["x"] + b["w"] / 2), int(b["y"] + b["h"] / 2)
        elif isinstance(b, (list, tuple)) and len(b) == 4:
            x0, y0, v2, v3 = float(b[0]), float(b[1]), float(b[2]), float(b[3])
            # Heuristic: treat [x,y,w,h] vs [l,t,r,b] safely
            if v2 > x0 and v3 > y0 and (v2 - x0) > 4:
                return int((x0 + v2) / 2), int((y0 + v3) / 2)
            return int(x0 + v2 / 2), int(y0 + v3 / 2)
    if "x" in elem and "y" in elem:
        return int(elem["x"]), int(elem["y"])
    return None


def match_uia_element(
    elements: list[dict[str, Any]],
    target_name: str = "",
    automation_id: str = "",
    control_type: str = "",
) -> dict[str, Any] | None:
    """Rank UIA elements by exact automation_id, exact name, then substring name."""
    t_name = (target_name or "").strip().lower()
    a_id = (automation_id or "").strip().lower()
    c_type = (control_type or "").strip().lower()
    if not t_name and not a_id:
        return None

    best_score = -1
    best_elem: dict[str, Any] | None = None
    for el in elements:
        if not isinstance(el, dict):
            continue
        el_name = str(el.get("name") or el.get("title") or el.get("label") or "").strip().lower()
        el_aid = str(el.get("automation_id") or el.get("automationId") or el.get("id") or "").strip().lower()
        el_type = str(el.get("control_type") or el.get("role") or el.get("type") or "").strip().lower()

        if c_type and c_type not in el_type:
            continue
        score = -1
        if a_id and el_aid == a_id:
            score = 100
        elif t_name and el_name == t_name:
            score = 90
        elif t_name and t_name in el_name:
            score = 60 - min(20, max(0, len(el_name) - len(t_name)))
        elif a_id and a_id in el_aid:
            score = 50
        if score > best_score:
            best_score = score
            best_elem = el
    return best_elem


def smart_act(
    pid: int,
    action: Literal["click", "double_click", "right_click", "type", "scroll"] = "click",
    ref: str = "",
    target_name: str = "",
    automation_id: str = "",
    control_type: str = "",
    text: str = "",
    x: int | None = None,
    y: int | None = None,
    window_id: int | None = None,
    direction: Literal["up", "down", "left", "right"] = "down",
    amount: int = 6,
    confirm: bool = False,
    expected_epoch: int | None = None,
    annotate: bool = True,
) -> dict[str, Any]:
    """Execute one action using the fastest safe layer (CDP -> UIA -> Background -> Foreground)."""
    t0 = time.perf_counter()
    epoch = get_run_epoch() if expected_epoch is None else expected_epoch
    ok, msg = check_fence(epoch, require_do_mode=True)
    if not ok:
        return {"ok": False, "blocked": True, "layer": "fence", "error": msg}

    # Privacy Shield check before touching target app
    if action == "type":
        p_blocked, p_reason = check_text_or_field_privacy(pid, check_focused_uia=True)
        if p_blocked:
            log_action("skydive_smart_act", {"pid": pid, "action": action}, p_reason, "blocked")
            return {"ok": False, "blocked": True, "privacy_shield": True, "layer": "privacy", "error": p_reason}
        verdict = check_text_safety(text)
        if verdict.level != "safe" and not confirm:
            approved, reason, hud_ok = get_hud_client().request_confirm(
                title="Confirm risky text input",
                detail=f'Type: "{text[:90]}"',
                timeout_sec=30.0,
            )
            if not (hud_ok and approved):
                return {"ok": False, "needs_confirmation": not hud_ok, "denied": hud_ok, "layer": "safety", "error": reason or verdict.reason}
    else:
        wm = check_target_pid_privacy(pid)
        if wm.blocked:
            return {"ok": False, "blocked": True, "privacy_shield": True, "layer": "privacy", "error": wm.reason}

    cua = get_cua_client()
    label = target_name or automation_id or ref or action
    write_state({"acting": True, "action_label": f"{action} · {label[:20]}"}, persist=False)

    try:
        resolved_wid = window_id if window_id is not None else resolve_window_id(pid)
        before_title = get_window_title(resolved_wid)
        before_sig = _quick_region_sig(resolved_wid)
        exe_name = get_process_exe_name(pid)
        chromium = is_chromium_or_electron(pid)

        # -------- Layer 1: CDP DOM ref (cua-driver 0.22+ requires target_id + tab_id) --------
        if ref:
            ok, msg = check_fence(epoch, require_do_mode=True)
            if not ok:
                return {"ok": False, "blocked": True, "layer": "fence", "error": msg}
            bstate = cua.call("get_browser_state", {"pid": pid})
            tid, tab_id = extract_browser_ids(bstate)
            if tid and tab_id:
                if action == "type":
                    res = cua.call("browser_type", {"target_id": tid, "tab_id": tab_id, "ref": ref, "text": text})
                else:
                    res = cua.call("browser_click", {"target_id": tid, "tab_id": tab_id, "ref": ref})
                if res.get("ok"):
                    tc, sc, after_title = wait_brief_change(resolved_wid, before_title, before_sig)
                    obs = detect_obstacle(after_title, exe_name)
                    return {
                        **res,
                        "layer": "cdp",
                        "target_matched": ref,
                        "title_changed": tc,
                        "screen_changed": sc,
                        "after_title": after_title,
                        **({"obstacle": obs} if obs else {}),
                        "total_ms": round((time.perf_counter() - t0) * 1000.0, 1),
                    }

        # -------- Layer 2: Windows UIA Element lookup (auto-fills required window_id) --------
        matched_elem: dict[str, Any] | None = None
        tx, ty = x, y
        layer_hint = "background"
        if (target_name or automation_id) and (tx is None or ty is None or target_name):
            ok, msg = check_fence(epoch, require_do_mode=True)
            if not ok:
                return {"ok": False, "blocked": True, "layer": "fence", "error": msg}
            uia_args: dict[str, Any] = {"pid": pid}
            if resolved_wid is not None:
                uia_args["window_id"] = resolved_wid
            uia_res = cua.call("get_window_state", uia_args)
            if uia_res.get("ok"):
                matched_elem = match_uia_element(
                    _extract_elements(uia_res.get("data")),
                    target_name=target_name,
                    automation_id=automation_id,
                    control_type=control_type,
                )
                if matched_elem is not None:
                    center = _element_center(matched_elem)
                    if center is not None:
                        tx, ty = center
                        layer_hint = "uia"

        # If action only wants to type into already focused element without coordinates
        if action == "type" and (tx is None or ty is None):
            ok, msg = check_fence(epoch, require_do_mode=True)
            if not ok:
                return {"ok": False, "blocked": True, "layer": "fence", "error": msg}
            targs: dict[str, Any] = {"pid": pid, "text": text}
            if resolved_wid is not None:
                targs["window_id"] = resolved_wid
            res = cua.call("type_text", targs)
            used_layer = "background"
            if _is_bg_unavailable(res) or (chromium and is_unverifiable_bg_effect(res)):
                prev_hwnd = capture_foreground_hwnd()
                mark_agent_input()
                targs["delivery_mode"] = "foreground"
                try:
                    res = cua.call("type_text", targs)
                finally:
                    restore_foreground_hwnd(prev_hwnd)
                used_layer = "foreground"
            tc, sc, after_title = wait_brief_change(resolved_wid, before_title, before_sig)
            return {
                **res,
                "layer": used_layer,
                "title_changed": tc,
                "screen_changed": sc,
                "after_title": after_title,
                "total_ms": round((time.perf_counter() - t0) * 1000.0, 1),
            }

        if tx is None or ty is None:
            obs = detect_obstacle(before_title, exe_name)
            return {
                "ok": False,
                "layer": "uia",
                "error": f"No matching UIA element for target_name='{target_name}' automation_id='{automation_id}' and no fallback (x, y) provided.",
                "active_title": before_title,
                **({"obstacle": obs} if obs else {}),
                "next_hint": "Call skydive_capture_fast/smart to see the live window visually and pass (x, y) coordinates.",
            }

        if annotate:
            push_cursor(tx, ty, label=label[:22], duration_ms=105)
            push_ripple(
                tx, ty,
                kind="double" if action == "double_click" else ("right" if action == "right_click" else ("scroll" if action == "scroll" else "click")),
                direction=direction,
            )

        # -------- Layer 3: Background PostMessage dispatch --------
        ok, msg = check_fence(epoch, require_do_mode=True)
        if not ok:
            return {"ok": False, "blocked": True, "layer": "fence", "error": msg}

        if action == "scroll":
            args: dict[str, Any] = {"pid": pid, "direction": direction, "amount": amount, "by": "line", "x": tx, "y": ty}
            tool = "scroll"
        elif action == "type":
            cargs: dict[str, Any] = {"pid": pid, "x": tx, "y": ty}
            if resolved_wid is not None:
                cargs["window_id"] = resolved_wid
            cres = cua.call("click", cargs)
            if _is_bg_unavailable(cres) or (chromium and is_unverifiable_bg_effect(cres)):
                mark_agent_input()
                cargs["delivery_mode"] = "foreground"
                cua.call("click", cargs)
            ok, msg = check_fence(epoch, require_do_mode=True)
            if not ok:
                return {"ok": False, "blocked": True, "layer": "fence", "error": msg}
            targs = {"pid": pid, "text": text}
            if resolved_wid is not None:
                targs["window_id"] = resolved_wid
            res = cua.call("type_text", targs)
            used_layer = layer_hint
            if _is_bg_unavailable(res) or (chromium and is_unverifiable_bg_effect(res)):
                prev_hwnd = capture_foreground_hwnd()
                mark_agent_input()
                targs["delivery_mode"] = "foreground"
                try:
                    res = cua.call("type_text", targs)
                finally:
                    restore_foreground_hwnd(prev_hwnd)
                used_layer = "foreground"
            tc, sc, after_title = wait_brief_change(resolved_wid, before_title, before_sig)
            return {
                **res,
                "layer": used_layer,
                "coords": [tx, ty],
                "target_matched": (matched_elem or {}).get("name") or target_name or None,
                "title_changed": tc,
                "screen_changed": sc,
                "after_title": after_title,
                "total_ms": round((time.perf_counter() - t0) * 1000.0, 1),
            }
        else:
            tool = action
            args = {"pid": pid, "x": tx, "y": ty}

        if resolved_wid is not None:
            args["window_id"] = resolved_wid
        res = cua.call(tool, args)
        used_layer = layer_hint

        # -------- Layer 4: Foreground escalation + focus restoration --------
        # Also escalate Chromium/Electron clicks whose background effect is unverifiable!
        need_fg = _is_bg_unavailable(res) or (
            chromium and tool in ("click", "double_click", "right_click", "scroll") and is_unverifiable_bg_effect(res)
        )
        if need_fg:
            ok, msg = check_fence(epoch, require_do_mode=True)
            if not ok:
                return {"ok": False, "blocked": True, "layer": "fence", "error": msg}
            prev_hwnd = capture_foreground_hwnd()
            mark_agent_input()
            args["delivery_mode"] = "foreground"
            try:
                res = cua.call(tool, args)
            finally:
                restore_foreground_hwnd(prev_hwnd)
            used_layer = "foreground"

        tc, sc, after_title = wait_brief_change(resolved_wid, before_title, before_sig)
        obs = detect_obstacle(after_title, exe_name)
        write_state({"latency_ms": res.get("latency_ms")}, persist=False)
        log_action("skydive_smart_act", {"pid": pid, "action": action, "layer": used_layer, "x": tx, "y": ty}, json.dumps(res)[:300])
        out: dict[str, Any] = {
            **res,
            "layer": used_layer,
            "coords": [tx, ty],
            "target_matched": (matched_elem or {}).get("name") or target_name or None,
            "title_changed": tc,
            "screen_changed": sc,
            "after_title": after_title,
            "total_ms": round((time.perf_counter() - t0) * 1000.0, 1),
        }
        if obs:
            out["obstacle"] = obs
        elif res.get("ok") and not sc and tool in ("click", "double_click"):
            out["next_hint"] = "Click executed, but window pixels/title did not change. Capture a fresh frame to check coordinates or whether a modal/profile picker needs a foreground click."
        return out
    finally:
        write_state({"acting": False, "action_label": ""}, persist=False)

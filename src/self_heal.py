"""Self-healing UI locator engine for Antigravity Skydive macros (v4).

Design principles (zero new dependencies, <1 ms UIA scoring, zero false-positive guesses):
1. Control-type / role compatibility is a HARD GATE (Button never heals to Edit/Pane).
2. Weighted multi-signal scoring:
     - Accessible Name similarity (difflib SequenceMatcher) : 0.35
     - AutomationId token Jaccard overlap                   : 0.25
     - Parent / container context match                     : 0.20
     - Relative window position proximity                   : 0.10
     - Size / aspect ratio similarity                       : 0.10
3. Dual numerical guardrails:
     - Absolute confidence floor  >= 0.88 (default)
     - Ambiguity runner-up margin >= 0.15 (default)
4. Destructive-control guardrail: labels like Delete/Pay/Send ALWAYS require explicit confirm.
5. Tier 3 OpenCV multi-scale template fallback ALWAYS passes through Phase 1 Privacy Shield.
"""

from __future__ import annotations

import difflib
import math
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import cv2
import mss
import numpy as np

from src.local_triage import find_template_in_frame
from src.privacy import redact_bgr_frame

DEFAULT_CONFIDENCE_THRESHOLD = 0.88
DEFAULT_AMBIGUITY_MARGIN = 0.15
DEFAULT_TEMPLATE_THRESHOLD = 0.85

# Compatible UIA control-type groups (prevents clicking Edit/Text/Pane instead of Button)
_CONTROL_GROUPS = {
    "button": "button",
    "splitbutton": "button",
    "hyperlink": "button",
    "edit": "input",
    "combobox": "input",
    "document": "input",
    "checkbox": "toggle",
    "radiobutton": "toggle",
    "menuitem": "menu",
    "tabitem": "tab",
    "listitem": "item",
    "treeitem": "item",
    "dataitem": "item",
}

DESTRUCTIVE_TARGET_RE = re.compile(
    r"\b(delete|remove|erase|format|wipe|send|submit\s+payment|pay|buy|purchase|checkout|"
    r"transfer|wire|destroy|uninstall|reset|close\s+account|deactivate|revoke|publish)\b",
    re.I,
)


@dataclass
class HealProposal:
    status: str  # "ok" | "low_confidence" | "ambiguous" | "none" | "privacy_blocked"
    tier: str = ""  # "uia_weighted" | "opencv_template"
    score: float = 0.0
    runner_up_score: float = 0.0
    margin: float = 0.0
    destructive: bool = False
    reason: str = ""
    breakdown: dict[str, float] = field(default_factory=dict)
    candidate: dict[str, Any] | None = None
    new_selector: dict[str, Any] = field(default_factory=dict)
    center: tuple[int, int] | None = None
    bounds: tuple[int, int, int, int] | None = None  # x0, y0, x1, y1
    top_candidates: list[dict[str, Any]] = field(default_factory=list)


def _norm_type(value: str) -> str:
    raw = (value or "").strip().lower().replace("controltype.", "").replace("_", "").replace(" ", "")
    return _CONTROL_GROUPS.get(raw, raw)


def _tokenize_id(value: str) -> set[str]:
    if not value:
        return set()
    # Split snake_case, kebab-case, dot.case, and camelCase cleanly
    spaced = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", value)
    return {t for t in re.split(r"[^a-zA-Z0-9]+", spaced.lower()) if t}


def _elem_name(el: dict[str, Any]) -> str:
    return str(el.get("name") or el.get("title") or el.get("label") or "").strip()


def _elem_aid(el: dict[str, Any]) -> str:
    return str(el.get("automation_id") or el.get("automationId") or el.get("id") or "").strip()


def _elem_type(el: dict[str, Any]) -> str:
    return str(el.get("control_type") or el.get("role") or el.get("type") or "").strip()


def _elem_parent(el: dict[str, Any]) -> str:
    return str(el.get("parent_name") or el.get("parent") or el.get("container") or "").strip()


def _elem_rect(el: dict[str, Any]) -> tuple[int, int, int, int] | None:
    for key in ("bounds", "rect", "bounding_rect", "frame"):
        b = el.get(key)
        if isinstance(b, dict):
            if all(k in b for k in ("left", "top", "right", "bottom")):
                return int(b["left"]), int(b["top"]), int(b["right"]), int(b["bottom"])
            if all(k in b for k in ("x", "y", "width", "height")):
                x0, y0 = int(b["x"]), int(b["y"])
                return x0, y0, x0 + int(b["width"]), y0 + int(b["height"])
            if all(k in b for k in ("x", "y", "w", "h")):
                x0, y0 = int(b["x"]), int(b["y"])
                return x0, y0, x0 + int(b["w"]), y0 + int(b["h"])
        elif isinstance(b, (list, tuple)) and len(b) == 4:
            x0, y0, v2, v3 = int(b[0]), int(b[1]), int(b[2]), int(b[3])
            if v2 > x0 and v3 > y0 and (v2 - x0) > 4:
                return x0, y0, v2, v3
            return x0, y0, x0 + v2, y0 + v3
    if "x" in el and "y" in el:
        cx, cy = int(el["x"]), int(el["y"])
        return cx - 12, cy - 12, cx + 12, cy + 12
    return None


def _string_sim(a: str, b: str) -> float:
    al, bl = a.strip().lower(), b.strip().lower()
    if not al or not bl:
        return 0.0
    if al == bl:
        return 1.0
    return difflib.SequenceMatcher(None, al, bl).ratio()


def _jaccard_sim(a: str, b: str) -> float:
    ta, tb = _tokenize_id(a), _tokenize_id(b)
    if not ta or not tb:
        return 0.0
    return len(ta & tb) / float(len(ta | tb))


def is_destructive_target(*labels: str) -> bool:
    return any(bool(DESTRUCTIVE_TARGET_RE.search(str(s or ""))) for s in labels)


def extract_fingerprint(
    elem: dict[str, Any],
    window_bounds: tuple[int, int, int, int] | None = None,
    template_file: str = "",
) -> dict[str, Any]:
    """Capture a lightweight drift-resilient element fingerprint for macro v2 steps."""
    rect = _elem_rect(elem)
    fp: dict[str, Any] = {
        "control_type": _elem_type(elem),
        "parent_name": _elem_parent(elem),
    }
    if rect:
        x0, y0, x1, y1 = rect
        w, h = max(1, x1 - x0), max(1, y1 - y0)
        fp["size"] = [w, h]
        if window_bounds:
            wl, wt, wr, wb = window_bounds
            ww, wh = max(1, wr - wl), max(1, wb - wt)
            fp["rel_pos"] = [round(((x0 + x1) * 0.5 - wl) / ww, 4), round(((y0 + y1) * 0.5 - wt) / wh, 4)]
    if template_file:
        fp["template_file"] = template_file
    return fp


def score_candidate(
    step: dict[str, Any],
    candidate: dict[str, Any],
    window_bounds: tuple[int, int, int, int] | None = None,
) -> tuple[float, dict[str, float]]:
    """Return (composite_score in [0, 1], per-signal breakdown) for one UIA candidate."""
    fp = step.get("fingerprint") if isinstance(step.get("fingerprint"), dict) else {}

    # Hard Gate: control-type compatibility (0.0 immediately on incompatible type)
    want_type = _norm_type(str(fp.get("control_type") or step.get("control_type") or ""))
    got_type = _norm_type(_elem_type(candidate))
    if want_type and got_type and want_type != got_type:
        return 0.0, {"type_gate": 0.0}

    want_name = str(step.get("target_name") or step.get("label") or "")
    got_name = _elem_name(candidate)
    want_aid = str(step.get("automation_id") or "")
    got_aid = _elem_aid(candidate)
    want_parent = str(fp.get("parent_name") or "")
    got_parent = _elem_parent(candidate)

    # Weight dynamically across signals that exist on the target (re-normalized to 1.0)
    weighted_sum = 0.0
    total_w = 0.0
    breakdown: dict[str, float] = {"type_gate": 1.0}

    if want_name:
        ns = _string_sim(want_name, got_name)
        weighted_sum += 0.35 * ns
        total_w += 0.35
        breakdown["name"] = round(ns, 3)

    if want_aid:
        # Blend token Jaccard with string similarity so single-suffix version drift (e.g. _old -> _v2) heals cleanly
        jac = _jaccard_sim(want_aid, got_aid)
        seq = _string_sim(want_aid, got_aid)
        ids = max(jac, 0.55 * seq + 0.45 * jac)
        weighted_sum += 0.25 * ids
        total_w += 0.25
        breakdown["automation_id"] = round(ids, 3)

    if want_parent:
        ps = _string_sim(want_parent, got_parent) if got_parent else 0.0
        weighted_sum += 0.20 * ps
        total_w += 0.20
        breakdown["parent"] = round(ps, 3)

    rect = _elem_rect(candidate)
    if rect and isinstance(fp.get("rel_pos"), (list, tuple)) and len(fp["rel_pos"]) == 2 and window_bounds:
        wl, wt, wr, wb = window_bounds
        ww, wh = max(1, wr - wl), max(1, wb - wt)
        rx = ((rect[0] + rect[2]) * 0.5 - wl) / ww
        ry = ((rect[1] + rect[3]) * 0.5 - wt) / wh
        dist = math.hypot(rx - float(fp["rel_pos"][0]), ry - float(fp["rel_pos"][1]))
        pos_s = max(0.0, 1.0 - dist * 2.4)
        weighted_sum += 0.10 * pos_s
        total_w += 0.10
        breakdown["position"] = round(pos_s, 3)

    if rect and isinstance(fp.get("size"), (list, tuple)) and len(fp["size"]) == 2:
        tw, th = max(1.0, float(fp["size"][0])), max(1.0, float(fp["size"][1]))
        cw, ch = max(1.0, float(rect[2] - rect[0])), max(1.0, float(rect[3] - rect[1]))
        size_s = 0.5 * (min(tw, cw) / max(tw, cw) + min(th, ch) / max(th, ch))
        weighted_sum += 0.10 * size_s
        total_w += 0.10
        breakdown["size"] = round(size_s, 3)

    if total_w <= 0.0:
        return 0.0, breakdown
    return round(weighted_sum / total_w, 4), breakdown


def evaluate_uia_candidates(
    step: dict[str, Any],
    elements: list[dict[str, Any]],
    window_bounds: tuple[int, int, int, int] | None = None,
    threshold: float = DEFAULT_CONFIDENCE_THRESHOLD,
    margin: float = DEFAULT_AMBIGUITY_MARGIN,
) -> HealProposal:
    """Rank UIA candidates and enforce absolute floor, ambiguity margin & intent gates."""
    scored: list[tuple[float, dict[str, float], dict[str, Any]]] = []
    for el in elements:
        if not isinstance(el, dict):
            continue
        sc, brk = score_candidate(step, el, window_bounds=window_bounds)
        if sc > 0.0:
            scored.append((sc, brk, el))

    if not scored:
        return HealProposal(status="none", tier="uia_weighted", reason="Zero compatible UIA candidates found.")

    scored.sort(key=lambda item: item[0], reverse=True)
    top_score, top_brk, top_el = scored[0]
    runner_up = scored[1][0] if len(scored) > 1 else 0.0
    gap = round(top_score - runner_up, 4)

    top_summary = [
        {
            "name": _elem_name(el),
            "automation_id": _elem_aid(el),
            "control_type": _elem_type(el),
            "score": sc,
            "bounds": list(_elem_rect(el) or ()),
        }
        for sc, _, el in scored[:3]
    ]

    rect = _elem_rect(top_el)
    center = ((rect[0] + rect[2]) // 2, (rect[1] + rect[3]) // 2) if rect else None
    destructive = is_destructive_target(
        str(step.get("target_name", "")),
        str(step.get("label", "")),
        _elem_name(top_el),
    )

    if top_score < float(threshold):
        return HealProposal(
            status="low_confidence",
            tier="uia_weighted",
            score=top_score,
            runner_up_score=runner_up,
            margin=gap,
            destructive=destructive,
            reason=f"Best candidate score {top_score:.2f} < floor {threshold:.2f} (refusing to guess).",
            breakdown=top_brk,
            top_candidates=top_summary,
        )

    if len(scored) > 1 and gap < float(margin):
        return HealProposal(
            status="ambiguous",
            tier="uia_weighted",
            score=top_score,
            runner_up_score=runner_up,
            margin=gap,
            destructive=destructive,
            reason=f"Ambiguous candidates (top {top_score:.2f} vs runner-up {runner_up:.2f}, margin {gap:.2f} < {margin:.2f}).",
            breakdown=top_brk,
            top_candidates=top_summary,
        )

    new_selector: dict[str, Any] = {}
    if _elem_aid(top_el):
        new_selector["automation_id"] = _elem_aid(top_el)
    if _elem_name(top_el):
        new_selector["target_name"] = _elem_name(top_el)
    if center:
        new_selector["x"], new_selector["y"] = int(center[0]), int(center[1])

    return HealProposal(
        status="ok",
        tier="uia_weighted",
        score=top_score,
        runner_up_score=runner_up,
        margin=gap,
        destructive=destructive,
        reason="High-confidence unique UIA match.",
        breakdown=top_brk,
        candidate=top_el,
        new_selector=new_selector,
        center=center,
        bounds=rect,
        top_candidates=top_summary,
    )


def resolve_with_template(
    template_path: str | Path,
    frame_bgr: np.ndarray | None = None,
    threshold: float = DEFAULT_TEMPLATE_THRESHOLD,
    scales: tuple[float, ...] = (0.85, 1.0, 1.15),
    monitor_left: int = 0,
    monitor_top: int = 0,
    step_label: str = "",
) -> HealProposal:
    """Tier 3 multi-scale OpenCV template fallback — ALWAYS runs Privacy Shield first."""
    tp = Path(template_path)
    if not tp.exists():
        return HealProposal(status="none", tier="opencv_template", reason=f"Template file missing: {tp}")
    tpl = cv2.imread(str(tp), cv2.IMREAD_COLOR)
    if tpl is None:
        return HealProposal(status="none", tier="opencv_template", reason=f"Unreadable template image: {tp}")

    if frame_bgr is None:
        with mss.mss() as sct:
            mon = sct.monitors[1] if len(sct.monitors) > 1 else sct.monitors[0]
            raw = sct.grab(mon)
            frame_bgr = np.frombuffer(raw.bgra, dtype=np.uint8).reshape((raw.height, raw.width, 4))[:, :, :3]
            monitor_left = int(mon.get("left", 0))
            monitor_top = int(mon.get("top", 0))

    # Mandatory Privacy Shield redaction BEFORE visual matching
    safe_frame, _ = redact_bgr_frame(frame_bgr, monitor_left=monitor_left, monitor_top=monitor_top)

    best_score = -1.0
    best_res: dict[str, Any] | None = None
    best_scale = 1.0
    for sc in scales:
        if sc <= 0.1:
            continue
        if abs(sc - 1.0) < 0.01:
            cur_tpl = tpl
        else:
            nh = max(4, int(round(tpl.shape[0] * sc)))
            nw = max(4, int(round(tpl.shape[1] * sc)))
            cur_tpl = cv2.resize(tpl, (nw, nh), interpolation=cv2.INTER_AREA if sc < 1.0 else cv2.INTER_LINEAR)
        res = find_template_in_frame(safe_frame, cur_tpl, threshold=threshold)
        if res.get("ok") and float(res.get("score", 0.0)) > best_score:
            best_score = float(res["score"])
            best_res = res
            best_scale = sc

    if not best_res or not best_res.get("found") or not best_res.get("bounds"):
        return HealProposal(
            status="low_confidence",
            tier="opencv_template",
            score=max(0.0, round(best_score, 4)),
            reason=f"Template match {max(0.0, best_score):.2f} < floor {threshold:.2f}.",
        )

    x0, y0, x1, y1 = [int(v) for v in best_res["bounds"]]
    cx, cy = (x0 + x1) // 2 + monitor_left, (y0 + y1) // 2 + monitor_top
    bounds = (x0 + monitor_left, y0 + monitor_top, x1 + monitor_left, y1 + monitor_top)
    return HealProposal(
        status="ok",
        tier="opencv_template",
        score=round(best_score, 4),
        runner_up_score=0.0,
        margin=round(best_score, 4),
        destructive=is_destructive_target(step_label),
        reason=f"Privacy-shielded OpenCV template matched at scale {best_scale:.2f}.",
        breakdown={"template_score": round(best_score, 4), "scale": best_scale},
        new_selector={"x": cx, "y": cy},
        center=(cx, cy),
        bounds=bounds,
    )

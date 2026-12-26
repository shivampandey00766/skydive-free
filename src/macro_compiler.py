"""Record-Once Macro Compiler & zero-token skill replayer (Phase 4).

Converts recorded action traces (from Time-Machine sessions, `logs/actions.jsonl`,
or explicit step lists) into clean, parameterized JSON skills stored under `macros/`.
Replays locally through Phase 1's UI-first router (`smart_act`), Privacy Shield,
and hard-stop `run_epoch` fence — 0 LLM tokens needed on repeat runs!
"""

from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Any

from src.router import _element_center, _extract_elements, match_uia_element, smart_act
from src.safety import (
    AUDIT_LOG,
    PROJECT_ROOT,
    check_fence,
    check_hotkey_safety,
    check_text_safety,
    clear_overlay,
    get_hud_client,
    get_run_epoch,
    write_state,
)
from src.self_heal import (
    DEFAULT_AMBIGUITY_MARGIN,
    DEFAULT_CONFIDENCE_THRESHOLD,
    evaluate_uia_candidates,
    resolve_with_template,
)

MACROS_DIR = PROJECT_ROOT / "macros"
HISTORY_DIR = MACROS_DIR / ".history"
MACROS_DIR.mkdir(parents=True, exist_ok=True)
HISTORY_DIR.mkdir(parents=True, exist_ok=True)
MAX_HISTORY_SNAPSHOTS = 10

_ACTION_TOOL_MAP = {
    "click": "click",
    "skydive_click": "click",
    "double_click": "double_click",
    "right_click": "right_click",
    "skydive_type": "type",
    "type_text": "type",
    "skydive_scroll": "scroll",
    "scroll": "scroll",
    "skydive_smart_act": "smart_act",
    "skydive_hotkey": "hotkey",
    "skydive_press_key": "key",
}


def _safe_name(name: str) -> str:
    clean = re.sub(r"[^a-zA-Z0-9_-]+", "_", (name or "").strip()).strip("_").lower()
    return clean[:48] or "macro"


def _macro_path(name: str) -> Path:
    return MACROS_DIR / f"{_safe_name(name)}.json"


def _apply_params(value: Any, params: dict[str, Any]) -> Any:
    if isinstance(value, str):
        def repl(m: re.Match[str]) -> str:
            key = m.group(1)
            return str(params[key]) if key in params else m.group(0)
        return re.sub(r"\{\{\s*([a-zA-Z0-9_]+)\s*\}\}", repl, value)
    if isinstance(value, list):
        return [_apply_params(v, params) for v in value]
    if isinstance(value, dict):
        return {k: _apply_params(v, params) for k, v in value.items()}
    return value


def _normalize_trace_step(raw: dict[str, Any]) -> tuple[dict[str, Any] | None, bool]:
    tool = str(raw.get("op") or raw.get("tool") or "").lower()
    args = raw.get("args") if isinstance(raw.get("args"), dict) else raw
    action_type = _ACTION_TOOL_MAP.get(tool)
    if not action_type:
        return None, False

    needs_confirm = False
    if action_type == "type":
        text = str(args.get("text", ""))
        if text and text != "<blocked>":
            if check_text_safety(text).level != "safe":
                needs_confirm = True
        step: dict[str, Any] = {"op": "type", "text": text}
    elif action_type == "hotkey":
        keys = list(args.get("keys", []))
        if check_hotkey_safety(keys).level != "safe":
            needs_confirm = True
        step = {"op": "hotkey", "keys": keys}
    elif action_type == "key":
        step = {"op": "key", "key": str(args.get("key", ""))}
    elif action_type == "scroll":
        step = {
            "op": "scroll",
            "direction": str(args.get("direction", "down")),
            "amount": int(args.get("amount", 6)),
        }
        if args.get("x") is not None and args.get("y") is not None:
            step["x"], step["y"] = int(args["x"]), int(args["y"])
    else:
        step = {"op": action_type if action_type != "smart_act" else str(args.get("action", "click"))}
        if args.get("x") is not None and args.get("y") is not None:
            step["x"], step["y"] = int(args["x"]), int(args["y"])
        if args.get("ref"):
            step["ref"] = str(args["ref"])
        if args.get("target_name"):
            step["target_name"] = str(args["target_name"])
        if args.get("automation_id"):
            step["automation_id"] = str(args["automation_id"])
        if args.get("label"):
            step["label"] = str(args["label"])
        if args.get("text"):
            step["text"] = str(args["text"])

    if args.get("pid") is not None:
        step["pid"] = int(args["pid"])
    if args.get("window_id") is not None:
        step["window_id"] = int(args["window_id"])
    return step, needs_confirm


def compile_macro(
    name: str,
    raw_steps: list[dict[str, Any]],
    parameters: dict[str, str] | None = None,
    description: str = "",
) -> dict[str, Any]:
    """Compile trace entries into a parameterized JSON skill under `macros/`."""
    compiled_steps: list[dict[str, Any]] = []
    requires_confirm = False
    param_defaults: dict[str, str] = {}

    for raw in raw_steps:
        step, flagged = _normalize_trace_step(raw)
        if step is None:
            continue
        if flagged:
            requires_confirm = True
        # Auto-replace explicit parameter literal values with {{param}} placeholders
        if parameters and "text" in step and isinstance(step["text"], str):
            for pname, pval in parameters.items():
                if pval and pval in step["text"]:
                    step["text"] = step["text"].replace(pval, f"{{{{{pname}}}}}")
                    param_defaults[pname] = pval
        compiled_steps.append(step)

    if not compiled_steps:
        return {"ok": False, "error": "No replayable action steps found to compile."}

    if parameters:
        for k, v in parameters.items():
            param_defaults.setdefault(k, str(v))

    safe_n = _safe_name(name)
    macro = {
        "name": safe_n,
        "description": description or f"Compiled macro ({len(compiled_steps)} steps)",
        "created_at": time.time(),
        "version": 1,
        "requires_confirm": requires_confirm,
        "parameters": param_defaults,
        "steps": compiled_steps,
    }
    path = _macro_path(safe_n)
    path.write_text(json.dumps(macro, indent=2), encoding="utf-8")
    return {"ok": True, "path": str(path), "macro": macro}


def load_recent_audit_steps(last_n: int = 25) -> list[dict[str, Any]]:
    if not AUDIT_LOG.exists():
        return []
    try:
        lines = [ln.strip() for ln in AUDIT_LOG.read_text(encoding="utf-8").splitlines() if ln.strip()]
    except OSError:
        return []
    items: list[dict[str, Any]] = []
    for ln in lines[-max(1, last_n):]:
        try:
            items.append(json.loads(ln))
        except json.JSONDecodeError:
            continue
    return items


def list_macros() -> dict[str, Any]:
    out: list[dict[str, Any]] = []
    for p in sorted(MACROS_DIR.glob("*.json")):
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
            out.append(
                {
                    "name": d.get("name", p.stem),
                    "description": d.get("description", ""),
                    "step_count": len(d.get("steps", [])),
                    "parameters": list((d.get("parameters") or {}).keys()),
                    "requires_confirm": bool(d.get("requires_confirm", False)),
                    "path": str(p),
                }
            )
        except (OSError, json.JSONDecodeError):
            continue
    return {"ok": True, "count": len(out), "macros": out}


def delete_macro(name: str) -> dict[str, Any]:
    p = _macro_path(name)
    if not p.exists():
        return {"ok": False, "error": f"Macro not found: {name}"}
    p.unlink()
    return {"ok": True, "deleted": _safe_name(name)}


def _heal_log_path(name: str) -> Path:
    return HISTORY_DIR / f"{_safe_name(name)}_heals.jsonl"


def _append_heal_event(name: str, event: dict[str, Any]) -> None:
    try:
        HISTORY_DIR.mkdir(parents=True, exist_ok=True)
        with _heal_log_path(name).open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"ts": time.time(), **event}, ensure_ascii=False) + "\n")
    except OSError:
        pass


def backup_macro(name: str) -> Path | None:
    """Create a timestamped snapshot under macros/.history/ before any approved patch."""
    p = _macro_path(name)
    if not p.exists():
        return None
    HISTORY_DIR.mkdir(parents=True, exist_ok=True)
    safe_n = _safe_name(name)
    stamp = time.strftime("%Y%m%d_%H%M%S")
    snap = HISTORY_DIR / f"{safe_n}_{stamp}_{time.time_ns() % 1000000:06d}.json"
    snap.write_bytes(p.read_bytes())
    # Cap history per macro cleanly
    snaps = sorted(HISTORY_DIR.glob(f"{safe_n}_*.json"))
    for old in snaps[:-MAX_HISTORY_SNAPSHOTS]:
        try:
            old.unlink(missing_ok=True)
        except OSError:
            pass
    return snap


def patch_macro_step(
    name: str,
    step_idx: int,
    new_selector: dict[str, Any],
    heal_meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Atomically patch one macro step AFTER explicit human approval, preserving backup."""
    p = _macro_path(name)
    if not p.exists():
        return {"ok": False, "error": f"Macro not found: {name}"}
    macro = json.loads(p.read_text(encoding="utf-8"))
    steps = macro.get("steps", [])
    if not (0 <= step_idx < len(steps)):
        return {"ok": False, "error": f"Invalid step index: {step_idx}"}

    snap = backup_macro(name)
    old_step = dict(steps[step_idx])
    updated = dict(old_step)
    updated.update(new_selector)
    steps[step_idx] = updated
    macro["steps"] = steps
    macro["version"] = max(2, int(macro.get("version", 1)))
    macro["updated_at"] = time.time()

    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(macro, indent=2), encoding="utf-8")
    tmp.replace(p)

    _append_heal_event(
        name,
        {
            "action": "applied",
            "step": step_idx + 1,
            "old": {k: old_step.get(k) for k in ("automation_id", "target_name", "x", "y") if k in old_step},
            "new": new_selector,
            "backup": snap.name if snap else "",
            **(heal_meta or {}),
        },
    )
    return {"ok": True, "backup": str(snap) if snap else "", "updated_step": updated}


def get_heal_history(name: str, limit: int = 30) -> dict[str, Any]:
    safe_n = _safe_name(name)
    log_p = _heal_log_path(safe_n)
    events: list[dict[str, Any]] = []
    if log_p.exists():
        try:
            for ln in log_p.read_text(encoding="utf-8").splitlines()[-max(1, limit):]:
                if ln.strip():
                    events.append(json.loads(ln))
        except (OSError, json.JSONDecodeError):
            pass
    snaps = sorted(str(s.name) for s in HISTORY_DIR.glob(f"{safe_n}_*.json"))
    return {"ok": True, "name": safe_n, "events": events, "backups": snaps}


def rollback_macro(name: str, version_file: str = "") -> dict[str, Any]:
    """Restore a macro from its latest (or named) backup in macros/.history/."""
    safe_n = _safe_name(name)
    snaps = sorted(HISTORY_DIR.glob(f"{safe_n}_*.json"))
    if not snaps:
        return {"ok": False, "error": f"No backup snapshots found for macro: {safe_n}"}
    target_snap = None
    if version_file:
        cand = HISTORY_DIR / Path(version_file).name
        if cand.exists() and cand.name.startswith(f"{safe_n}_"):
            target_snap = cand
        else:
            return {"ok": False, "error": f"Backup not found: {version_file}"}
    else:
        target_snap = snaps[-1]

    dest = _macro_path(safe_n)
    tmp = dest.with_suffix(".json.tmp")
    tmp.write_bytes(target_snap.read_bytes())
    tmp.replace(dest)
    _append_heal_event(safe_n, {"action": "rollback", "restored_from": target_snap.name})
    return {"ok": True, "name": safe_n, "restored_from": target_snap.name, "path": str(dest)}


def _try_self_heal_step(
    macro_name: str,
    step_idx: int,
    step: dict[str, Any],
    threshold: float,
    margin: float,
    epoch: int,
) -> tuple[bool, dict[str, Any] | None, str]:
    """Attempt Tier 2 UIA weighted scoring -> Tier 3 Privacy-Shielded OpenCV -> HITL confirm."""
    from src.cua_client import get_cua_client

    pid = int(step.get("pid", 0))
    proposal = None
    if pid > 0:
        uia_res = get_cua_client().call("get_window_state", {"pid": pid})
        if uia_res.get("ok"):
            elems = _extract_elements(uia_res.get("data"))
            proposal = evaluate_uia_candidates(step, elems, threshold=threshold, margin=margin)

    # Fallback to Tier 3 multi-scale OpenCV template if saved on step fingerprint
    fp = step.get("fingerprint") if isinstance(step.get("fingerprint"), dict) else {}
    tpl_file = str(fp.get("template_file") or "")
    if (proposal is None or proposal.status != "ok") and tpl_file:
        tpl_path = Path(tpl_file)
        if not tpl_path.is_absolute():
            tpl_path = PROJECT_ROOT / tpl_file
        tpl_prop = resolve_with_template(tpl_path, step_label=str(step.get("target_name") or step.get("label") or ""))
        if tpl_prop.status == "ok" or proposal is None:
            proposal = tpl_prop

    if proposal is None:
        return False, None, "Self-healing found no UIA or template source."

    if proposal.status != "ok":
        _append_heal_event(
            macro_name,
            {
                "action": f"rejected_{proposal.status}",
                "step": step_idx + 1,
                "tier": proposal.tier,
                "score": proposal.score,
                "margin": proposal.margin,
                "reason": proposal.reason,
                "top_candidates": proposal.top_candidates[:2],
            },
        )
        return False, None, proposal.reason

    # Highlight proposed target on the overlay with a glowing amber box BEFORE asking!
    hud = get_hud_client()
    if proposal.bounds:
        x0, y0, x1, y1 = proposal.bounds
        hud.send(
            {
                "type": "annotate",
                "items": [
                    {
                        "kind": "box",
                        "x": x0,
                        "y": y0,
                        "w": max(20, x1 - x0),
                        "h": max(20, y1 - y0),
                        "label": f"Heal? ({proposal.score:.2f})",
                        "color": "#F59E0B",
                        "created_at": time.time(),
                        "expires_at": time.time() + 35.0,
                    }
                ],
                "replace": True,
            }
        )

    old_lbl = str(step.get("automation_id") or step.get("target_name") or "target")
    new_lbl = str(proposal.new_selector.get("automation_id") or proposal.new_selector.get("target_name") or proposal.center)
    risk_tag = " [RISKY]" if proposal.destructive else ""
    approved, reason, hud_ok = hud.request_confirm(
        title=f"Heal step {step_idx + 1}{risk_tag} ({proposal.score:.2f}, Δ{proposal.margin:.2f})",
        detail=f"{old_lbl} → {new_lbl} [{proposal.tier}]",
        timeout_sec=30.0,
    )
    clear_overlay()

    if not approved:
        _append_heal_event(
            macro_name,
            {
                "action": "user_denied",
                "step": step_idx + 1,
                "tier": proposal.tier,
                "score": proposal.score,
                "margin": proposal.margin,
                "reason": reason or ("HUD offline" if not hud_ok else "denied"),
            },
        )
        return False, None, f"Heal declined ({reason or 'denied'}); macro file left untouched."

    ok_ep, msg_ep = check_fence(epoch, require_do_mode=True)
    if not ok_ep:
        return False, None, msg_ep

    patch_macro_step(
        macro_name,
        step_idx,
        proposal.new_selector,
        heal_meta={"tier": proposal.tier, "score": proposal.score, "margin": proposal.margin, "breakdown": proposal.breakdown},
    )
    healed_step = {**step, **proposal.new_selector}
    return True, healed_step, f"Healed via {proposal.tier} (score={proposal.score:.2f}, margin={proposal.margin:.2f})"


def replay_macro(
    name: str,
    params: dict[str, Any] | None = None,
    preview: bool = False,
    dry_run: bool = False,
    heal: str | bool = "ask",
    confidence_threshold: float = DEFAULT_CONFIDENCE_THRESHOLD,
    ambiguity_margin: float = DEFAULT_AMBIGUITY_MARGIN,
) -> dict[str, Any]:
    """Replay a compiled macro locally with zero LLM tokens behind Phase 1's epoch fence.

    `heal="ask"` (default) triggers weighted UIA + redacted OpenCV template fallback ONLY
    when exact Tier 1 lookup misses, and ALWAYS prompts via HUD before patching or clicking.
    Pass `heal="off"` or `heal=False` for strict fail-fast replay.
    """
    p = _macro_path(name)
    if not p.exists():
        return {"ok": False, "error": f"Macro not found: {name}"}
    macro = json.loads(p.read_text(encoding="utf-8"))
    merged_params = {**(macro.get("parameters") or {}), **(params or {})}
    steps = [_apply_params(s, merged_params) for s in macro.get("steps", [])]

    if dry_run:
        return {"ok": True, "dry_run": True, "name": macro["name"], "steps": steps, "tokens_used": 0}

    epoch = get_run_epoch()
    ok, msg = check_fence(epoch, require_do_mode=True)
    if not ok:
        return {"ok": False, "blocked": True, "error": msg}

    if preview or macro.get("requires_confirm"):
        approved, reason, hud_ok = get_hud_client().request_confirm(
            title=f"Replay macro: {macro['name']}",
            detail=f"{len(steps)} steps (0 LLM tokens)" + (" · contains sensitive op" if macro.get("requires_confirm") else ""),
            timeout_sec=30.0,
        )
        if not approved:
            return {"ok": False, "cancelled": True, "hud_available": hud_ok, "error": reason}

    heal_enabled = str(heal).lower() not in ("off", "false", "0", "none") if isinstance(heal, str) else bool(heal)
    t0 = time.perf_counter()
    results: list[dict[str, Any]] = []
    healed_count = 0
    total = len(steps)
    try:
        for idx, step in enumerate(steps, start=1):
            ok_ep, msg_ep = check_fence(epoch, require_do_mode=True)
            if not ok_ep:
                return {
                    "ok": False,
                    "blocked": True,
                    "completed": idx - 1,
                    "total": total,
                    "tokens_used": 0,
                    "error": msg_ep,
                    "results": results,
                }
            op = str(step.get("op", "click")).lower()
            write_state(
                {"acting": True, "batch_progress": {"current": idx, "total": total, "label": f"Macro: {op}"}},
                persist=False,
            )
            if op in ("click", "double_click", "right_click", "type", "scroll"):
                has_semantic = bool(step.get("automation_id") or step.get("target_name"))
                # When healing is enabled on a semantic step, avoid blindly clicking stale (x, y) on Tier 1 miss
                tier1_x = None if (heal_enabled and has_semantic and not step.get("ref")) else step.get("x")
                tier1_y = None if (heal_enabled and has_semantic and not step.get("ref")) else step.get("y")
                r = smart_act(
                    pid=int(step.get("pid", 0)),
                    action=op,  # type: ignore[arg-type]
                    ref=str(step.get("ref", "")),
                    target_name=str(step.get("target_name", "")),
                    automation_id=str(step.get("automation_id", "")),
                    text=str(step.get("text", "")),
                    x=tier1_x,
                    y=tier1_y,
                    window_id=step.get("window_id"),
                    direction=step.get("direction", "down"),
                    amount=int(step.get("amount", 6)),
                    expected_epoch=epoch,
                )
                # Tier 2 / Tier 3 prompt-on-drift healing ONLY when Tier 1 misses the element
                if (
                    not r.get("ok")
                    and heal_enabled
                    and not r.get("blocked")
                    and not r.get("privacy_shield")
                    and ("no matching uia element" in str(r.get("error", "")).lower() or r.get("layer") == "uia")
                ):
                    healed_ok, healed_step, hmsg = _try_self_heal_step(
                        macro_name=macro["name"],
                        step_idx=idx - 1,
                        step=step,
                        threshold=confidence_threshold,
                        margin=ambiguity_margin,
                        epoch=epoch,
                    )
                    if healed_ok and healed_step is not None:
                        healed_count += 1
                        r = smart_act(
                            pid=int(healed_step.get("pid", 0)),
                            action=op,  # type: ignore[arg-type]
                            ref=str(healed_step.get("ref", "")),
                            target_name=str(healed_step.get("target_name", "")),
                            automation_id=str(healed_step.get("automation_id", "")),
                            text=str(healed_step.get("text", "")),
                            x=healed_step.get("x"),
                            y=healed_step.get("y"),
                            window_id=healed_step.get("window_id"),
                            direction=healed_step.get("direction", "down"),
                            amount=int(healed_step.get("amount", 6)),
                            expected_epoch=epoch,
                        )
                        r["healed"] = True
                        r["heal_note"] = hmsg
                    else:
                        r = {**r, "healed": False, "heal_error": hmsg}
            elif op == "key":
                from src.cua_client import get_cua_client
                r = get_cua_client().call("press_key", {"pid": int(step.get("pid", 0)), "key": str(step.get("key", ""))})
            elif op == "hotkey":
                from src.cua_client import get_cua_client
                r = get_cua_client().call("hotkey", {"keys": list(step.get("keys", []))})
            else:
                r = {"ok": False, "error": f"Unsupported macro op: {op}"}
            results.append({"step": idx, "op": op, **r})
            if not r.get("ok"):
                return {
                    "ok": False,
                    "completed": idx,
                    "total": total,
                    "healed_steps": healed_count,
                    "tokens_used": 0,
                    "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1),
                    "results": results,
                }
        return {
            "ok": True,
            "name": macro["name"],
            "completed": total,
            "total": total,
            "healed_steps": healed_count,
            "tokens_used": 0,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1),
            "results": results,
        }
    finally:
        write_state({"acting": False, "action_label": "", "batch_progress": None}, persist=False)

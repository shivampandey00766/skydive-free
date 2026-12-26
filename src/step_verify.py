"""Step-level post-condition verification for Antigravity Skydive (prevents skipped steps).

Ensures multi-step workflows NEVER blindly march past a Chrome Profile Picker,
modal dialog, or unloaded page. Every step can declare an explicit post-condition:
  - `expect_title`: wait until a visible window title matches (case-insensitive)
  - `expect_change`: wait until a target screen region visibly changes
  - `expect_uia_name`: wait until a named UIA element (e.g. "Address and search bar") appears
If the post-condition fails within timeout, `skydive_batch` halts cleanly instead
of silently skipping ahead!
"""

from __future__ import annotations

import time
from typing import Any

from src.local_triage import wait_for_region_change
from src.safety import check_fence, get_run_epoch


def list_visible_titles() -> list[dict[str, Any]]:
    import win32gui
    import win32process

    rows: list[dict[str, Any]] = []

    def cb(hwnd: int, _extra: Any) -> bool:
        if not win32gui.IsWindowVisible(hwnd):
            return True
        title = win32gui.GetWindowText(hwnd).strip()
        if not title:
            return True
        l, t, r, b = win32gui.GetWindowRect(hwnd)
        if (r - l) < 60 or (b - t) < 40:
            return True
        try:
            _, pid = win32process.GetWindowThreadProcessId(hwnd)
        except Exception:
            pid = 0
        rows.append(
            {
                "window_id": int(hwnd),
                "pid": int(pid),
                "title": title,
                "bounds": {"left": int(l), "top": int(t), "width": int(r - l), "height": int(b - t)},
            }
        )
        return True

    try:
        win32gui.EnumWindows(cb, None)
    except Exception:
        pass
    return rows


def wait_for_window_title(
    must_contain: list[str] | str,
    exclude: list[str] | None = None,
    timeout_ms: int = 8000,
    poll_ms: int = 150,
    expected_epoch: int | None = None,
) -> dict[str, Any]:
    """Wait until a visible window title matches ALL substrings in `must_contain` (or any if pipe-separated)."""
    t0 = time.perf_counter()
    epoch = get_run_epoch() if expected_epoch is None else expected_epoch
    raw_list = [must_contain] if isinstance(must_contain, str) else list(must_contain)
    groups = [[p.strip().lower() for p in item.split("|") if p.strip()] for item in raw_list if item and item.strip()]
    excl = [e.strip().lower() for e in (exclude or []) if e and e.strip()]
    deadline = time.monotonic() + max(200, min(30000, int(timeout_ms))) / 1000.0
    sleep_s = max(0.05, min(0.5, int(poll_ms) / 1000.0))

    while time.monotonic() < deadline:
        ok_ep, msg_ep = check_fence(epoch, require_do_mode=False)
        if not ok_ep:
            return {"ok": False, "verified": False, "blocked": True, "error": msg_ep}
        for row in list_visible_titles():
            tl = row["title"].lower()
            if any(e in tl for e in excl):
                continue
            if all(any(opt in tl for opt in grp) for grp in groups):
                return {
                    "ok": True,
                    "verified": True,
                    "window": row,
                    "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1),
                }
        time.sleep(sleep_s)

    return {
        "ok": False,
        "verified": False,
        "error": f"Post-condition failed: no window title matched {must_contain} within {timeout_ms} ms",
        "seen_titles": [r["title"] for r in list_visible_titles()[:10]],
        "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1),
    }


def find_uia_element_by_name(
    pid: int,
    name_substrings: list[str],
    control_types: list[str] | None = None,
) -> dict[str, Any] | None:
    """Fast local UIA COM lookup inside `pid`'s window (works even without cua-driver round-trip)."""
    try:
        import comtypes
        import comtypes.client
        import win32gui
        import win32process

        target_hwnds: list[int] = []

        def cb(h: int, _extra: Any) -> bool:
            if not win32gui.IsWindowVisible(h):
                return True
            _, wpid = win32process.GetWindowThreadProcessId(h)
            if wpid == pid:
                l, t, r, b = win32gui.GetWindowRect(h)
                if (r - l) > 100 and (b - t) > 80:
                    target_hwnds.append(int(h))
            return True

        win32gui.EnumWindows(cb, None)
        if not target_hwnds:
            return None

        subs = [s.strip().lower() for s in name_substrings if s.strip()]
        want_types = {c.strip().lower() for c in (control_types or []) if c.strip()}

        comtypes.CoInitialize()
        try:
            uia_mod = comtypes.client.GetModule("UIAutomationCore.dll")
            uia = comtypes.client.CreateObject(uia_mod.CUIAutomation, interface=uia_mod.IUIAutomation)
            cond = uia.CreateTrueCondition()
            for hwnd in target_hwnds:
                root = uia.ElementFromHandle(hwnd)
                if not root:
                    continue
                arr = root.FindAll(uia_mod.TreeScope_Descendants, cond)
                if not arr:
                    continue
                for i in range(min(arr.Length, 450)):
                    el = arr.GetElement(i)
                    nm = str(el.CurrentName or "").strip()
                    nml = nm.lower()
                    if not nm:
                        continue
                    if not any(s in nml for s in subs):
                        continue
                    ctype_id = int(el.CurrentControlType or 0)
                    ctype_map = {50000: "button", 50004: "edit", 50005: "hyperlink", 50020: "text", 50026: "group", 50030: "document", 50033: "pane"}
                    ct_name = ctype_map.get(ctype_id, str(ctype_id))
                    if want_types and ct_name not in want_types:
                        continue
                    rect = el.CurrentBoundingRectangle
                    w = int(rect.right - rect.left)
                    h = int(rect.bottom - rect.top)
                    if w < 8 or h < 8:
                        continue
                    return {
                        "name": nm,
                        "control_type": ct_name,
                        "bounds": [int(rect.left), int(rect.top), int(rect.right), int(rect.bottom)],
                        "center": [int((rect.left + rect.right) // 2), int((rect.top + rect.bottom) // 2)],
                        "hwnd": hwnd,
                    }
        finally:
            try:
                comtypes.CoUninitialize()
            except Exception:
                pass
    except Exception:
        pass
    return None


def verify_post_condition(step: dict[str, Any], expected_epoch: int) -> dict[str, Any]:
    """Evaluate optional `expect_title`, `expect_uia_name`, or `expect_change` on a batch step."""
    timeout_ms = int(step.get("verify_timeout_ms", 8000))
    if step.get("expect_title"):
        res = wait_for_window_title(
            step["expect_title"],
            exclude=step.get("expect_title_exclude"),
            timeout_ms=timeout_ms,
            expected_epoch=expected_epoch,
        )
        if not res.get("verified"):
            return res
    if step.get("expect_uia_name") and step.get("pid"):
        subs = [step["expect_uia_name"]] if isinstance(step["expect_uia_name"], str) else list(step["expect_uia_name"])
        deadline = time.monotonic() + max(300, timeout_ms) / 1000.0
        found = None
        while time.monotonic() < deadline:
            ok_ep, msg_ep = check_fence(expected_epoch, require_do_mode=False)
            if not ok_ep:
                return {"ok": False, "verified": False, "blocked": True, "error": msg_ep}
            found = find_uia_element_by_name(int(step["pid"]), subs)
            if found:
                break
            time.sleep(0.2)
        if not found:
            return {"ok": False, "verified": False, "error": f"Post-condition failed: UIA element {subs} not found"}
    if isinstance(step.get("expect_change"), dict):
        reg = step["expect_change"]
        cr = wait_for_region_change(
            x=int(reg.get("x", 0)),
            y=int(reg.get("y", 0)),
            w=int(reg.get("w", 400)),
            h=int(reg.get("h", 300)),
            timeout_ms=timeout_ms,
            diff_threshold=float(reg.get("diff_threshold", 4.0)),
        )
        if not cr.get("changed"):
            return {"ok": False, "verified": False, "error": "Post-condition failed: expected screen region did not change"}
    return {"ok": True, "verified": True}

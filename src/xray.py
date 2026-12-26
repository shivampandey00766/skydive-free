"""Lightweight on-demand Hover X-Ray UIA inspector for Antigravity Skydive (Phase 2).

Runs strictly on demand (0% CPU when disabled). Uses a dedicated STA thread with
Windows UIA COM `ElementFromPoint` to read the element's Name, ControlType,
AutomationId, IsPassword flag, and screen bounding rect under the cursor.
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import threading
import time
from typing import Any, Callable

# Minimal UIA ControlTypeId -> readable label map
CONTROL_TYPES = {
    50000: "Button",
    50001: "Calendar",
    50002: "CheckBox",
    50003: "ComboBox",
    50004: "Edit",
    50005: "Hyperlink",
    50006: "Image",
    50007: "ListItem",
    50008: "List",
    50009: "Menu",
    50010: "MenuBar",
    50011: "MenuItem",
    50012: "ProgressBar",
    50013: "RadioButton",
    50014: "ScrollBar",
    50015: "Slider",
    50016: "Spinner",
    50017: "StatusBar",
    50018: "Tab",
    50019: "TabItem",
    50020: "Text",
    50021: "ToolBar",
    50022: "ToolTip",
    50023: "Tree",
    50024: "TreeItem",
    50025: "Custom",
    50026: "Group",
    50027: "Thumb",
    50028: "DataGrid",
    50029: "DataItem",
    50030: "Document",
    50031: "SplitButton",
    50032: "Window",
    50033: "Pane",
    50034: "Header",
    50035: "HeaderItem",
    50036: "Table",
    50037: "TitleBar",
    50038: "Separator",
}


class POINT(ctypes.Structure):
    _fields_ = [("x", wt.LONG), ("y", wt.LONG)]


class XRayInspector:
    def __init__(self, on_update: Callable[[dict[str, Any] | None], None], poll_hz: float = 6.0) -> None:
        self._on_update = on_update
        self._interval = max(0.08, 1.0 / max(1.0, poll_hz))
        self._enabled = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_sig: tuple[Any, ...] | None = None

    @property
    def enabled(self) -> bool:
        return self._enabled.is_set()

    def set_enabled(self, flag: bool) -> None:
        if flag:
            if self._thread is None or not self._thread.is_alive():
                self._stop.clear()
                self._thread = threading.Thread(target=self._loop, name="skydive-xray", daemon=True)
                self._thread.start()
            self._enabled.set()
        else:
            self._enabled.clear()
            self._last_sig = None
            self._on_update(None)

    def stop(self) -> None:
        self._stop.set()
        self._enabled.set()  # wake worker cleanly
        self._on_update(None)

    def _loop(self) -> None:
        uia = None
        uia_mod = None
        comtypes_mod = None
        try:
            import comtypes
            import comtypes.client

            comtypes_mod = comtypes
            comtypes.CoInitialize()
            uia_mod = comtypes.client.GetModule("UIAutomationCore.dll")
            uia = comtypes.client.CreateObject(uia_mod.CUIAutomation, interface=uia_mod.IUIAutomation)
        except Exception:
            uia = None

        user32 = ctypes.WinDLL("user32")
        user32.GetCursorPos.argtypes = [ctypes.POINTER(wt.POINT)]
        pt = wt.POINT()

        try:
            while not self._stop.is_set():
                if not self._enabled.wait(timeout=0.5):
                    continue
                if self._stop.is_set():
                    break
                if not self._enabled.is_set():
                    continue
                user32.GetCursorPos(ctypes.byref(pt))
                info = self._probe(uia, pt.x, pt.y)
                sig = (
                    info.get("name"),
                    info.get("automation_id"),
                    info.get("control_type"),
                    tuple(info.get("bounds") or ()),
                    info.get("cursor_x"),
                    info.get("cursor_y"),
                )
                if sig != self._last_sig and self._enabled.is_set() and not self._stop.is_set():
                    self._last_sig = sig
                    self._on_update(info)
                time.sleep(self._interval)
        finally:
            if comtypes_mod is not None:
                try:
                    comtypes_mod.CoUninitialize()
                except Exception:
                    pass

    def _probe(self, uia: Any, x: int, y: int) -> dict[str, Any]:
        base = {
            "cursor_x": int(x),
            "cursor_y": int(y),
            "name": "",
            "control_type": "Point",
            "automation_id": "",
            "is_password": False,
            "bounds": None,
        }
        if uia is None:
            return base
        try:
            # IUIAutomation::ElementFromPoint takes tagPOINT struct
            elem = uia.ElementFromPoint(wt.POINT(int(x), int(y)))
            if not elem:
                return base
            rect = elem.CurrentBoundingRectangle
            ctype_id = int(elem.CurrentControlType or 0)
            is_pw = bool(elem.CurrentIsPassword)
            name = "" if is_pw else str(elem.CurrentName or "")
            aid = str(elem.CurrentAutomationId or "")
            w = max(0, int(rect.right - rect.left))
            h = max(0, int(rect.bottom - rect.top))
            return {
                "cursor_x": int(x),
                "cursor_y": int(y),
                "name": name[:80],
                "control_type": CONTROL_TYPES.get(ctype_id, f"Type {ctype_id}"),
                "automation_id": aid[:60],
                "is_password": is_pw,
                "bounds": [int(rect.left), int(rect.top), int(rect.right), int(rect.bottom)] if (w > 1 and h > 1) else None,
            }
        except Exception:
            return base

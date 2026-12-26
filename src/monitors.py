"""Multi-monitor enumeration with per-display DPI scaling (Phase 5).

Uses private `ctypes.WinDLL` instances (never mutating global `ctypes.windll`
argtypes) so coordinates stay 1:1 physical pixels across mixed-DPI displays.
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
from dataclasses import asdict, dataclass
from typing import Any

MDT_EFFECTIVE_DPI = 0
MONITORINFOF_PRIMARY = 1


class _RECT(ctypes.Structure):
    _fields_ = [("left", wt.LONG), ("top", wt.LONG), ("right", wt.LONG), ("bottom", wt.LONG)]


class _MONITORINFOEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wt.DWORD),
        ("rcMonitor", _RECT),
        ("rcWork", _RECT),
        ("dwFlags", wt.DWORD),
        ("szDevice", wt.WCHAR * 32),
    ]


@dataclass(frozen=True)
class MonitorSpec:
    index: int
    device: str
    left: int
    top: int
    width: int
    height: int
    dpi: int
    scale: float
    primary: bool

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _monitor_dpi(hmon: int) -> int:
    try:
        shcore = ctypes.WinDLL("shcore")
        shcore.GetDpiForMonitor.argtypes = [
            wt.HANDLE, ctypes.c_int, ctypes.POINTER(wt.UINT), ctypes.POINTER(wt.UINT)
        ]
        shcore.GetDpiForMonitor.restype = ctypes.c_long
        dx = wt.UINT(96)
        dy = wt.UINT(96)
        hr = shcore.GetDpiForMonitor(hmon, MDT_EFFECTIVE_DPI, ctypes.byref(dx), ctypes.byref(dy))
        if hr == 0 and dx.value >= 72:
            return int(dx.value)
    except Exception:
        pass
    return 96


_dpi_init_done = False


def _ensure_dpi_awareness() -> None:
    global _dpi_init_done
    if _dpi_init_done:
        return
    _dpi_init_done = True
    try:
        u32 = ctypes.WinDLL("user32")
        u32.SetProcessDpiAwarenessContext.argtypes = [ctypes.c_void_p]
        u32.SetProcessDpiAwarenessContext.restype = wt.BOOL
        if u32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)):
            return
    except Exception:
        pass
    try:
        ctypes.WinDLL("shcore").SetProcessDpiAwareness(2)
    except Exception:
        pass


def enumerate_monitors() -> list[MonitorSpec]:
    """Return all connected monitors with exact physical bounds and effective DPI scale."""
    _ensure_dpi_awareness()
    user32 = ctypes.WinDLL("user32")
    MONENUMPROC = ctypes.WINFUNCTYPE(wt.BOOL, wt.HANDLE, wt.HDC, ctypes.POINTER(_RECT), wt.LPARAM)
    user32.EnumDisplayMonitors.argtypes = [wt.HDC, ctypes.POINTER(_RECT), MONENUMPROC, wt.LPARAM]
    user32.EnumDisplayMonitors.restype = wt.BOOL
    user32.GetMonitorInfoW.argtypes = [wt.HANDLE, ctypes.POINTER(_MONITORINFOEXW)]
    user32.GetMonitorInfoW.restype = wt.BOOL

    raw: list[MonitorSpec] = []

    def cb(hmon: int, _hdc: int, _rect: Any, _data: int) -> bool:
        mi = _MONITORINFOEXW()
        mi.cbSize = ctypes.sizeof(_MONITORINFOEXW)
        if not user32.GetMonitorInfoW(hmon, ctypes.byref(mi)):
            return True
        dpi = _monitor_dpi(hmon)
        scale = max(1.0, min(3.0, dpi / 96.0))
        l, t, r, b = int(mi.rcMonitor.left), int(mi.rcMonitor.top), int(mi.rcMonitor.right), int(mi.rcMonitor.bottom)
        raw.append(
            MonitorSpec(
                index=len(raw),
                device=str(mi.szDevice),
                left=l,
                top=t,
                width=max(1, r - l),
                height=max(1, b - t),
                dpi=dpi,
                scale=round(scale, 3),
                primary=bool(mi.dwFlags & MONITORINFOF_PRIMARY),
            )
        )
        return True

    user32.EnumDisplayMonitors(None, None, MONENUMPROC(cb), 0)
    if not raw:
        sw = int(user32.GetSystemMetrics(0) or 1920)
        sh = int(user32.GetSystemMetrics(1) or 1080)
        raw.append(MonitorSpec(0, "PRIMARY", 0, 0, sw, sh, 96, 1.0, True))
    # Sort primary first so index 0 is always the main display
    raw.sort(key=lambda m: (not m.primary, m.index))
    return [
        MonitorSpec(i, m.device, m.left, m.top, m.width, m.height, m.dpi, m.scale, m.primary)
        for i, m in enumerate(raw)
    ]


def list_monitors_dict() -> dict[str, Any]:
    mons = enumerate_monitors()
    return {
        "ok": True,
        "count": len(mons),
        "monitors": [m.to_dict() for m in mons],
    }

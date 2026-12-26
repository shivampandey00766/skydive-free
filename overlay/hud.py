"""Native Win32 per-pixel-alpha Antigravity Skydive HUD & click-through overlay.

Features:
- Zero-copy PyCairo ARGB32 -> CreateDIBSection -> UpdateLayeredWindow (60 FPS, zero chroma fringe).
- Per-Monitor-v2 DPI aware so coordinates match mss & cua-driver 1:1 on 125%/150%/200% displays.
- Embedded loopback TCP JSON-lines IPC (<0.5 ms push latency, instant bidirectional events).
- Focus-free WS_EX_NOACTIVATE floating capsule matching Google Antigravity's obsidian-glass design.
- OpenAI Skydive parity: Show/Do sliding switch, animated waveform, ambient screen-edge glow aura,
  dedicated ghost cursor with trail & nameplate, click/scroll/drag ripples, smooth curved arrows,
  freehand sketches, callouts, inline batch step ticker, inline safety Allow/Deny card,
  draggable pill with magnetic top-edge snapping, collapsible gravity-well orb,
  "Your Mouse Wins" auto-pause, global Escx2 emergency stop, and Ctrl+Shift+Space toggle.
"""

from __future__ import annotations

import argparse
import ctypes
import ctypes.wintypes as wt
import json
import math
import os
import queue
import sys
import time
from pathlib import Path
from typing import Any

import cairo
import cv2
import mss
import numpy as np

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from overlay.renderer import (
    CursorState,
    EMERALD_BRIGHT,
    G_BLUE,
    PillMetrics,
    Ripple,
    SKY,
    VIOLET,
    compute_pill_window_size,
    ease_out_cubic,
    hex_to_rgb,
    render_fullscreen,
    render_pill,
)
from src.ipc import HudClient, HudIpcServer
from src.monitors import MonitorSpec, enumerate_monitors
from src.privacy import redact_bgr_frame
from src.safety import (
    LOGS_DIR,
    OVERLAY_FILE,
    STATE_FILE,
    default_state,
    mark_hud_process,
    read_overlay,
    read_state,
    restore_foreground_hwnd,
    write_state,
)
from src.xray import XRayInspector

INBOX_FILE = LOGS_DIR / "inbox.jsonl"

# ---------------------------------------------------------------------------
# DPI Awareness (must run before querying screen metrics or creating HWNDs)
# ---------------------------------------------------------------------------
def _enable_dpi_awareness() -> None:
    user32 = ctypes.windll.user32
    try:
        user32.SetProcessDpiAwarenessContext.argtypes = [ctypes.c_void_p]
        user32.SetProcessDpiAwarenessContext.restype = wt.BOOL
        if user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)):
            return
    except Exception:
        pass
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try:
            user32.SetProcessDPIAware()
        except Exception:
            pass


_enable_dpi_awareness()

# ---------------------------------------------------------------------------
# Win32 Constants & 64-bit-safe Prototypes
# ---------------------------------------------------------------------------
WS_POPUP = 0x80000000
WS_VISIBLE = 0x10000000
WS_EX_LAYERED = 0x00080000
WS_EX_TRANSPARENT = 0x00000020
WS_EX_TOPMOST = 0x00000008
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_NOACTIVATE = 0x08000000

WM_DESTROY = 0x0002
WM_CLOSE = 0x0010
WM_MOUSEACTIVATE = 0x0021
WM_SETCURSOR = 0x0020
WM_KEYDOWN = 0x0100
WM_CHAR = 0x0102
WM_MOUSEMOVE = 0x0200
WM_LBUTTONDOWN = 0x0201
WM_LBUTTONUP = 0x0202
WM_RBUTTONUP = 0x0205
WM_MOUSELEAVE = 0x02A3
MA_NOACTIVATE = 3
MA_ACTIVATE = 1
GWL_EXSTYLE = -20

SW_SHOWNOACTIVATE = 4
HWND_TOPMOST = -1
SWP_NOACTIVATE = 0x0010
SWP_NOMOVE = 0x0002
SWP_NOSIZE = 0x0001
SWP_SHOWWINDOW = 0x0040

PM_REMOVE = 0x0001
ULW_ALPHA = 0x00000002
AC_SRC_OVER = 0x00
AC_SRC_ALPHA = 0x01
BI_RGB = 0
DIB_RGB_COLORS = 0

SM_CXSCREEN = 0
SM_CYSCREEN = 1

VK_ESCAPE = 0x1B
VK_RETURN = 0x0D
VK_BACK = 0x08
VK_CONTROL = 0x11
VK_SHIFT = 0x10
VK_ALT = 0x12
VK_SPACE = 0x20
VK_X = 0x58

IDC_ARROW = 32512
IDC_CROSS = 32515
IDC_HAND = 32649
IDC_SIZEALL = 32646

MF_STRING = 0x0000
MF_CHECKED = 0x0008
MF_SEPARATOR = 0x0800
TPM_RETURNCMD = 0x0100
TPM_RIGHTBUTTON = 0x0002
TPM_NONOTIFY = 0x0080

TME_LEAVE = 0x00000002

user32 = ctypes.WinDLL("user32")
gdi32 = ctypes.WinDLL("gdi32")
kernel32 = ctypes.WinDLL("kernel32")

WNDPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)


class WNDCLASSEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wt.UINT),
        ("style", wt.UINT),
        ("lpfnWndProc", WNDPROC),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", wt.HINSTANCE),
        ("hIcon", wt.HICON),
        ("hCursor", wt.HANDLE),
        ("hbrBackground", wt.HBRUSH),
        ("lpszMenuName", wt.LPCWSTR),
        ("lpszClassName", wt.LPCWSTR),
        ("hIconSm", wt.HICON),
    ]


class POINT(ctypes.Structure):
    _fields_ = [("x", wt.LONG), ("y", wt.LONG)]


class SIZE(ctypes.Structure):
    _fields_ = [("cx", wt.LONG), ("cy", wt.LONG)]


class BLENDFUNCTION(ctypes.Structure):
    _fields_ = [
        ("BlendOp", ctypes.c_ubyte),
        ("BlendFlags", ctypes.c_ubyte),
        ("SourceConstantAlpha", ctypes.c_ubyte),
        ("AlphaFormat", ctypes.c_ubyte),
    ]


class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wt.DWORD),
        ("biWidth", wt.LONG),
        ("biHeight", wt.LONG),
        ("biPlanes", wt.WORD),
        ("biBitCount", wt.WORD),
        ("biCompression", wt.DWORD),
        ("biSizeImage", wt.DWORD),
        ("biXPelsPerMeter", wt.LONG),
        ("biYPelsPerMeter", wt.LONG),
        ("biClrUsed", wt.DWORD),
        ("biClrImportant", wt.DWORD),
    ]


class BITMAPINFO(ctypes.Structure):
    _fields_ = [("bmiHeader", BITMAPINFOHEADER), ("bmiColors", wt.DWORD * 3)]


class TRACKMOUSEEVENT(ctypes.Structure):
    _fields_ = [
        ("cbSize", wt.DWORD),
        ("dwFlags", wt.DWORD),
        ("hwndTrack", wt.HWND),
        ("dwHoverTime", wt.DWORD),
    ]


class MSG(ctypes.Structure):
    _fields_ = [
        ("hwnd", wt.HWND),
        ("message", wt.UINT),
        ("wParam", wt.WPARAM),
        ("lParam", wt.LPARAM),
        ("time", wt.DWORD),
        ("pt", POINT),
    ]


# Explicit 64-bit argtypes / restypes
kernel32.GetModuleHandleW.argtypes = [wt.LPCWSTR]
kernel32.GetModuleHandleW.restype = wt.HMODULE

user32.DefWindowProcW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
user32.DefWindowProcW.restype = ctypes.c_ssize_t
user32.RegisterClassExW.argtypes = [ctypes.POINTER(WNDCLASSEXW)]
user32.RegisterClassExW.restype = wt.ATOM
user32.CreateWindowExW.argtypes = [
    wt.DWORD, wt.LPCWSTR, wt.LPCWSTR, wt.DWORD,
    ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
    wt.HWND, wt.HMENU, wt.HINSTANCE, wt.LPVOID,
]
user32.CreateWindowExW.restype = wt.HWND
user32.ShowWindow.argtypes = [wt.HWND, ctypes.c_int]
user32.DestroyWindow.argtypes = [wt.HWND]
user32.SetWindowPos.argtypes = [wt.HWND, wt.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wt.UINT]
user32.GetDC.argtypes = [wt.HWND]
user32.GetDC.restype = wt.HDC
user32.ReleaseDC.argtypes = [wt.HWND, wt.HDC]
user32.UpdateLayeredWindow.argtypes = [
    wt.HWND, wt.HDC, ctypes.POINTER(POINT), ctypes.POINTER(SIZE),
    wt.HDC, ctypes.POINTER(POINT), wt.COLORREF, ctypes.POINTER(BLENDFUNCTION), wt.DWORD,
]
user32.UpdateLayeredWindow.restype = wt.BOOL
user32.GetSystemMetrics.argtypes = [ctypes.c_int]
user32.GetSystemMetrics.restype = ctypes.c_int
user32.GetDpiForSystem.restype = wt.UINT
user32.GetCursorPos.argtypes = [ctypes.POINTER(POINT)]
user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
user32.GetAsyncKeyState.restype = ctypes.c_short
user32.LoadCursorW.argtypes = [wt.HINSTANCE, wt.LPCWSTR]
user32.LoadCursorW.restype = wt.HANDLE
user32.SetCursor.argtypes = [wt.HANDLE]
user32.TrackMouseEvent.argtypes = [ctypes.POINTER(TRACKMOUSEEVENT)]
user32.SetCapture.argtypes = [wt.HWND]
user32.ReleaseCapture.restype = wt.BOOL
user32.PeekMessageW.argtypes = [ctypes.POINTER(MSG), wt.HWND, wt.UINT, wt.UINT, wt.UINT]
user32.PeekMessageW.restype = wt.BOOL
user32.TranslateMessage.argtypes = [ctypes.POINTER(MSG)]
user32.DispatchMessageW.argtypes = [ctypes.POINTER(MSG)]
user32.CreatePopupMenu.restype = wt.HMENU
user32.AppendMenuW.argtypes = [wt.HMENU, wt.UINT, ctypes.c_size_t, wt.LPCWSTR]
user32.TrackPopupMenu.argtypes = [wt.HMENU, wt.UINT, ctypes.c_int, ctypes.c_int, ctypes.c_int, wt.HWND, ctypes.c_void_p]
user32.TrackPopupMenu.restype = wt.BOOL
user32.DestroyMenu.argtypes = [wt.HMENU]
user32.SetForegroundWindow.argtypes = [wt.HWND]
user32.GetForegroundWindow.restype = wt.HWND
user32.GetWindowLongPtrW.argtypes = [wt.HWND, ctypes.c_int]
user32.GetWindowLongPtrW.restype = ctypes.c_ssize_t
user32.SetWindowLongPtrW.argtypes = [wt.HWND, ctypes.c_int, ctypes.c_ssize_t]
user32.SetWindowLongPtrW.restype = ctypes.c_ssize_t

gdi32.CreateCompatibleDC.argtypes = [wt.HDC]
gdi32.CreateCompatibleDC.restype = wt.HDC
gdi32.DeleteDC.argtypes = [wt.HDC]
gdi32.SelectObject.argtypes = [wt.HDC, wt.HGDIOBJ]
gdi32.SelectObject.restype = wt.HGDIOBJ
gdi32.DeleteObject.argtypes = [wt.HGDIOBJ]
gdi32.CreateDIBSection.argtypes = [
    wt.HDC, ctypes.POINTER(BITMAPINFO), wt.UINT,
    ctypes.POINTER(ctypes.c_void_p), wt.HANDLE, wt.DWORD,
]
gdi32.CreateDIBSection.restype = wt.HBITMAP


# ---------------------------------------------------------------------------
# Zero-Copy Layered Surface (PyCairo ARGB32 <-> Win32 CreateDIBSection)
# ---------------------------------------------------------------------------
class LayeredSurface:
    def __init__(self, hwnd: int, width: int, height: int) -> None:
        self.hwnd = hwnd
        self.width = max(1, int(width))
        self.height = max(1, int(height))
        self._screen_dc = user32.GetDC(None)
        self._mem_dc = gdi32.CreateCompatibleDC(self._screen_dc)
        self._bmi = BITMAPINFO()
        self._bmi.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
        self._bmi.bmiHeader.biWidth = self.width
        self._bmi.bmiHeader.biHeight = -self.height  # top-down DIB
        self._bmi.bmiHeader.biPlanes = 1
        self._bmi.bmiHeader.biBitCount = 32
        self._bmi.bmiHeader.biCompression = BI_RGB
        self._bits = ctypes.c_void_p()
        self._hbmp = gdi32.CreateDIBSection(
            self._mem_dc, ctypes.byref(self._bmi), DIB_RGB_COLORS, ctypes.byref(self._bits), None, 0
        )
        self._old_bmp = gdi32.SelectObject(self._mem_dc, self._hbmp)
        self._stride = self.width * 4
        # Keep buffer alive while cairo surface references it
        self._buf = (ctypes.c_ubyte * (self._stride * self.height)).from_address(self._bits.value)
        self.surface = cairo.ImageSurface.create_for_data(
            self._buf, cairo.FORMAT_ARGB32, self.width, self.height, self._stride
        )
        self.ctx = cairo.Context(self.surface)
        self._blend = BLENDFUNCTION(AC_SRC_OVER, 0, 255, AC_SRC_ALPHA)
        self._src_pt = POINT(0, 0)

    def present(self, x: int, y: int) -> None:
        self.surface.flush()
        dst_pt = POINT(int(x), int(y))
        sz = SIZE(self.width, self.height)
        user32.UpdateLayeredWindow(
            self.hwnd,
            self._screen_dc,
            ctypes.byref(dst_pt),
            ctypes.byref(sz),
            self._mem_dc,
            ctypes.byref(self._src_pt),
            0,
            ctypes.byref(self._blend),
            ULW_ALPHA,
        )

    def close(self) -> None:
        try:
            self.surface.finish()
        except Exception:
            pass
        if self._old_bmp:
            gdi32.SelectObject(self._mem_dc, self._old_bmp)
            self._old_bmp = None
        if self._hbmp:
            gdi32.DeleteObject(self._hbmp)
            self._hbmp = None
        if self._mem_dc:
            gdi32.DeleteDC(self._mem_dc)
            self._mem_dc = None
        if self._screen_dc:
            user32.ReleaseDC(None, self._screen_dc)
            self._screen_dc = None


# ---------------------------------------------------------------------------
# Main Antigravity Skydive Overlay Controller
# ---------------------------------------------------------------------------
def _unpack_xy(lparam: int) -> tuple[int, int]:
    x = lparam & 0xFFFF
    y = (lparam >> 16) & 0xFFFF
    if x >= 0x8000:
        x -= 0x10000
    if y >= 0x8000:
        y -= 0x10000
    return x, y


class AntigravitySkydiveHUD:
    def __init__(self) -> None:
        mark_hud_process()
        self.monitors: list[MonitorSpec] = enumerate_monitors()
        primary = self.monitors[0]
        self.sw = int(primary.width)
        self.sh = int(primary.height)
        self.scale = max(1.0, min(2.0, primary.scale))

        self.state: dict[str, Any] = {**default_state(), **read_state(prefer_cache=False)}
        # Ensure clean startup state without stale transient flags
        self.state["batch_progress"] = None
        self.state["acting"] = False
        self.state["action_label"] = ""
        write_state(self.state, persist=True)

        self.annotations: list[dict[str, Any]] = [
            i for i in read_overlay().get("items", []) if i.get("expires_at", 0) > time.time()
        ]
        self.ripples: list[Ripple] = []
        self.cursor = CursorState(x=self.sw * 0.5, y=self.sh * 0.5)
        self.thumb_pos = 1.0 if self.state.get("mode") == "do" else 0.0
        self.confirm: dict[str, Any] | None = None
        self.hover_id: str | None = None
        self.pill_metrics = PillMetrics(scale=self.scale, win_w=1, win_h=1)
        self._running = True
        self._dirty_canvas = True
        self._dirty_pill = True
        self._cmd_q: queue.Queue[dict[str, Any]] = queue.Queue()

        # Phase 2: Quick-Command, Drag-Region Snip, and Hover X-Ray state
        self._command_open = False
        self._command_text = ""
        self._prev_fg_hwnd = 0
        self._snip: dict[str, Any] | None = None
        self._xray_data: dict[str, Any] | None = None
        self._xray = XRayInspector(on_update=self._on_xray_update, poll_hz=6.0)

        # Hotkey edge-detection state
        self._esc_was_down = False
        self._enter_was_down = False
        self._toggle_was_down = False
        self._cmd_hk_was_down = False
        self._xray_hk_was_down = False
        self._last_esc_time = 0.0

        # "Your Mouse Wins" physical mouse-takeover tracking
        pt = POINT()
        user32.GetCursorPos(ctypes.byref(pt))
        self._last_mouse = (pt.x, pt.y)
        self._last_mouse_ts = time.monotonic()
        self._mouse_travel = 0.0
        self._last_action_wall = 0.0

        # Legacy file-fallback mtimes (checked rarely at 2 Hz)
        self._last_file_check = 0.0
        self._state_mtime = self._mtime(STATE_FILE)
        self._overlay_mtime = self._mtime(OVERLAY_FILE)

        # Pill dragging state
        self._dragging = False
        self._drag_origin_cursor = (0, 0)
        self._drag_origin_win = (0, 0)
        self._drag_moved = False
        self._tracking_leave = False
        self._cur_arrow = user32.LoadCursorW(None, ctypes.cast(IDC_ARROW, wt.LPCWSTR))
        self._cur_cross = user32.LoadCursorW(None, ctypes.cast(IDC_CROSS, wt.LPCWSTR))
        self._cur_hand = user32.LoadCursorW(None, ctypes.cast(IDC_HAND, wt.LPCWSTR))
        self._cur_move = user32.LoadCursorW(None, ctypes.cast(IDC_SIZEALL, wt.LPCWSTR))

        # Keep wndproc callbacks pinned against GC
        self._canvas_proc = WNDPROC(self._on_canvas_msg)
        self._pill_proc = WNDPROC(self._on_pill_msg)
        self._hinst = kernel32.GetModuleHandleW(None)
        self._register_classes()

        # Create click-through full-screen canvas window on primary monitor
        self.canvas_hwnd = user32.CreateWindowExW(
            WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_TOPMOST | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE,
            "AntigravitySkydiveCanvas",
            "Antigravity Skydive Overlay",
            WS_POPUP | WS_VISIBLE,
            primary.left, primary.top, self.sw, self.sh,
            None, None, self._hinst, None,
        )
        self.canvas_surf = LayeredSurface(self.canvas_hwnd, self.sw, self.sh)

        # Phase 5: spawn lightweight extra layered edge/annotation canvases for secondary displays
        self._extra_canvases: list[tuple[MonitorSpec, int, LayeredSurface]] = []
        for mon in self.monitors[1:]:
            ehwnd = user32.CreateWindowExW(
                WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_TOPMOST | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE,
                "AntigravitySkydiveCanvas",
                f"Antigravity Skydive Monitor {mon.index}",
                WS_POPUP | WS_VISIBLE,
                mon.left, mon.top, mon.width, mon.height,
                None, None, self._hinst, None,
            )
            esurf = LayeredSurface(ehwnd, mon.width, mon.height)
            user32.ShowWindow(ehwnd, SW_SHOWNOACTIVATE)
            self._extra_canvases.append((mon, ehwnd, esurf))

        # Create interactive focus-free floating control pill window
        pw, ph = compute_pill_window_size(self.scale, self.state, None)
        self.pill_x = (self.sw - pw) // 2
        self.pill_y = int(round(8 * self.scale))
        self.pill_w, self.pill_h = pw, ph
        self.pill_hwnd = user32.CreateWindowExW(
            WS_EX_LAYERED | WS_EX_TOPMOST | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE,
            "AntigravitySkydivePill",
            "Antigravity Skydive HUD",
            WS_POPUP | WS_VISIBLE,
            self.pill_x, self.pill_y, pw, ph,
            None, None, self._hinst, None,
        )
        self.pill_surf = LayeredSurface(self.pill_hwnd, pw, ph)
        user32.ShowWindow(self.canvas_hwnd, SW_SHOWNOACTIVATE)
        user32.ShowWindow(self.pill_hwnd, SW_SHOWNOACTIVATE)

        # Start ultra-fast loopback IPC server
        self.ipc = HudIpcServer(on_message=self._on_ipc_msg, get_hello=self._make_hello)
        self.ipc.start(os.getpid())

    @staticmethod
    def _mtime(p: Path) -> float:
        try:
            return p.stat().st_mtime
        except OSError:
            return 0.0

    def _register_classes(self) -> None:
        for cls_name, proc in (
            ("AntigravitySkydiveCanvas", self._canvas_proc),
            ("AntigravitySkydivePill", self._pill_proc),
        ):
            wc = WNDCLASSEXW()
            wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
            wc.lpfnWndProc = proc
            wc.hInstance = self._hinst
            wc.hCursor = self._cur_arrow
            wc.lpszClassName = cls_name
            user32.RegisterClassExW(ctypes.byref(wc))

    # ---------------- IPC Handlers (worker thread -> queue) ----------------
    def _make_hello(self) -> dict[str, Any]:
        return {
            "type": "hello",
            "state": dict(self.state),
            "screen": {"width": self.sw, "height": self.sh, "scale": self.scale},
            "monitors": [m.to_dict() for m in self.monitors],
            "overlay_count": len(self.annotations),
        }

    def _on_xray_update(self, data: dict[str, Any] | None) -> None:
        self._xray_data = data
        self._dirty_canvas = True

    def _append_inbox(self, item: dict[str, Any]) -> None:
        try:
            with INBOX_FILE.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"ts": time.time(), **item}, ensure_ascii=False) + "\n")
        except OSError:
            pass

    def _set_pill_focusable(self, focusable: bool) -> None:
        style = user32.GetWindowLongPtrW(self.pill_hwnd, GWL_EXSTYLE)
        if focusable:
            style &= ~WS_EX_NOACTIVATE
        else:
            style |= WS_EX_NOACTIVATE
        user32.SetWindowLongPtrW(self.pill_hwnd, GWL_EXSTYLE, style)

    def _set_canvas_interactive(self, interactive: bool) -> None:
        style = user32.GetWindowLongPtrW(self.canvas_hwnd, GWL_EXSTYLE)
        if interactive:
            style &= ~WS_EX_TRANSPARENT
            style &= ~WS_EX_NOACTIVATE
        else:
            style |= WS_EX_TRANSPARENT | WS_EX_NOACTIVATE
        user32.SetWindowLongPtrW(self.canvas_hwnd, GWL_EXSTYLE, style)

    def _open_command(self) -> None:
        if self.state.get("collapsed"):
            self._apply_state_update({"collapsed": False}, persist=False)
        self._prev_fg_hwnd = int(user32.GetForegroundWindow() or 0)
        if self._prev_fg_hwnd == int(self.pill_hwnd):
            self._prev_fg_hwnd = 0
        self._command_open = True
        self._command_text = ""
        self._set_pill_focusable(True)
        self._ensure_pill_size()
        user32.SetForegroundWindow(self.pill_hwnd)
        self._dirty_pill = True

    def _close_command(self, restore_focus: bool = True) -> None:
        if not self._command_open:
            return
        self._command_open = False
        self._command_text = ""
        self._set_pill_focusable(False)
        self._ensure_pill_size()
        if restore_focus and self._prev_fg_hwnd:
            restore_foreground_hwnd(self._prev_fg_hwnd)
            self._prev_fg_hwnd = 0
        self._dirty_pill = True

    def _submit_command(self) -> None:
        txt = self._command_text.strip()
        self._close_command(restore_focus=True)
        if not txt:
            return
        self._append_inbox({"event": "quick_command", "text": txt})
        self._apply_state_update({"status_text": f"Queued: {txt[:24]}"}, persist=False)
        self.ipc.broadcast({"type": "user_event", "event": "quick_command", "text": txt, "state": dict(self.state)})

    def _start_snip(self) -> None:
        if self._command_open:
            self._close_command(restore_focus=False)
        self._prev_fg_hwnd = int(user32.GetForegroundWindow() or 0)
        self._snip = {"dragging": False, "x0": 0, "y0": 0, "x1": 0, "y1": 0}
        self._set_canvas_interactive(True)
        user32.SetForegroundWindow(self.canvas_hwnd)
        self._dirty_canvas = True

    def _cancel_snip(self) -> None:
        self._snip = None
        self._set_canvas_interactive(False)
        if self._prev_fg_hwnd:
            restore_foreground_hwnd(self._prev_fg_hwnd)
            self._prev_fg_hwnd = 0
        self._dirty_canvas = True

    def _finish_snip(self, x0: int, y0: int, x1: int, y1: int) -> None:
        rx, ry = min(x0, x1), min(y0, y1)
        rw, rh = abs(x1 - x0), abs(y1 - y0)
        self._snip = None
        self._set_canvas_interactive(False)
        # Render clean canvas immediately so scrim is gone before capture
        render_fullscreen(
            self.canvas_surf.ctx, self.sw, self.sh, self.state,
            self.annotations, self.ripples, self.cursor, time.time(),
            xray=self._xray_data, snip=None,
        )
        self.canvas_surf.present(0, 0)
        self._dirty_canvas = False
        if self._prev_fg_hwnd:
            restore_foreground_hwnd(self._prev_fg_hwnd)
            self._prev_fg_hwnd = 0
        if rw < 12 or rh < 12:
            return
        time.sleep(0.05)
        try:
            with mss.mss() as sct:
                raw = sct.grab({"left": int(rx), "top": int(ry), "width": int(rw), "height": int(rh)})
                arr = np.frombuffer(raw.bgra, dtype=np.uint8).reshape((raw.height, raw.width, 4))[:, :, :3]
                # Apply Phase 1 Privacy Shield redaction inside snipped region!
                arr, redacted = redact_bgr_frame(arr, monitor_left=int(rx), monitor_top=int(ry))
                ok, enc = cv2.imencode(".jpg", arr, [int(cv2.IMWRITE_JPEG_QUALITY), 86])
                if ok:
                    out = LOGS_DIR / "snip.jpg"
                    out.write_bytes(enc.tobytes())
                    payload = {
                        "event": "snip_ready",
                        "path": str(out),
                        "bounds": {"x": int(rx), "y": int(ry), "w": int(rw), "h": int(rh)},
                        "redacted_regions": redacted,
                    }
                    self._append_inbox(payload)
                    self.ipc.broadcast({"type": "user_event", **payload, "state": dict(self.state)})
                    self._apply_state_update({"status_text": f"Snip saved ({rw}×{rh})"}, persist=False)
        except Exception as exc:
            self._apply_state_update({"status_text": f"Snip failed: {str(exc)[:20]}"}, persist=False)

    def _on_ipc_msg(self, msg: dict[str, Any], _conn: Any) -> dict[str, Any] | None:
        mtype = msg.get("type")
        if mtype == "ping":
            return {"type": "pong", "ts": time.time()}
        self._cmd_q.put(msg)
        return None

    def _apply_state_update(
        self,
        updates: dict[str, Any],
        event_name: str | None = None,
        persist: bool = True,
        bump_epoch: bool = False,
    ) -> None:
        if bump_epoch:
            updates = {**updates, "run_epoch": int(self.state.get("run_epoch", 0)) + 1}
        self.state = write_state(updates, persist=persist)
        self._state_mtime = self._mtime(STATE_FILE)
        if updates.get("acting") or updates.get("last_agent_input_at"):
            self._last_action_wall = time.time()
        self._dirty_pill = True
        self._dirty_canvas = True
        if event_name:
            self.ipc.broadcast({"type": "user_event", "event": event_name, "state": dict(self.state)})
        else:
            self.ipc.broadcast({"type": "state", "state": dict(self.state)})

    def _resolve_confirm(self, approved: bool, reason: str) -> None:
        if not self.confirm:
            return
        cid = str(self.confirm.get("id", ""))
        self.confirm = None
        self._dirty_pill = True
        self._ensure_pill_size()
        self.ipc.broadcast(
            {"type": "confirm_result", "id": cid, "approved": approved, "reason": reason}
        )

    def _process_ipc_queue(self, now_wall: float) -> None:
        while True:
            try:
                msg = self._cmd_q.get_nowait()
            except queue.Empty:
                break
            mtype = msg.get("type")
            if mtype == "set_state":
                updates = msg.get("updates")
                if isinstance(updates, dict):
                    persist = any(k in updates for k in ("mode", "stopped", "edge_glow", "auto_pause_on_mouse", "cursor_visible"))
                    self._apply_state_update(updates, persist=persist)
            elif mtype == "cursor":
                tx = float(msg.get("x", self.cursor.x))
                ty = float(msg.get("y", self.cursor.y))
                dur = max(0.0, min(1.5, float(msg.get("duration_ms", 160)) / 1000.0))
                self.cursor.start_x = self.cursor.x
                self.cursor.start_y = self.cursor.y
                self.cursor.target_x = max(0.0, min(self.sw - 1.0, tx))
                self.cursor.target_y = max(0.0, min(self.sh - 1.0, ty))
                self.cursor.move_started_at = now_wall
                self.cursor.move_duration = dur
                self.cursor.last_active_at = now_wall
                self.cursor.visible = bool(msg.get("visible", True))
                if "label" in msg and msg["label"] is not None:
                    self.cursor.label = str(msg["label"])
                if dur <= 0.01:
                    self.cursor.x, self.cursor.y = self.cursor.target_x, self.cursor.target_y
                self._last_action_wall = now_wall
                self._dirty_canvas = True
            elif mtype == "ripple":
                kind = str(msg.get("kind", "click")).lower()
                color_s = str(msg.get("color", "")).strip()
                if color_s:
                    rgb = hex_to_rgb(color_s, EMERALD_BRIGHT)
                elif kind == "right":
                    rgb = VIOLET
                elif kind == "scroll":
                    rgb = SKY
                elif kind == "drag":
                    rgb = G_BLUE
                else:
                    rgb = EMERALD_BRIGHT if self.state.get("mode") == "do" else G_BLUE
                rx, ry = float(msg.get("x", self.cursor.x)), float(msg.get("y", self.cursor.y))
                self.ripples.append(
                    Ripple(
                        x=rx,
                        y=ry,
                        kind=kind,
                        rgb=rgb,
                        created_at=now_wall,
                        duration=0.72 if kind in ("double", "drag") else 0.56,
                        to_x=float(msg.get("to_x", rx)),
                        to_y=float(msg.get("to_y", ry)),
                        direction=str(msg.get("direction", "down")),
                    )
                )
                self._last_action_wall = now_wall
                self._dirty_canvas = True
            elif mtype == "annotate":
                new_items = msg.get("items") or []
                replace = bool(msg.get("replace", False))
                base = [] if replace else [i for i in self.annotations if float(i.get("expires_at", 0)) > now_wall]
                for it in new_items:
                    if isinstance(it, dict):
                        it = dict(it)
                        it.setdefault("created_at", now_wall)
                        base.append(it)
                self.annotations = base
                self._dirty_canvas = True
            elif mtype == "clear_annotations":
                self.annotations = []
                self._dirty_canvas = True
            elif mtype == "confirm_request":
                timeout_s = max(2.0, min(120.0, float(msg.get("timeout_sec", 30.0))))
                self.confirm = {
                    "id": str(msg.get("id", "")),
                    "title": str(msg.get("title", "Confirm action")),
                    "detail": str(msg.get("detail", "")),
                    "timeout_sec": timeout_s,
                    "deadline": now_wall + timeout_s,
                }
                if self.state.get("collapsed"):
                    self._apply_state_update({"collapsed": False}, persist=False)
                self._ensure_pill_size()
                self._dirty_pill = True
            elif mtype == "confirm_cancel":
                if self.confirm and self.confirm.get("id") == msg.get("id"):
                    self.confirm = None
                    self._ensure_pill_size()
                    self._dirty_pill = True
            elif mtype == "open_command":
                self._open_command()
            elif mtype == "close_command":
                self._close_command(restore_focus=True)
            elif mtype == "start_snip":
                self._start_snip()
            elif mtype == "set_xray":
                self._xray.set_enabled(bool(msg.get("enabled", False)))
                self._dirty_pill = True
                self._dirty_canvas = True
            elif mtype == "set_snip_preview":
                pv = msg.get("snip")
                self._snip = pv if isinstance(pv, dict) else None
                self._dirty_canvas = True
            elif mtype == "shutdown":
                self._running = False

    # ---------------- Pill Size & Magnetic Edge Snapping ----------------
    def _ensure_pill_size(self) -> None:
        pw, ph = compute_pill_window_size(self.scale, self.state, self.confirm, command_open=self._command_open)
        if pw != self.pill_w or ph != self.pill_h:
            cx = self.pill_x + self.pill_w * 0.5
            self.pill_w, self.pill_h = pw, ph
            self.pill_x = int(max(4, min(self.sw - pw - 4, round(cx - pw * 0.5))))
            self.pill_y = int(max(2, min(self.sh - ph - 4, self.pill_y)))
            self.pill_surf.close()
            self.pill_surf = LayeredSurface(self.pill_hwnd, pw, ph)
            user32.SetWindowPos(
                self.pill_hwnd, HWND_TOPMOST, self.pill_x, self.pill_y, pw, ph, SWP_NOACTIVATE | SWP_SHOWWINDOW
            )
            self._dirty_pill = True

    def _snap_pill_if_near_edge(self) -> None:
        margin = int(round(12 * self.scale))
        if self.pill_y < int(round(78 * self.scale)):
            self.pill_y = int(round(8 * self.scale))
            cx = self.pill_x + self.pill_w * 0.5
            if cx < self.sw * 0.30:
                self.pill_x = margin
            elif cx > self.sw * 0.70:
                self.pill_x = self.sw - self.pill_w - margin
            else:
                self.pill_x = (self.sw - self.pill_w) // 2
            self._dirty_pill = True

    # ---------------- Win32 Window Procedures ----------------
    def _on_canvas_msg(self, hwnd: int, msg: int, wparam: int, lparam: int) -> int:
        if self._snip is not None:
            if msg == WM_MOUSEACTIVATE:
                return MA_ACTIVATE
            if msg == WM_SETCURSOR:
                user32.SetCursor(self._cur_cross)
                return 1
            if msg == WM_LBUTTONDOWN:
                lx, ly = _unpack_xy(lparam)
                self._snip = {"dragging": True, "x0": lx, "y0": ly, "x1": lx, "y1": ly}
                user32.SetCapture(hwnd)
                self._dirty_canvas = True
                return 0
            if msg == WM_MOUSEMOVE and self._snip.get("dragging"):
                lx, ly = _unpack_xy(lparam)
                self._snip["x1"] = lx
                self._snip["y1"] = ly
                self._dirty_canvas = True
                return 0
            if msg == WM_LBUTTONUP and self._snip.get("dragging"):
                lx, ly = _unpack_xy(lparam)
                x0, y0 = int(self._snip["x0"]), int(self._snip["y0"])
                user32.ReleaseCapture()
                self._finish_snip(x0, y0, lx, ly)
                return 0
            if msg == WM_KEYDOWN and wparam == VK_ESCAPE:
                self._cancel_snip()
                return 0
        if msg == WM_MOUSEACTIVATE:
            return MA_NOACTIVATE
        if msg in (WM_CLOSE, WM_DESTROY):
            self._running = False
            return 0
        return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    def _hit_test(self, x: int, y: int) -> str | None:
        for hid, (x0, y0, x1, y1) in self.pill_metrics.hit_rects.items():
            if x0 <= x <= x1 and y0 <= y <= y1:
                return hid
        return None

    def _paste_clipboard_into_command(self) -> None:
        try:
            import win32clipboard

            win32clipboard.OpenClipboard()
            try:
                if win32clipboard.IsClipboardFormatAvailable(13):  # CF_UNICODETEXT
                    data = str(win32clipboard.GetClipboardData(13) or "")
                    self._command_text = (self._command_text + data.replace("\r", " ").replace("\n", " "))[:240]
                    self._dirty_pill = True
            finally:
                win32clipboard.CloseClipboard()
        except Exception:
            pass

    def _on_pill_msg(self, hwnd: int, msg: int, wparam: int, lparam: int) -> int:
        if msg == WM_MOUSEACTIVATE:
            return MA_ACTIVATE if self._command_open else MA_NOACTIVATE
        if msg == WM_CHAR and self._command_open:
            ch = wparam
            if ch == 13:  # Enter
                self._submit_command()
            elif ch == 27:  # Escape
                self._close_command(restore_focus=True)
            elif ch == 8:  # Backspace
                self._command_text = self._command_text[:-1]
                self._dirty_pill = True
            elif ch == 22:  # Ctrl+V
                self._paste_clipboard_into_command()
            elif ch >= 32 and len(self._command_text) < 240:
                self._command_text += chr(ch)
                self._dirty_pill = True
            return 0
        if msg == WM_SETCURSOR:
            if self._dragging:
                user32.SetCursor(self._cur_move)
            elif self.hover_id is not None:
                user32.SetCursor(self._cur_hand)
            else:
                user32.SetCursor(self._cur_arrow)
            return 1
        if msg == WM_MOUSEMOVE:
            if not self._tracking_leave:
                tme = TRACKMOUSEEVENT(ctypes.sizeof(TRACKMOUSEEVENT), TME_LEAVE, hwnd, 0)
                user32.TrackMouseEvent(ctypes.byref(tme))
                self._tracking_leave = True
            if self._dragging:
                pt = POINT()
                user32.GetCursorPos(ctypes.byref(pt))
                dx = pt.x - self._drag_origin_cursor[0]
                dy = pt.y - self._drag_origin_cursor[1]
                if abs(dx) + abs(dy) > 4:
                    self._drag_moved = True
                self.pill_x = max(0, min(self.sw - self.pill_w, self._drag_origin_win[0] + dx))
                self.pill_y = max(0, min(self.sh - self.pill_h, self._drag_origin_win[1] + dy))
                self._dirty_pill = True
                return 0
            lx, ly = _unpack_xy(lparam)
            hid = self._hit_test(lx, ly)
            if hid != self.hover_id:
                self.hover_id = hid
                self._dirty_pill = True
            return 0
        if msg == WM_MOUSELEAVE:
            self._tracking_leave = False
            if self.hover_id is not None:
                self.hover_id = None
                self._dirty_pill = True
            return 0
        if msg == WM_LBUTTONDOWN:
            lx, ly = _unpack_xy(lparam)
            hid = self._hit_test(lx, ly)
            if hid is None or hid == "expand":
                pt = POINT()
                user32.GetCursorPos(ctypes.byref(pt))
                self._dragging = True
                self._drag_moved = False
                self._drag_origin_cursor = (pt.x, pt.y)
                self._drag_origin_win = (self.pill_x, self.pill_y)
                user32.SetCapture(hwnd)
                return 0
            self._handle_pill_click(hid)
            return 0
        if msg == WM_LBUTTONUP:
            if self._dragging:
                user32.ReleaseCapture()
                was_moved = self._drag_moved
                self._dragging = False
                if was_moved:
                    self._snap_pill_if_near_edge()
                else:
                    lx, ly = _unpack_xy(lparam)
                    if self._hit_test(lx, ly) == "expand":
                        self._handle_pill_click("expand")
                return 0
            return 0
        if msg == WM_RBUTTONUP:
            self._show_context_menu()
            return 0
        if msg in (WM_CLOSE, WM_DESTROY):
            self._running = False
            return 0
        return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    def _handle_pill_click(self, hid: str) -> None:
        if hid == "mode_show":
            self._apply_state_update(
                {"mode": "show", "stopped": False, "acting": False, "batch_progress": None, "reason": "Switched to SHOW", "status_text": "SHOW · guidance", "action_label": ""},
                event_name="mode_toggle",
                bump_epoch=(self.state.get("mode") == "do"),
            )
        elif hid == "mode_do":
            self._apply_state_update(
                {"mode": "do", "stopped": False, "reason": "", "status_text": "DO · active", "action_label": ""},
                event_name="mode_toggle",
            )
        elif hid == "waveform":
            cur = bool(self.state.get("listening", False))
            self._apply_state_update(
                {"listening": not cur, "status_text": "Listening…" if not cur else "Ready"},
                event_name="waveform_toggle",
                persist=False,
            )
        elif hid == "pause":
            if self.state.get("stopped") or self.state.get("mode") == "paused":
                self._apply_state_update(
                    {"mode": "do", "stopped": False, "reason": "", "status_text": "DO · resumed", "action_label": ""},
                    event_name="mode_toggle",
                )
            else:
                self._apply_state_update(
                    {"mode": "paused", "stopped": False, "reason": "Manual pause", "status_text": "Paused", "acting": False, "batch_progress": None, "action_label": ""},
                    event_name="takeover",
                    bump_epoch=True,
                )
        elif hid == "stop":
            if self.state.get("stopped"):
                self._apply_state_update(
                    {"mode": "show", "stopped": False, "reason": "", "status_text": "Ready", "action_label": ""},
                    event_name="mode_toggle",
                )
            else:
                self._emergency_stop("STOP button")
        elif hid == "collapse":
            self._apply_state_update({"collapsed": True}, event_name="collapsed", persist=False)
            self._ensure_pill_size()
            self.pill_x = self.sw - self.pill_w - int(round(16 * self.scale))
            self.pill_y = int(round(16 * self.scale))
        elif hid == "expand":
            self._apply_state_update({"collapsed": False}, event_name="expand", persist=False)
            self._ensure_pill_size()
            self.pill_x = (self.sw - self.pill_w) // 2
            self.pill_y = int(round(8 * self.scale))
        elif hid == "confirm_allow":
            self._resolve_confirm(True, "approved via HUD")
        elif hid == "confirm_deny":
            self._resolve_confirm(False, "denied via HUD")
        elif hid == "command":
            if self._command_open:
                self._close_command(restore_focus=True)
            else:
                self._open_command()
        elif hid == "command_send":
            self._submit_command()
        elif hid == "snip":
            self._start_snip()

    def _show_context_menu(self) -> None:
        menu = user32.CreatePopupMenu()
        eg = MF_CHECKED if self.state.get("edge_glow", True) else 0
        ap = MF_CHECKED if self.state.get("auto_pause_on_mouse", True) else 0
        cv = MF_CHECKED if self.state.get("cursor_visible", True) else 0
        xr = MF_CHECKED if self._xray.enabled else 0
        user32.AppendMenuW(menu, MF_STRING | eg, 1, "Screen-edge glow aura")
        user32.AppendMenuW(menu, MF_STRING | ap, 2, "Auto-pause when I move mouse")
        user32.AppendMenuW(menu, MF_STRING | cv, 3, "Show Antigravity agent cursor")
        user32.AppendMenuW(menu, MF_STRING | xr, 7, "Hover X-Ray UI Inspector (Ctrl+Shift+X)")
        user32.AppendMenuW(menu, MF_SEPARATOR, 0, None)
        user32.AppendMenuW(menu, MF_STRING, 8, "Quick command (Ctrl+Alt+Space)")
        user32.AppendMenuW(menu, MF_STRING, 9, "Snip screen region")
        user32.AppendMenuW(menu, MF_STRING, 4, "Clear screen annotations")
        user32.AppendMenuW(menu, MF_STRING, 5, "Center pill at top")
        user32.AppendMenuW(menu, MF_SEPARATOR, 0, None)
        user32.AppendMenuW(menu, MF_STRING, 10, "Connect coding agents...")
        user32.AppendMenuW(menu, MF_STRING, 6, "Quit Antigravity Skydive")

        pt = POINT()
        user32.GetCursorPos(ctypes.byref(pt))
        user32.SetForegroundWindow(self.pill_hwnd)
        cmd = user32.TrackPopupMenu(menu, TPM_RETURNCMD | TPM_RIGHTBUTTON | TPM_NONOTIFY, pt.x, pt.y, 0, self.pill_hwnd, None)
        user32.DestroyMenu(menu)
        if cmd == 1:
            self._apply_state_update({"edge_glow": not self.state.get("edge_glow", True)})
        elif cmd == 2:
            self._apply_state_update({"auto_pause_on_mouse": not self.state.get("auto_pause_on_mouse", True)})
        elif cmd == 3:
            self._apply_state_update({"cursor_visible": not self.state.get("cursor_visible", True)})
        elif cmd == 4:
            self.annotations = []
            self._dirty_canvas = True
        elif cmd == 5:
            self._apply_state_update({"collapsed": False}, persist=False)
            self._ensure_pill_size()
            self.pill_x = (self.sw - self.pill_w) // 2
            self.pill_y = int(round(8 * self.scale))
            self._dirty_pill = True
        elif cmd == 6:
            self._running = False
        elif cmd == 7:
            self._xray.set_enabled(not self._xray.enabled)
            self._dirty_canvas = True
        elif cmd == 8:
            self._open_command()
        elif cmd == 9:
            self._start_snip()
        elif cmd == 10:
            import subprocess
            py = Path(sys.executable)
            pyw = py.with_name("pythonw.exe")
            launcher = str(pyw if pyw.exists() else py)
            subprocess.Popen(
                [launcher, str(ROOT / "src" / "connect_ui.py")],
                cwd=str(ROOT),
                creationflags=getattr(subprocess, "DETACHED_PROCESS", 0)
                | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
                close_fds=True,
            )

    def _emergency_stop(self, reason: str) -> None:
        if self.confirm:
            self._resolve_confirm(False, "emergency stop")
        self._apply_state_update(
            {
                "mode": "paused",
                "stopped": True,
                "acting": False,
                "listening": False,
                "batch_progress": None,
                "action_label": "",
                "reason": reason,
                "status_text": "Stopped",
            },
            event_name="stop",
            bump_epoch=True,
        )

    # ---------------- Polling Hotkeys & Mouse Takeover (zero hooks!) ----------------
    def _poll_hotkeys_and_mouse(self, now_wall: float, now_mono: float) -> None:
        # Esc edge detection (reliable across all windows, zero keyboard-hook freeze!)
        esc_down = bool(user32.GetAsyncKeyState(VK_ESCAPE) & 0x8000)
        if esc_down and not self._esc_was_down:
            if self._snip is not None:
                self._cancel_snip()
            elif self._command_open:
                self._close_command(restore_focus=True)
            elif self.confirm:
                self._resolve_confirm(False, "denied via Esc")
            elif now_mono - self._last_esc_time <= 0.65:
                self._emergency_stop("Esc×2")
                self._last_esc_time = 0.0
            else:
                self._last_esc_time = now_mono
        self._esc_was_down = esc_down

        # Enter approves active safety confirmation card (skipped while typing quick-command)
        enter_down = bool(user32.GetAsyncKeyState(VK_RETURN) & 0x8000)
        if enter_down and not self._enter_was_down and self.confirm and not self._command_open:
            self._resolve_confirm(True, "approved via Enter")
        self._enter_was_down = enter_down

        # Ctrl+Shift+Space toggles expanded / Show <-> Do
        ctrl = bool(user32.GetAsyncKeyState(VK_CONTROL) & 0x8000)
        shift = bool(user32.GetAsyncKeyState(VK_SHIFT) & 0x8000)
        alt = bool(user32.GetAsyncKeyState(VK_ALT) & 0x8000)
        space = bool(user32.GetAsyncKeyState(VK_SPACE) & 0x8000)
        combo = ctrl and shift and space
        if combo and not self._toggle_was_down:
            if self.state.get("collapsed"):
                self._handle_pill_click("expand")
            elif self.state.get("stopped") or self.state.get("mode") == "paused":
                self._handle_pill_click("mode_show")
            elif self.state.get("mode") == "do":
                self._handle_pill_click("mode_show")
            else:
                self._handle_pill_click("mode_do")
        self._toggle_was_down = combo

        # Ctrl+Alt+Space opens/closes inline quick-command prompt bar
        cmd_combo = ctrl and alt and space
        if cmd_combo and not self._cmd_hk_was_down:
            if self._command_open:
                self._close_command(restore_focus=True)
            else:
                self._open_command()
        self._cmd_hk_was_down = cmd_combo

        # Ctrl+Shift+X toggles lightweight Hover X-Ray UIA inspector
        x_down = bool(user32.GetAsyncKeyState(VK_X) & 0x8000)
        xray_combo = ctrl and shift and x_down
        if xray_combo and not self._xray_hk_was_down:
            self._xray.set_enabled(not self._xray.enabled)
            self._dirty_canvas = True
        self._xray_hk_was_down = xray_combo

        # "Your Mouse Wins" takeover detector (active only when DO mode is acting or just acted)
        pt = POINT()
        user32.GetCursorPos(ctypes.byref(pt))
        dx = pt.x - self._last_mouse[0]
        dy = pt.y - self._last_mouse[1]
        dt = now_mono - self._last_mouse_ts
        self._last_mouse = (pt.x, pt.y)
        self._last_mouse_ts = now_mono
        if dt < 0.35:
            dist = math.hypot(dx, dy)
            self._mouse_travel = self._mouse_travel * 0.6 + dist
        else:
            self._mouse_travel = 0.0

        active_window = bool(self.state.get("acting")) or (now_wall - self._last_action_wall) < 3.5
        just_agent_input = (now_wall - float(self.state.get("last_agent_input_at", 0.0))) < 0.65
        if (
            self.state.get("auto_pause_on_mouse", True)
            and self.state.get("mode") == "do"
            and not self.state.get("stopped")
            and active_window
            and not just_agent_input
            and not self._dragging
            and self._mouse_travel >= 34.0 * self.scale
        ):
            self._mouse_travel = 0.0
            self._apply_state_update(
                {
                    "mode": "paused",
                    "stopped": False,
                    "acting": False,
                    "batch_progress": None,
                    "reason": "You moved the mouse",
                    "status_text": "Paused · your mouse",
                    "action_label": "",
                },
                event_name="takeover",
                bump_epoch=True,
            )

    def _check_legacy_files(self, now_mono: float, now_wall: float) -> None:
        if now_mono - self._last_file_check < 0.5:
            return
        self._last_file_check = now_mono
        sm = self._mtime(STATE_FILE)
        if sm > self._state_mtime:
            self._state_mtime = sm
            st = read_state(prefer_cache=False)
            self.state = {**self.state, **st}
            self._dirty_pill = True
            self._dirty_canvas = True
        om = self._mtime(OVERLAY_FILE)
        if om > self._overlay_mtime:
            self._overlay_mtime = om
            self.annotations = [
                i for i in read_overlay().get("items", []) if float(i.get("expires_at", 0)) > now_wall
            ]
            for it in self.annotations:
                it.setdefault("created_at", now_wall)
            self._dirty_canvas = True

    # ---------------- Main 60 FPS Adaptive Loop ----------------
    def run(self) -> None:
        msg = MSG()
        last_canvas_render = 0.0
        last_pill_render = 0.0
        prev_mono = time.monotonic()

        try:
            while self._running:
                t_start = time.monotonic()
                dt = min(0.08, max(0.001, t_start - prev_mono))
                prev_mono = t_start
                now_wall = time.time()

                # Pump Win32 events immediately
                while user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, PM_REMOVE):
                    user32.TranslateMessage(ctypes.byref(msg))
                    user32.DispatchMessageW(ctypes.byref(msg))

                self._process_ipc_queue(now_wall)
                self._poll_hotkeys_and_mouse(now_wall, t_start)
                self._check_legacy_files(t_start, now_wall)

                # Confirm timeout check
                if self.confirm and now_wall >= float(self.confirm.get("deadline", 0.0)):
                    self._resolve_confirm(False, "timed out")

                # Update sliding Show/Do thumb animation
                target_thumb = 1.0 if self.state.get("mode") == "do" else 0.0
                thumb_anim = abs(self.thumb_pos - target_thumb) > 0.004
                if thumb_anim:
                    self.thumb_pos += (target_thumb - self.thumb_pos) * min(1.0, dt * 16.0)
                    if abs(self.thumb_pos - target_thumb) <= 0.004:
                        self.thumb_pos = target_thumb
                    self._dirty_pill = True

                # Interpolate smooth ghost cursor glide
                cursor_moving = False
                if self.cursor.visible and (abs(self.cursor.x - self.cursor.target_x) > 0.4 or abs(self.cursor.y - self.cursor.target_y) > 0.4):
                    dur = max(0.01, self.cursor.move_duration)
                    p = ease_out_cubic((now_wall - self.cursor.move_started_at) / dur)
                    nx = self.cursor.start_x + (self.cursor.target_x - self.cursor.start_x) * p
                    ny = self.cursor.start_y + (self.cursor.target_y - self.cursor.start_y) * p
                    self.cursor.trail.append((nx, ny, now_wall))
                    self.cursor.x, self.cursor.y = nx, ny
                    cursor_moving = True
                    self._dirty_canvas = True
                elif self.cursor.trail:
                    self._dirty_canvas = True

                # Prune expired annotations
                alive_ann = [a for a in self.annotations if float(a.get("expires_at", 0)) > now_wall]
                if len(alive_ann) != len(self.annotations):
                    self.annotations = alive_ann
                    self._dirty_canvas = True

                # Decide high-frequency vs gentle breathing cadence
                pill_high_fps = bool(
                    thumb_anim
                    or self.confirm
                    or self._command_open
                    or self.state.get("acting")
                    or self.state.get("listening")
                    or self._dragging
                )
                canvas_high_fps = bool(
                    cursor_moving
                    or self.ripples
                    or self.cursor.trail
                    or self.state.get("acting")
                    or (self.cursor.visible and (now_wall - self.cursor.last_active_at) < 6.6)
                    or any(
                        (now_wall - float(a.get("created_at", 0)) < 0.45)
                        or (float(a.get("expires_at", 0)) - now_wall < 0.45)
                        or a.get("kind") == "ring"
                        for a in self.annotations
                    )
                )

                # Ambient edge aura breathes smoothly at ~20 Hz when idle so CPU stays tiny
                if self.state.get("edge_glow", True) and (t_start - last_canvas_render) >= (0.016 if canvas_high_fps else 0.055):
                    self._dirty_canvas = True
                if (t_start - last_pill_render) >= (0.016 if pill_high_fps else 0.14):
                    self._dirty_pill = True

                if self._dirty_canvas:
                    render_fullscreen(
                        self.canvas_surf.ctx,
                        self.sw,
                        self.sh,
                        self.state,
                        self.annotations,
                        self.ripples,
                        self.cursor,
                        now_wall,
                        xray=self._xray_data,
                        snip=self._snip,
                    )
                    self.canvas_surf.present(self.monitors[0].left, self.monitors[0].top)
                    # Render ambient glow + translated annotations on any secondary monitors
                    for mon, _ehwnd, esurf in self._extra_canvases:
                        shifted_ann = []
                        for a in self.annotations:
                            ax = float(a.get("x", 0))
                            if mon.left - 400 <= ax <= mon.left + mon.width + 400:
                                sa = dict(a)
                                sa["x"] = ax - mon.left
                                sa["y"] = float(a.get("y", 0)) - mon.top
                                if "to_x" in sa:
                                    sa["to_x"] = float(sa.get("to_x", 0)) - mon.left
                                if "to_y" in sa:
                                    sa["to_y"] = float(sa.get("to_y", 0)) - mon.top
                                shifted_ann.append(sa)
                        dummy_cursor = CursorState(visible=False)
                        render_fullscreen(
                            esurf.ctx, mon.width, mon.height, self.state,
                            shifted_ann, [], dummy_cursor, now_wall,
                        )
                        esurf.present(mon.left, mon.top)
                    self._dirty_canvas = False
                    last_canvas_render = t_start

                if self._dirty_pill:
                    self._ensure_pill_size()
                    self.pill_metrics = render_pill(
                        self.pill_surf.ctx,
                        self.pill_w,
                        self.pill_h,
                        self.scale,
                        self.state,
                        self.hover_id,
                        self.thumb_pos,
                        self.confirm,
                        now_wall,
                        command_open=self._command_open,
                        command_text=self._command_text,
                        xray_active=self._xray.enabled,
                    )
                    self.pill_surf.present(self.pill_x, self.pill_y)
                    self._dirty_pill = False
                    last_pill_render = t_start

                target_dt = 0.0155 if (pill_high_fps or canvas_high_fps) else 0.032
                spent = time.monotonic() - t_start
                if spent < target_dt:
                    time.sleep(target_dt - spent)
        finally:
            self._xray.stop()
            self.ipc.stop()
            for _mon, ehwnd, esurf in self._extra_canvases:
                esurf.close()
                try:
                    user32.DestroyWindow(ehwnd)
                except Exception:
                    pass
            self.pill_surf.close()
            self.canvas_surf.close()
            try:
                user32.DestroyWindow(self.pill_hwnd)
                user32.DestroyWindow(self.canvas_hwnd)
            except Exception:
                pass


def main() -> None:
    parser = argparse.ArgumentParser(description="Antigravity Skydive HUD Overlay")
    parser.add_argument("--restart", action="store_true", help="Shut down an already-running overlay first")
    args = parser.parse_args()

    probe = HudClient()
    if probe.ensure_connected(force=True):
        if args.restart:
            probe.send({"type": "shutdown"})
            time.sleep(0.35)
        else:
            print("Antigravity Skydive overlay is already running.")
            return

    AntigravitySkydiveHUD().run()


if __name__ == "__main__":
    main()

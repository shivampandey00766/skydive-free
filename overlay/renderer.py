"""PyCairo ARGB32 vector rendering engine for Antigravity Skydive HUD & overlay.

Styled after Google Antigravity's calm obsidian-glass visual language (matte
#121317 pill surfaces, hairline borders, rounded capsules, gravity-well prism
emblem, subtle blue-to-emerald accents, crisp End/Stop red pill) paired with
OpenAI Skydive's real-time desktop-control overlay behaviors (ambient edge glow,
dedicated ghost cursor with motion trail & nameplate, click ripples, smooth
curved arrows, freehand sketches, callouts, animated waveform, inline confirm).
"""

from __future__ import annotations

import math
import time
from dataclasses import dataclass, field
from typing import Any

import cairo

# ---------------------------------------------------------------------------
# Antigravity Design Tokens (RGB floats 0..1)
# ---------------------------------------------------------------------------
INK_BG = (0.071, 0.075, 0.090)          # #121317 — Antigravity obsidian base
GLASS_BG = (0.086, 0.094, 0.118)        # #16181E — elevated frosted capsule
CARD_BG = (0.078, 0.086, 0.110)         # #14161C — annotation/confirm card
WHITE = (0.973, 0.976, 0.980)           # #F8F9FA — crisp high-contrast ink
TEXT_MUTED = (0.639, 0.659, 0.698)      # #A3A8B2 — secondary label
TEXT_DIM = (0.431, 0.455, 0.502)        # #6E7480 — subtle metadata

G_BLUE = (0.259, 0.522, 0.957)          # #4285F4 — Google / Antigravity blue
AG_PERIWINKLE = (0.325, 0.498, 0.769)   # #537FC4 — Antigravity web glow
SKY = (0.220, 0.741, 0.973)             # #38BDF8 — luminous sky accent
VIOLET = (0.545, 0.361, 0.965)          # #8B5CF6 — prism violet
EMERALD = (0.204, 0.659, 0.325)         # #34A853 — active DO emerald
EMERALD_BRIGHT = (0.196, 0.784, 0.459)  # #32C875 — vibrant DO indicator
AMBER = (0.961, 0.620, 0.043)           # #F59E0B — takeover / pause warning
RED = (0.878, 0.282, 0.282)             # #E04848 — matches Antigravity End pill
RED_BRIGHT = (0.937, 0.267, 0.267)      # #EF4444

FONT_UI = "Segoe UI Variable"
FONT_FALLBACK = "Segoe UI"
FONT_MONO = "Cascadia Code"


def hex_to_rgb(value: str, fallback: tuple[float, float, float] = G_BLUE) -> tuple[float, float, float]:
    s = (value or "").strip().lstrip("#")
    if len(s) == 3:
        s = "".join(ch * 2 for ch in s)
    if len(s) != 6:
        return fallback
    try:
        return (int(s[0:2], 16) / 255.0, int(s[2:4], 16) / 255.0, int(s[4:6], 16) / 255.0)
    except ValueError:
        return fallback


def mode_palette(mode: str, stopped: bool = False) -> tuple[tuple[float, float, float], tuple[float, float, float]]:
    """Return (primary_rgb, secondary_rgb) for the current mode."""
    if stopped:
        return RED_BRIGHT, (0.98, 0.45, 0.38)
    m = (mode or "show").lower()
    if m == "do":
        return EMERALD_BRIGHT, G_BLUE
    if m == "paused":
        return AMBER, (0.984, 0.737, 0.020)
    return G_BLUE, SKY


def ease_out_cubic(t: float) -> float:
    t = max(0.0, min(1.0, t))
    inv = 1.0 - t
    return 1.0 - inv * inv * inv


def ease_out_quint(t: float) -> float:
    t = max(0.0, min(1.0, t))
    inv = 1.0 - t
    return 1.0 - inv * inv * inv * inv * inv


def rounded_rect(ctx: cairo.Context, x: float, y: float, w: float, h: float, r: float) -> None:
    r = max(0.0, min(r, w / 2.0, h / 2.0))
    ctx.new_sub_path()
    ctx.arc(x + w - r, y + r, r, -math.pi / 2.0, 0.0)
    ctx.arc(x + w - r, y + h - r, r, 0.0, math.pi / 2.0)
    ctx.arc(x + r, y + h - r, r, math.pi / 2.0, math.pi)
    ctx.arc(x + r, y + r, r, math.pi, 3.0 * math.pi / 2.0)
    ctx.close_path()


def _select_font(ctx: cairo.Context, family: str, bold: bool = False, size: float = 13.0) -> None:
    weight = cairo.FONT_WEIGHT_BOLD if bold else cairo.FONT_WEIGHT_NORMAL
    ctx.select_font_face(family, cairo.FONT_SLANT_NORMAL, weight)
    ctx.set_font_size(size)


def _draw_shadow_rounded(
    ctx: cairo.Context,
    x: float,
    y: float,
    w: float,
    h: float,
    r: float,
    spread: float = 10.0,
    alpha: float = 0.28,
) -> None:
    layers = 4
    for i in range(layers, 0, -1):
        pad = spread * (i / layers)
        a = alpha * (1.0 / layers) * (1.15 - 0.55 * (i / layers))
        rounded_rect(ctx, x - pad * 0.65, y - pad * 0.35 + i * 1.4, w + pad * 1.3, h + pad * 1.15, r + pad * 0.55)
        ctx.set_source_rgba(0.0, 0.0, 0.0, a)
        ctx.fill()


def draw_antigravity_emblem(
    ctx: cairo.Context,
    cx: float,
    cy: float,
    size: float,
    primary: tuple[float, float, float],
    secondary: tuple[float, float, float],
    pulse: float = 0.0,
) -> None:
    """Draw the sleek Antigravity rounded inverted-A gravity-well prism emblem."""
    # Soft atmospheric radial halo behind mark
    halo_r = size * (1.15 + 0.14 * pulse)
    grad = cairo.RadialGradient(cx, cy, size * 0.1, cx, cy, halo_r)
    grad.add_color_stop_rgba(0.0, primary[0], primary[1], primary[2], 0.34 + 0.18 * pulse)
    grad.add_color_stop_rgba(0.55, secondary[0], secondary[1], secondary[2], 0.10 + 0.06 * pulse)
    grad.add_color_stop_rgba(1.0, secondary[0], secondary[1], secondary[2], 0.0)
    ctx.arc(cx, cy, halo_r, 0, math.tau)
    ctx.set_source(grad)
    ctx.fill()

    # Smooth curved inverted-A arch (matches Antigravity app mark)
    s = size * 0.56
    lw = max(2.2, size * 0.165)
    ctx.save()
    ctx.set_line_cap(cairo.LINE_CAP_ROUND)
    ctx.set_line_join(cairo.LINE_JOIN_ROUND)
    ctx.new_path()
    ctx.move_to(cx - s * 0.78, cy + s * 0.72)
    ctx.curve_to(
        cx - s * 0.36, cy + s * 0.15,
        cx - s * 0.24, cy - s * 0.76,
        cx, cy - s * 0.76,
    )
    ctx.curve_to(
        cx + s * 0.24, cy - s * 0.76,
        cx + s * 0.36, cy + s * 0.15,
        cx + s * 0.78, cy + s * 0.72,
    )
    lg = cairo.LinearGradient(cx - s * 0.8, cy + s * 0.6, cx + s * 0.8, cy - s * 0.6)
    lg.add_color_stop_rgba(0.0, primary[0], primary[1], primary[2], 1.0)
    lg.add_color_stop_rgba(0.52, secondary[0], secondary[1], secondary[2], 1.0)
    lg.add_color_stop_rgba(1.0, WHITE[0], WHITE[1], WHITE[2], 0.96)
    ctx.set_source(lg)
    ctx.set_line_width(lw)
    ctx.stroke()

    # Inner floating core dot under arch
    dot_y = cy + s * 0.24 - pulse * size * 0.04
    ctx.arc(cx, dot_y, max(1.6, size * 0.105), 0, math.tau)
    ctx.set_source_rgba(WHITE[0], WHITE[1], WHITE[2], 0.92)
    ctx.fill()
    ctx.restore()


# ---------------------------------------------------------------------------
# Runtime Animation Data Structures
# ---------------------------------------------------------------------------
@dataclass
class CursorState:
    x: float = 960.0
    y: float = 540.0
    start_x: float = 960.0
    start_y: float = 540.0
    target_x: float = 960.0
    target_y: float = 540.0
    move_started_at: float = 0.0
    move_duration: float = 0.16
    last_active_at: float = 0.0
    visible: bool = False
    label: str = ""
    trail: list[tuple[float, float, float]] = field(default_factory=list)


@dataclass
class Ripple:
    x: float
    y: float
    kind: str  # click | double | right | scroll | drag
    rgb: tuple[float, float, float]
    created_at: float
    duration: float = 0.62
    to_x: float = 0.0
    to_y: float = 0.0
    direction: str = "down"


# ---------------------------------------------------------------------------
# Full-Screen Overlay Renderer (Edge Glow + Annotations + Ripples + Cursor)
# ---------------------------------------------------------------------------
def _draw_label_pill(
    ctx: cairo.Context,
    text: str,
    x: float,
    y: float,
    accent: tuple[float, float, float],
    alpha: float,
    screen_w: int,
    screen_h: int,
    font_size: float = 12.5,
    align: str = "left",
) -> None:
    if not text or alpha <= 0.01:
        return
    _select_font(ctx, FONT_UI, bold=True, size=font_size)
    ext = ctx.text_extents(text)
    pad_x = 10.0
    dot_space = 12.0
    pw = ext.x_advance + pad_x * 2 + dot_space
    ph = font_size + 11.0
    if align == "center":
        px = x - pw / 2.0
    elif align == "right":
        px = x - pw
    else:
        px = x
    py = y - ph / 2.0
    px = max(8.0, min(screen_w - pw - 8.0, px))
    py = max(8.0, min(screen_h - ph - 8.0, py))

    rounded_rect(ctx, px, py + 2.0, pw, ph, ph / 2.0)
    ctx.set_source_rgba(0.0, 0.0, 0.0, 0.34 * alpha)
    ctx.fill()

    rounded_rect(ctx, px, py, pw, ph, ph / 2.0)
    ctx.set_source_rgba(CARD_BG[0], CARD_BG[1], CARD_BG[2], 0.92 * alpha)
    ctx.fill()
    ctx.set_source_rgba(accent[0], accent[1], accent[2], 0.65 * alpha)
    ctx.set_line_width(1.2)
    ctx.stroke()

    # Tiny glowing accent dot
    ctx.arc(px + pad_x + 2.5, py + ph / 2.0, 3.0, 0, math.tau)
    ctx.set_source_rgba(accent[0], accent[1], accent[2], alpha)
    ctx.fill()

    ctx.move_to(px + pad_x + dot_space - 1.0, py + ph / 2.0 + ext.height / 2.0 - 1.0)
    ctx.set_source_rgba(WHITE[0], WHITE[1], WHITE[2], alpha)
    ctx.show_text(text)


def _draw_edge_glow(
    ctx: cairo.Context,
    w: int,
    h: int,
    primary: tuple[float, float, float],
    secondary: tuple[float, float, float],
    now: float,
    mode: str,
    stopped: bool,
    acting: bool,
) -> None:
    """Feathered Skydive-style perimeter aura that tells you at a glance who has control."""
    if stopped:
        base_alpha = 0.55
        glow_depth = 26.0
    elif acting:
        base_alpha = 0.52 + 0.14 * math.sin(now * 5.0)
        glow_depth = 30.0
    elif mode == "do":
        base_alpha = 0.34 + 0.08 * math.sin(now * 2.2)
        glow_depth = 22.0
    elif mode == "paused":
        base_alpha = 0.38 + 0.08 * math.sin(now * 2.8)
        glow_depth = 22.0
    else:  # show
        base_alpha = 0.24 + 0.07 * math.sin(now * 1.6)
        glow_depth = 18.0

    # Gently oscillating gradient blend
    shift = 0.5 + 0.5 * math.sin(now * (2.6 if acting else 0.9))
    c1 = (
        primary[0] * (1.0 - shift * 0.4) + secondary[0] * (shift * 0.4),
        primary[1] * (1.0 - shift * 0.4) + secondary[1] * (shift * 0.4),
        primary[2] * (1.0 - shift * 0.4) + secondary[2] * (shift * 0.4),
    )

    def strip(gx0: float, gy0: float, gx1: float, gy1: float, rx: float, ry: float, rw: float, rh: float) -> None:
        g = cairo.LinearGradient(gx0, gy0, gx1, gy1)
        g.add_color_stop_rgba(0.0, c1[0], c1[1], c1[2], base_alpha)
        g.add_color_stop_rgba(0.28, primary[0], primary[1], primary[2], base_alpha * 0.36)
        g.add_color_stop_rgba(1.0, secondary[0], secondary[1], secondary[2], 0.0)
        ctx.rectangle(rx, ry, rw, rh)
        ctx.set_source(g)
        ctx.fill()

    d = glow_depth
    strip(0, 0, 0, d, 0, 0, w, d)
    strip(0, h, 0, h - d, 0, h - d, w, d)
    strip(0, 0, d, 0, 0, 0, d, h)
    strip(w, 0, w - d, 0, w - d, 0, d, h)

    # Crisp 2px outer Antigravity prism hairline
    ctx.rectangle(1.0, 1.0, w - 2.0, h - 2.0)
    border = cairo.LinearGradient(0, 0, w, h)
    border.add_color_stop_rgba(0.0, primary[0], primary[1], primary[2], base_alpha * 1.15)
    border.add_color_stop_rgba(0.5, secondary[0], secondary[1], secondary[2], base_alpha * 0.95)
    border.add_color_stop_rgba(1.0, primary[0], primary[1], primary[2], base_alpha * 1.15)
    ctx.set_source(border)
    ctx.set_line_width(2.0)
    ctx.stroke()


def _wrap_text(ctx: cairo.Context, text: str, max_width: float) -> list[str]:
    words = text.split()
    if not words:
        return []
    lines: list[str] = []
    cur = words[0]
    for word in words[1:]:
        cand = f"{cur} {word}"
        if ctx.text_extents(cand).x_advance <= max_width:
            cur = cand
        else:
            lines.append(cur)
            cur = word
    lines.append(cur)
    return lines[:5]


def _draw_annotation(
    ctx: cairo.Context,
    item: dict[str, Any],
    now: float,
    screen_w: int,
    screen_h: int,
) -> bool:
    """Draw one annotation with smooth enter/exit animations. Returns True if still animating."""
    expires_at = float(item.get("expires_at", 0.0))
    if expires_at <= now:
        return False
    created_at = float(item.get("created_at", expires_at - 8.0))
    age = max(0.0, now - created_at)
    rem = max(0.0, expires_at - now)

    enter_t = ease_out_cubic(age / 0.22)
    exit_t = min(1.0, rem / 0.38)
    alpha = enter_t * exit_t
    animating = age < 0.28 or rem < 0.42

    kind = str(item.get("kind", "box")).lower()
    rgb = hex_to_rgb(str(item.get("color", "#4285F4")), G_BLUE)
    x = float(item.get("x", 0))
    y = float(item.get("y", 0))
    w = float(item.get("w", 140))
    h = float(item.get("h", 44))
    label = str(item.get("label", ""))

    if kind == "box":
        # Subtle breathing scale on enter
        inset = (1.0 - enter_t) * 6.0
        bx, by, bw, bh = x - inset, y - inset, max(16.0, w + inset * 2), max(16.0, h + inset * 2)
        r = min(14.0, bh * 0.26)
        rounded_rect(ctx, bx, by, bw, bh, r)
        ctx.set_source_rgba(rgb[0], rgb[1], rgb[2], 0.09 * alpha)
        ctx.fill_preserve()
        ctx.set_source_rgba(rgb[0], rgb[1], rgb[2], 0.88 * alpha)
        ctx.set_line_width(2.0)
        ctx.stroke()

        # Soft outer glow stroke
        rounded_rect(ctx, bx - 1.5, by - 1.5, bw + 3.0, bh + 3.0, r + 1.5)
        ctx.set_source_rgba(rgb[0], rgb[1], rgb[2], 0.24 * alpha)
        ctx.set_line_width(5.0)
        ctx.stroke()

        # Crisp corner-bracket reticle ticks
        c_len = min(18.0, bw * 0.22, bh * 0.30)
        ctx.set_line_width(3.0)
        ctx.set_line_cap(cairo.LINE_CAP_ROUND)
        ctx.set_source_rgba(min(1.0, rgb[0] + 0.25), min(1.0, rgb[1] + 0.25), min(1.0, rgb[2] + 0.25), 0.96 * alpha)
        corners = [
            (bx, by, 1, 1),
            (bx + bw, by, -1, 1),
            (bx, by + bh, 1, -1),
            (bx + bw, by + bh, -1, -1),
        ]
        for cx, cy, dx, dy in corners:
            ctx.move_to(cx + dx * c_len, cy)
            ctx.line_to(cx, cy)
            ctx.line_to(cx, cy + dy * c_len)
            ctx.stroke()

        if label:
            ly = by - 22.0 if by > 46.0 else by + bh + 22.0
            _draw_label_pill(ctx, label, bx + 4.0, ly, rgb, alpha, screen_w, screen_h)
        return animating

    if kind == "ring":
        base_r = max(16.0, min(w, h) * 0.5)
        pulse = 0.5 + 0.5 * math.sin(now * 4.5)
        draw_r = base_r * (0.72 + 0.28 * enter_t)
        animating = True  # gentle pulse

        # Translucent target wash
        ctx.arc(x, y, draw_r, 0, math.tau)
        ctx.set_source_rgba(rgb[0], rgb[1], rgb[2], 0.11 * alpha)
        ctx.fill()

        # Outer breathing halo
        ctx.arc(x, y, draw_r + 5.0 + pulse * 5.0, 0, math.tau)
        ctx.set_source_rgba(rgb[0], rgb[1], rgb[2], (0.28 - 0.12 * pulse) * alpha)
        ctx.set_line_width(2.0)
        ctx.stroke()

        # Smooth draw-on arc
        end_ang = -math.pi / 2.0 + math.tau * min(1.0, enter_t * 1.15)
        ctx.arc(x, y, draw_r, -math.pi / 2.0, end_ang)
        ctx.set_source_rgba(rgb[0], rgb[1], rgb[2], 0.96 * alpha)
        ctx.set_line_width(3.0)
        ctx.set_line_cap(cairo.LINE_CAP_ROUND)
        ctx.stroke()

        if label:
            _draw_label_pill(ctx, label, x + draw_r + 12.0, y, rgb, alpha, screen_w, screen_h)
        return animating

    if kind == "arrow":
        tx = float(item.get("to_x", x + 120))
        ty = float(item.get("to_y", y + 80))
        dx, dy = tx - x, ty - y
        dist = math.hypot(dx, dy) or 1.0
        # Gentle organic arc perpendicular to segment
        nx, ny = -dy / dist, dx / dist
        bend = min(38.0, dist * 0.16)
        cx, cy = (x + tx) * 0.5 + nx * bend, (y + ty) * 0.5 + ny * bend

        prog = ease_out_cubic(age / 0.28)
        if prog < 1.0:
            animating = True
        steps = 28
        max_i = max(1, int(steps * prog))
        pts: list[tuple[float, float]] = []
        for i in range(max_i + 1):
            t = i / steps
            px = (1 - t) ** 2 * x + 2 * (1 - t) * t * cx + t ** 2 * tx
            py = (1 - t) ** 2 * y + 2 * (1 - t) * t * cy + t ** 2 * ty
            pts.append((px, py))

        ctx.set_line_cap(cairo.LINE_CAP_ROUND)
        ctx.set_line_join(cairo.LINE_JOIN_ROUND)
        # Glow
        ctx.move_to(*pts[0])
        for px, py in pts[1:]:
            ctx.line_to(px, py)
        ctx.set_source_rgba(rgb[0], rgb[1], rgb[2], 0.28 * alpha)
        ctx.set_line_width(8.0)
        ctx.stroke()

        # Core stroke
        ctx.move_to(*pts[0])
        for px, py in pts[1:]:
            ctx.line_to(px, py)
        ctx.set_source_rgba(rgb[0], rgb[1], rgb[2], 0.96 * alpha)
        ctx.set_line_width(3.2)
        ctx.stroke()

        # Arrowhead oriented along end tangent
        if len(pts) >= 2:
            ex, ey = pts[-1]
            bx2, by2 = pts[-2]
            ang = math.atan2(ey - by2, ex - bx2)
            head = 13.0
            ctx.new_path()
            ctx.move_to(ex, ey)
            ctx.line_to(ex - head * math.cos(ang - 0.48), ey - head * math.sin(ang - 0.48))
            ctx.move_to(ex, ey)
            ctx.line_to(ex - head * math.cos(ang + 0.48), ey - head * math.sin(ang + 0.48))
            ctx.set_source_rgba(rgb[0], rgb[1], rgb[2], 0.98 * alpha)
            ctx.set_line_width(3.2)
            ctx.stroke()

        if label:
            _draw_label_pill(ctx, label, x, y - 18.0, rgb, alpha, screen_w, screen_h, align="center")
        return animating

    if kind == "freehand":
        raw_pts = item.get("points") or []
        if len(raw_pts) >= 2:
            prog = ease_out_cubic(age / 0.34)
            if prog < 1.0:
                animating = True
            count = max(2, int(len(raw_pts) * prog))
            sub = [(float(p[0]), float(p[1])) for p in raw_pts[:count] if isinstance(p, (list, tuple)) and len(p) >= 2]
            if len(sub) >= 2:
                def trace_smooth() -> None:
                    ctx.new_path()
                    ctx.move_to(*sub[0])
                    if len(sub) == 2:
                        ctx.line_to(*sub[1])
                    else:
                        for i in range(1, len(sub) - 1):
                            mx = (sub[i][0] + sub[i + 1][0]) * 0.5
                            my = (sub[i][1] + sub[i + 1][1]) * 0.5
                            prev_x, prev_y = (
                                sub[0] if i == 1 else ((sub[i - 1][0] + sub[i][0]) * 0.5, (sub[i - 1][1] + sub[i][1]) * 0.5)
                            )
                            c1x = prev_x + (2.0 / 3.0) * (sub[i][0] - prev_x)
                            c1y = prev_y + (2.0 / 3.0) * (sub[i][1] - prev_y)
                            c2x = mx + (2.0 / 3.0) * (sub[i][0] - mx)
                            c2y = my + (2.0 / 3.0) * (sub[i][1] - my)
                            ctx.curve_to(c1x, c1y, c2x, c2y, mx, my)
                        ctx.line_to(*sub[-1])

                ctx.set_line_cap(cairo.LINE_CAP_ROUND)
                ctx.set_line_join(cairo.LINE_JOIN_ROUND)
                trace_smooth()
                ctx.set_source_rgba(rgb[0], rgb[1], rgb[2], 0.25 * alpha)
                ctx.set_line_width(9.0)
                ctx.stroke()

                trace_smooth()
                ctx.set_source_rgba(rgb[0], rgb[1], rgb[2], 0.94 * alpha)
                ctx.set_line_width(3.4)
                ctx.stroke()
            if label and sub:
                _draw_label_pill(ctx, label, sub[0][0], sub[0][1] - 20.0, rgb, alpha, screen_w, screen_h)
        return animating

    if kind == "ghost_step":
        step_num = str(item.get("step_num", item.get("label", "1")))
        rad = 15.0 * (0.72 + 0.28 * enter_t)
        pulse = 0.5 + 0.5 * math.sin(now * 4.0)
        # Outer glowing halo
        ctx.arc(x, y, rad + 4.5 + pulse * 3.0, 0, math.tau)
        ctx.set_source_rgba(rgb[0], rgb[1], rgb[2], 0.28 * alpha)
        ctx.fill()
        # Obsidian circle badge with accent rim
        ctx.arc(x, y, rad, 0, math.tau)
        ctx.set_source_rgba(GLASS_BG[0], GLASS_BG[1], GLASS_BG[2], 0.96 * alpha)
        ctx.fill_preserve()
        ctx.set_source_rgba(rgb[0], rgb[1], rgb[2], 0.98 * alpha)
        ctx.set_line_width(2.2)
        ctx.stroke()
        _select_font(ctx, FONT_UI, bold=True, size=13.0)
        ext = ctx.text_extents(step_num)
        ctx.move_to(x - ext.x_advance * 0.5, y - ext.y_bearing * 0.5 - ext.height * 0.05)
        ctx.set_source_rgba(WHITE[0], WHITE[1], WHITE[2], alpha)
        ctx.show_text(step_num)
        sub_lbl = str(item.get("sub_label", ""))
        if sub_lbl:
            _draw_label_pill(ctx, sub_lbl, x + rad + 10.0, y, rgb, alpha, screen_w, screen_h, font_size=11.5)
        return True

    if kind == "note":
        _select_font(ctx, FONT_UI, bold=False, size=13.5)
        max_w = max(220.0, min(480.0, w if w > 120 else 360.0))
        lines = _wrap_text(ctx, label, max_w - 36.0)
        line_h = 20.0
        text_w = max((ctx.text_extents(ln).x_advance for ln in lines), default=80.0)
        bw = max(136.0, min(max_w, text_w + 44.0))
        bh = max(42.0, len(lines) * line_h + 24.0)
        lift = (1.0 - enter_t) * 8.0
        bx = max(12.0, min(screen_w - bw - 12.0, x))
        by = max(12.0, min(screen_h - bh - 12.0, y + lift))

        # Optional curved leader line to (to_x, to_y)
        tx = float(item.get("to_x", 0))
        ty = float(item.get("to_y", 0))
        if tx > 0 or ty > 0:
            sx = bx + bw * 0.5
            sy = by + bh if ty > by + bh else by
            ctx.move_to(sx, sy)
            ctx.curve_to(sx, (sy + ty) * 0.5, tx, (sy + ty) * 0.5, tx, ty)
            ctx.set_source_rgba(rgb[0], rgb[1], rgb[2], 0.72 * alpha)
            ctx.set_line_width(2.0)
            ctx.stroke()
            ctx.arc(tx, ty, 4.5, 0, math.tau)
            ctx.set_source_rgba(rgb[0], rgb[1], rgb[2], 0.95 * alpha)
            ctx.fill()

        _draw_shadow_rounded(ctx, bx, by, bw, bh, 14.0, spread=8.0, alpha=0.34 * alpha)
        rounded_rect(ctx, bx, by, bw, bh, 14.0)
        ctx.set_source_rgba(GLASS_BG[0], GLASS_BG[1], GLASS_BG[2], 0.94 * alpha)
        ctx.fill_preserve()
        ctx.set_source_rgba(1.0, 1.0, 1.0, 0.12 * alpha)
        ctx.set_line_width(1.1)
        ctx.stroke()

        # Left accent bar
        rounded_rect(ctx, bx + 7.0, by + 10.0, 3.5, bh - 20.0, 2.0)
        ctx.set_source_rgba(rgb[0], rgb[1], rgb[2], 0.95 * alpha)
        ctx.fill()

        _select_font(ctx, FONT_UI, bold=False, size=13.5)
        ctx.set_source_rgba(WHITE[0], WHITE[1], WHITE[2], alpha)
        ty_text = by + 23.0
        for ln in lines:
            ctx.move_to(bx + 20.0, ty_text)
            ctx.show_text(ln)
            ty_text += line_h
        return animating

    return False


def _draw_ripple(ctx: cairo.Context, r: Ripple, now: float) -> bool:
    age = now - r.created_at
    if age >= r.duration:
        return False
    t = ease_out_cubic(age / r.duration)
    alpha = 1.0 - (age / r.duration) ** 1.35

    if r.kind == "scroll":
        dir_sign = -1.0 if r.direction == "up" else 1.0
        offset = dir_sign * t * 28.0
        cx, cy = r.x, r.y + offset
        ctx.set_line_cap(cairo.LINE_CAP_ROUND)
        ctx.set_line_join(cairo.LINE_JOIN_ROUND)
        for i in range(2):
            yy = cy + i * 10.0 * dir_sign
            a = alpha * (1.0 - i * 0.35)
            ctx.new_path()
            ctx.move_to(cx - 10.0, yy - 5.0 * dir_sign)
            ctx.line_to(cx, yy + 5.0 * dir_sign)
            ctx.line_to(cx + 10.0, yy - 5.0 * dir_sign)
            ctx.set_source_rgba(r.rgb[0], r.rgb[1], r.rgb[2], a)
            ctx.set_line_width(2.8)
            ctx.stroke()
        return True

    if r.kind == "drag":
        ctx.set_line_cap(cairo.LINE_CAP_ROUND)
        ctx.move_to(r.x, r.y)
        ctx.line_to(r.to_x, r.to_y)
        ctx.set_source_rgba(r.rgb[0], r.rgb[1], r.rgb[2], 0.35 * alpha)
        ctx.set_line_width(7.0)
        ctx.stroke()
        ctx.move_to(r.x, r.y)
        ctx.line_to(r.to_x, r.to_y)
        ctx.set_source_rgba(r.rgb[0], r.rgb[1], r.rgb[2], 0.92 * alpha)
        ctx.set_line_width(2.6)
        ctx.stroke()
        ctx.arc(r.to_x, r.to_y, 6.0 + 18.0 * t, 0, math.tau)
        ctx.set_source_rgba(r.rgb[0], r.rgb[1], r.rgb[2], 0.72 * alpha)
        ctx.set_line_width(2.2)
        ctx.stroke()
        return True

    # Click / Double / Right ripple
    radius = 6.0 + t * (34.0 if r.kind == "double" else 28.0)
    ctx.arc(r.x, r.y, radius, 0, math.tau)
    ctx.set_source_rgba(r.rgb[0], r.rgb[1], r.rgb[2], 0.85 * alpha)
    ctx.set_line_width(2.8 * (1.0 - t * 0.45))
    ctx.stroke()

    # Soft center flash
    if age < 0.22:
        fa = 1.0 - age / 0.22
        ctx.arc(r.x, r.y, 5.5 + t * 5.0, 0, math.tau)
        ctx.set_source_rgba(r.rgb[0], r.rgb[1], r.rgb[2], 0.65 * fa)
        ctx.fill()

    if r.kind == "double" and age > 0.11:
        t2 = ease_out_cubic((age - 0.11) / (r.duration - 0.11))
        a2 = 1.0 - ((age - 0.11) / (r.duration - 0.11)) ** 1.3
        ctx.arc(r.x, r.y, 5.0 + t2 * 26.0, 0, math.tau)
        ctx.set_source_rgba(WHITE[0], WHITE[1], WHITE[2], 0.72 * a2)
        ctx.set_line_width(2.0)
        ctx.stroke()
    return True


def _draw_agent_cursor(
    ctx: cairo.Context,
    cursor: CursorState,
    primary: tuple[float, float, float],
    secondary: tuple[float, float, float],
    now: float,
    screen_w: int,
    screen_h: int,
) -> bool:
    """Draw the distinct Antigravity agent ghost cursor + trail + nameplate pill."""
    if not cursor.visible:
        return False
    idle = now - cursor.last_active_at
    if idle > 6.5:
        return False
    alpha = 1.0 if idle < 5.2 else max(0.0, 1.0 - (idle - 5.2) / 1.3)
    animating = idle < 6.5

    # Fading motion comet trail
    alive_trail = [(tx, ty, ts) for (tx, ty, ts) in cursor.trail if now - ts < 0.28]
    cursor.trail = alive_trail
    if len(alive_trail) >= 2:
        for i in range(1, len(alive_trail)):
            x0, y0, _ = alive_trail[i - 1]
            x1, y1, t1 = alive_trail[i]
            frac = max(0.0, 1.0 - (now - t1) / 0.28)
            ctx.move_to(x0, y0)
            ctx.line_to(x1, y1)
            ctx.set_source_rgba(primary[0], primary[1], primary[2], 0.42 * frac * alpha)
            ctx.set_line_width(max(1.2, 5.0 * frac))
            ctx.set_line_cap(cairo.LINE_CAP_ROUND)
            ctx.stroke()

    cx, cy = cursor.x, cursor.y
    # Subtle locator glow behind cursor tip
    grad = cairo.RadialGradient(cx, cy, 1.0, cx, cy, 18.0)
    grad.add_color_stop_rgba(0.0, primary[0], primary[1], primary[2], 0.42 * alpha)
    grad.add_color_stop_rgba(1.0, primary[0], primary[1], primary[2], 0.0)
    ctx.arc(cx, cy, 18.0, 0, math.tau)
    ctx.set_source(grad)
    ctx.fill()

    def cursor_path(ox: float = 0.0, oy: float = 0.0) -> None:
        ctx.new_path()
        ctx.move_to(cx + ox, cy + oy)
        ctx.line_to(cx + ox, cy + oy + 22.0)
        ctx.line_to(cx + ox + 5.8, cy + oy + 17.2)
        ctx.line_to(cx + ox + 9.4, cy + oy + 25.0)
        ctx.line_to(cx + ox + 12.6, cy + oy + 23.6)
        ctx.line_to(cx + ox + 9.0, cy + oy + 15.8)
        ctx.line_to(cx + ox + 16.0, cy + oy + 15.4)
        ctx.close_path()

    # Drop shadow
    cursor_path(1.5, 2.5)
    ctx.set_source_rgba(0.0, 0.0, 0.0, 0.42 * alpha)
    ctx.fill()

    # Antigravity ink arrow with crisp bright rim
    cursor_path(0.0, 0.0)
    ctx.set_source_rgba(INK_BG[0], INK_BG[1], INK_BG[2], 0.96 * alpha)
    ctx.fill_preserve()
    ctx.set_source_rgba(WHITE[0], WHITE[1], WHITE[2], 0.98 * alpha)
    ctx.set_line_width(1.65)
    ctx.set_line_join(cairo.LINE_JOIN_ROUND)
    ctx.stroke()

    # Micro accent core near cursor heel
    ctx.arc(cx + 5.5, cy + 12.0, 2.2, 0, math.tau)
    ctx.set_source_rgba(primary[0], primary[1], primary[2], alpha)
    ctx.fill()

    # Floating nameplate pill (fades out after 2.8s of stillness)
    if idle < 3.4:
        badge_a = alpha * (1.0 if idle < 2.6 else max(0.0, 1.0 - (idle - 2.6) / 0.8))
        badge_text = cursor.label or "Antigravity"
        _draw_label_pill(ctx, badge_text, cx + 18.0, cy + 20.0, primary, badge_a, screen_w, screen_h, font_size=11.0)
    return animating


def _draw_snip_overlay(
    ctx: cairo.Context,
    w: int,
    h: int,
    snip: dict[str, Any],
) -> None:
    """Dim scrim with cut-out selection marquee and live WxH dimension pill."""
    # Dim entire screen lightly
    ctx.rectangle(0, 0, w, h)
    ctx.set_source_rgba(0.03, 0.035, 0.05, 0.42)
    ctx.fill()

    dragging = bool(snip.get("dragging", False))
    if not dragging:
        _draw_label_pill(ctx, "Drag to snip region  ·  Esc to cancel", w * 0.5, 92.0, SKY, 1.0, w, h, font_size=12.5, align="center")
        return

    x0, y0 = float(snip.get("x0", 0)), float(snip.get("y0", 0))
    x1, y1 = float(snip.get("x1", 0)), float(snip.get("y1", 0))
    rx, ry = min(x0, x1), min(y0, y1)
    rw, rh = abs(x1 - x0), abs(y1 - y0)
    if rw < 2 or rh < 2:
        return
    # Clear selected interior back to crisp transparent live view!
    ctx.save()
    ctx.set_operator(cairo.OPERATOR_CLEAR)
    ctx.rectangle(rx, ry, rw, rh)
    ctx.fill()
    ctx.restore()

    ctx.rectangle(rx, ry, rw, rh)
    ctx.set_source_rgba(SKY[0], SKY[1], SKY[2], 0.96)
    ctx.set_line_width(2.0)
    ctx.stroke()

    dim_txt = f"{int(round(rw))} × {int(round(rh))}"
    _draw_label_pill(ctx, dim_txt, rx, max(20.0, ry - 18.0), SKY, 1.0, w, h, font_size=11.0)


def _draw_xray_overlay(
    ctx: cairo.Context,
    w: int,
    h: int,
    xray: dict[str, Any],
) -> None:
    """Draw live Hover X-Ray element bounding box and compact metadata badge."""
    bounds = xray.get("bounds")
    cx = float(xray.get("cursor_x", 0))
    cy = float(xray.get("cursor_y", 0))
    if isinstance(bounds, (list, tuple)) and len(bounds) == 4:
        x0, y0, x1, y1 = float(bounds[0]), float(bounds[1]), float(bounds[2]), float(bounds[3])
        bw, bh = max(4.0, x1 - x0), max(4.0, y1 - y0)
        rounded_rect(ctx, x0, y0, bw, bh, 6.0)
        ctx.set_source_rgba(SKY[0], SKY[1], SKY[2], 0.08)
        ctx.fill_preserve()
        ctx.set_source_rgba(SKY[0], SKY[1], SKY[2], 0.92)
        ctx.set_line_width(1.6)
        ctx.set_dash([5.0, 3.0])
        ctx.stroke()
        ctx.set_dash([])

    ctype = str(xray.get("control_type", "Point"))
    name = str(xray.get("name", ""))
    aid = str(xray.get("automation_id", ""))
    is_pw = bool(xray.get("is_password", False))
    line1 = f"{ctype}" + (" · [PASSWORD]" if is_pw else (f' · "{name[:34]}"' if name else ""))
    line2 = f"({int(cx)}, {int(cy)})" + (f"  id:{aid[:28]}" if aid else "")

    _select_font(ctx, FONT_UI, bold=True, size=11.0)
    w1 = ctx.text_extents(line1).x_advance
    _select_font(ctx, FONT_MONO, bold=False, size=9.8)
    w2 = ctx.text_extents(line2).x_advance
    pw = max(140.0, min(420.0, max(w1, w2) + 26.0))
    ph = 44.0
    px = min(w - pw - 10.0, max(10.0, cx + 18.0))
    py = min(h - ph - 10.0, max(10.0, cy + 20.0))

    _draw_shadow_rounded(ctx, px, py, pw, ph, 10.0, spread=5.0, alpha=0.32)
    rounded_rect(ctx, px, py, pw, ph, 10.0)
    ctx.set_source_rgba(GLASS_BG[0], GLASS_BG[1], GLASS_BG[2], 0.95)
    ctx.fill_preserve()
    ctx.set_source_rgba(SKY[0], SKY[1], SKY[2], 0.55)
    ctx.set_line_width(1.1)
    ctx.stroke()

    _select_font(ctx, FONT_UI, bold=True, size=11.0)
    ctx.move_to(px + 11.0, py + 18.0)
    ctx.set_source_rgba(AMBER[0] if is_pw else WHITE[0], AMBER[1] if is_pw else WHITE[1], AMBER[2] if is_pw else WHITE[2], 0.98)
    ctx.show_text(_truncate(ctx, line1, pw - 22.0))

    _select_font(ctx, FONT_MONO, bold=False, size=9.8)
    ctx.move_to(px + 11.0, py + 34.0)
    ctx.set_source_rgba(TEXT_MUTED[0], TEXT_MUTED[1], TEXT_MUTED[2], 0.95)
    ctx.show_text(_truncate(ctx, line2, pw - 22.0))


def render_fullscreen(
    ctx: cairo.Context,
    w: int,
    h: int,
    state: dict[str, Any],
    annotations: list[dict[str, Any]],
    ripples: list[Ripple],
    cursor: CursorState,
    now: float,
    xray: dict[str, Any] | None = None,
    snip: dict[str, Any] | None = None,
) -> bool:
    """Render entire click-through overlay canvas. Returns True if continuous animation is active."""
    ctx.set_operator(cairo.OPERATOR_CLEAR)
    ctx.paint()
    ctx.set_operator(cairo.OPERATOR_OVER)

    mode = str(state.get("mode", "show")).lower()
    stopped = bool(state.get("stopped", False))
    acting = bool(state.get("acting", False))
    edge_glow = bool(state.get("edge_glow", True))
    collapsed = bool(state.get("collapsed", False))
    cursor_visible = bool(state.get("cursor_visible", True))

    primary, secondary = mode_palette(mode, stopped=stopped)
    animating = False

    if edge_glow and not (collapsed and mode == "show" and not stopped and not acting):
        _draw_edge_glow(ctx, w, h, primary, secondary, now, mode, stopped, acting)
        if acting or stopped or mode in ("do", "paused", "show"):
            animating = True  # smooth breathing edge aura (throttled when idle)

    for item in annotations:
        if _draw_annotation(ctx, item, now, w, h):
            animating = True

    alive_ripples: list[Ripple] = []
    for rp in ripples:
        if _draw_ripple(ctx, rp, now):
            alive_ripples.append(rp)
            animating = True
    ripples[:] = alive_ripples

    if cursor_visible and _draw_agent_cursor(ctx, cursor, primary, secondary, now, w, h):
        animating = True

    if xray:
        _draw_xray_overlay(ctx, w, h, xray)

    if snip:
        _draw_snip_overlay(ctx, w, h, snip)
        animating = True

    return animating


# ---------------------------------------------------------------------------
# Floating Interactive Control Pill Renderer
# ---------------------------------------------------------------------------
@dataclass
class PillMetrics:
    scale: float
    win_w: int
    win_h: int
    hit_rects: dict[str, tuple[float, float, float, float]] = field(default_factory=dict)


def _truncate(ctx: cairo.Context, text: str, max_w: float) -> str:
    if ctx.text_extents(text).x_advance <= max_w:
        return text
    if len(text) <= 2:
        return text
    lo, hi = 0, len(text)
    best = "…"
    while lo <= hi:
        mid = (lo + hi) // 2
        cand = text[:mid].rstrip() + "…"
        if ctx.text_extents(cand).x_advance <= max_w:
            best = cand
            lo = mid + 1
        else:
            hi = mid - 1
    return best


def compute_pill_window_size(
    scale: float,
    state: dict[str, Any],
    confirm: dict[str, Any] | None,
    command_open: bool = False,
) -> tuple[int, int]:
    """Return physical bitmap dimensions (w, h) including shadow margin."""
    if state.get("collapsed"):
        side = int(round(72 * scale))
        return side, side
    base_w = 640
    base_h = 70  # 46 pill + 24 shadow margin
    if command_open:
        base_h += 50
    if state.get("batch_progress"):
        base_h += 44
    if confirm:
        base_h += 114
    return int(round(base_w * scale)), int(round(base_h * scale))


def render_pill(
    ctx: cairo.Context,
    win_w: int,
    win_h: int,
    scale: float,
    state: dict[str, Any],
    hover_id: str | None,
    thumb_pos: float,  # 0.0 = SHOW, 1.0 = DO (smoothly animated!)
    confirm: dict[str, Any] | None,
    now: float,
    command_open: bool = False,
    command_text: str = "",
    xray_active: bool = False,
) -> PillMetrics:
    """Render the Antigravity Skydive floating capsule and return exact click hit-rects."""
    ctx.set_operator(cairo.OPERATOR_CLEAR)
    ctx.paint()
    ctx.set_operator(cairo.OPERATOR_OVER)

    metrics = PillMetrics(scale=scale, win_w=win_w, win_h=win_h)
    mode = str(state.get("mode", "show")).lower()
    stopped = bool(state.get("stopped", False))
    listening = bool(state.get("listening", False))
    acting = bool(state.get("acting", False))
    collapsed = bool(state.get("collapsed", False))
    primary, secondary = mode_palette(mode, stopped=stopped)
    pulse = 0.5 + 0.5 * math.sin(now * (6.2 if acting or listening else 2.2))

    # ---------------- Collapsed Gravity-Well Orb ----------------
    if collapsed:
        cx, cy = win_w * 0.5, win_h * 0.5
        r = 24.0 * scale
        _draw_shadow_rounded(ctx, cx - r, cy - r, r * 2, r * 2, r, spread=8.0 * scale, alpha=0.38)
        ctx.arc(cx, cy, r, 0, math.tau)
        ctx.set_source_rgba(GLASS_BG[0], GLASS_BG[1], GLASS_BG[2], 0.94)
        ctx.fill_preserve()
        border_a = 0.55 if hover_id == "expand" else 0.24
        ctx.set_source_rgba(primary[0], primary[1], primary[2], border_a)
        ctx.set_line_width(1.6 * scale)
        ctx.stroke()

        draw_antigravity_emblem(ctx, cx, cy, 24.0 * scale, primary, secondary, pulse=pulse if (acting or listening or stopped) else 0.15)
        # Tiny live corner status dot
        dot_r = 4.2 * scale
        dx, dy = cx + r * 0.66, cy - r * 0.66
        ctx.arc(dx, dy, dot_r + 1.5 * scale, 0, math.tau)
        ctx.set_source_rgba(GLASS_BG[0], GLASS_BG[1], GLASS_BG[2], 1.0)
        ctx.fill()
        ctx.arc(dx, dy, dot_r, 0, math.tau)
        ctx.set_source_rgba(primary[0], primary[1], primary[2], 1.0)
        ctx.fill()

        metrics.hit_rects["expand"] = (cx - r, cy - r, cx + r, cy + r)
        return metrics

    # ---------------- Main Floating Capsule ----------------
    pad_x = 12.0 * scale
    pad_top = 8.0 * scale
    pill_w = win_w - pad_x * 2
    pill_h = 46.0 * scale
    px, py = pad_x, pad_top
    r = pill_h * 0.5

    _draw_shadow_rounded(ctx, px, py, pill_w, pill_h, r, spread=9.0 * scale, alpha=0.38)

    # Frosted obsidian glass base
    rounded_rect(ctx, px, py, pill_w, pill_h, r)
    bg = cairo.LinearGradient(px, py, px, py + pill_h)
    bg.add_color_stop_rgba(0.0, 0.114, 0.122, 0.153, 0.94)
    bg.add_color_stop_rgba(1.0, 0.075, 0.078, 0.098, 0.95)
    ctx.set_source(bg)
    ctx.fill_preserve()

    # Subtle outer border tinted by mode
    border_g = cairo.LinearGradient(px, py, px + pill_w, py + pill_h)
    border_g.add_color_stop_rgba(0.0, primary[0], primary[1], primary[2], 0.42 if (acting or stopped) else 0.24)
    border_g.add_color_stop_rgba(0.5, 1.0, 1.0, 1.0, 0.12)
    border_g.add_color_stop_rgba(1.0, secondary[0], secondary[1], secondary[2], 0.34 if (acting or stopped) else 0.18)
    ctx.set_source(border_g)
    ctx.set_line_width(1.25 * scale)
    ctx.stroke()

    # Inner top specular hairline
    rounded_rect(ctx, px + 1.5 * scale, py + 1.2 * scale, pill_w - 3.0 * scale, pill_h * 0.46, r - 1.5 * scale)
    spec = cairo.LinearGradient(px, py, px, py + pill_h * 0.46)
    spec.add_color_stop_rgba(0.0, 1.0, 1.0, 1.0, 0.08)
    spec.add_color_stop_rgba(1.0, 1.0, 1.0, 1.0, 0.0)
    ctx.set_source(spec)
    ctx.fill()

    cy = py + pill_h * 0.5
    cur_x = px + 14.0 * scale

    # 1. Antigravity Gravity-Well Emblem (also serves as drag handle!)
    emblem_sz = 23.0 * scale
    draw_antigravity_emblem(ctx, cur_x + emblem_sz * 0.45, cy, emblem_sz, primary, secondary, pulse=pulse if (acting or listening) else 0.18)
    cur_x += emblem_sz + 8.0 * scale

    # 2. Live Audio / Activity Waveform button (Skydive signature cue!)
    wf_w = 28.0 * scale
    wf_h = 28.0 * scale
    wf_x = cur_x
    wf_y = cy - wf_h * 0.5
    if hover_id == "waveform" or listening:
        rounded_rect(ctx, wf_x, wf_y, wf_w, wf_h, wf_h * 0.5)
        ctx.set_source_rgba(
            primary[0] if listening else 1.0,
            primary[1] if listening else 1.0,
            primary[2] if listening else 1.0,
            0.22 if listening else 0.10,
        )
        ctx.fill()
    bar_count = 5
    bar_gap = 3.8 * scale
    bar_w = 2.4 * scale
    start_bx = wf_x + (wf_w - ((bar_count - 1) * bar_gap + bar_w)) * 0.5
    raw_vl = state.get("voice_level")
    has_live_vl = isinstance(raw_vl, (int, float)) and raw_vl >= 0.01
    bar_weights = (0.52, 0.84, 1.0, 0.84, 0.52)
    for i in range(bar_count):
        if listening and has_live_vl:
            lvl = max(0.0, min(1.0, float(raw_vl)))
            ripple = 0.78 + 0.22 * math.sin(now * 9.5 + i * 1.1)
            amp = min(1.0, lvl * bar_weights[i] * ripple * 1.25)
            bh = (4.2 + amp * 13.5) * scale
            bc = SKY if i % 2 == 0 else primary
            ba = 0.98
        elif listening or acting:
            amp = 0.28 + 0.72 * abs(math.sin(now * (7.2 if acting else 5.2) + i * 1.15))
            bh = (5.0 + amp * 11.0) * scale
            bc = primary if i % 2 == 0 else secondary
            ba = 0.96
        else:
            bh = (3.4 + (1.8 if i == 2 else 0.9 if i in (1, 3) else 0.0)) * scale
            bc = TEXT_MUTED
            ba = 0.78
        rounded_rect(ctx, start_bx + i * bar_gap, cy - bh * 0.5, bar_w, bh, bar_w * 0.5)
        ctx.set_source_rgba(bc[0], bc[1], bc[2], ba)
        ctx.fill()
    metrics.hit_rects["waveform"] = (wf_x, wf_y, wf_x + wf_w, wf_y + wf_h)
    cur_x += wf_w + 8.0 * scale

    # 3. Segmented Show | Do switch with smooth sliding thumb
    seg_w = 104.0 * scale
    seg_h = 29.0 * scale
    seg_x = cur_x
    seg_y = cy - seg_h * 0.5
    rounded_rect(ctx, seg_x, seg_y, seg_w, seg_h, seg_h * 0.5)
    ctx.set_source_rgba(1.0, 1.0, 1.0, 0.065)
    ctx.fill_preserve()
    ctx.set_source_rgba(1.0, 1.0, 1.0, 0.08)
    ctx.set_line_width(1.0 * scale)
    ctx.stroke()

    half_w = seg_w * 0.5 - 2.5 * scale
    tx = seg_x + 2.5 * scale + thumb_pos * (seg_w * 0.5)
    if not stopped and mode != "paused":
        rounded_rect(ctx, tx, seg_y + 2.5 * scale, half_w, seg_h - 5.0 * scale, (seg_h - 5.0 * scale) * 0.5)
        tc = EMERALD_BRIGHT if thumb_pos > 0.5 else G_BLUE
        ctx.set_source_rgba(tc[0], tc[1], tc[2], 0.28)
        ctx.fill_preserve()
        ctx.set_source_rgba(tc[0], tc[1], tc[2], 0.72)
        ctx.set_line_width(1.1 * scale)
        ctx.stroke()

    _select_font(ctx, FONT_UI, bold=True, size=11.0 * scale)
    for idx, (key, lbl) in enumerate((("mode_show", "Show"), ("mode_do", "Do"))):
        bx0 = seg_x + idx * (seg_w * 0.5)
        bx1 = bx0 + seg_w * 0.5
        active = (not stopped and mode == "show" and idx == 0) or (not stopped and mode == "do" and idx == 1)
        ext = ctx.text_extents(lbl)
        ctx.move_to((bx0 + bx1) * 0.5 - ext.x_advance * 0.5, cy - ext.y_bearing * 0.5 - ext.height * 0.05)
        if active:
            ctx.set_source_rgba(WHITE[0], WHITE[1], WHITE[2], 0.98)
        elif hover_id == key:
            ctx.set_source_rgba(WHITE[0], WHITE[1], WHITE[2], 0.85)
        else:
            ctx.set_source_rgba(TEXT_MUTED[0], TEXT_MUTED[1], TEXT_MUTED[2], 0.86)
        ctx.show_text(lbl)
        metrics.hit_rects[key] = (bx0, seg_y, bx1, seg_y + seg_h)
    cur_x += seg_w + 11.0 * scale

    # Reserve right-side controls first so status ticker uses exact remaining space
    right_edge = px + pill_w - 10.0 * scale

    # Collapse chevron button
    col_sz = 26.0 * scale
    col_x = right_edge - col_sz
    col_y = cy - col_sz * 0.5
    if hover_id == "collapse":
        rounded_rect(ctx, col_x, col_y, col_sz, col_sz, col_sz * 0.5)
        ctx.set_source_rgba(1.0, 1.0, 1.0, 0.12)
        ctx.fill()
    ctx.set_line_cap(cairo.LINE_CAP_ROUND)
    ctx.set_line_join(cairo.LINE_JOIN_ROUND)
    ctx.move_to(col_x + 8.5 * scale, cy - 2.0 * scale)
    ctx.line_to(col_x + col_sz * 0.5, cy + 3.0 * scale)
    ctx.line_to(col_x + col_sz - 8.5 * scale, cy - 2.0 * scale)
    ctx.set_source_rgba(TEXT_MUTED[0], TEXT_MUTED[1], TEXT_MUTED[2], 0.95 if hover_id == "collapse" else 0.72)
    ctx.set_line_width(1.7 * scale)
    ctx.stroke()
    metrics.hit_rects["collapse"] = (col_x, col_y, col_x + col_sz, col_y + col_sz)
    right_edge = col_x - 5.0 * scale

    # Stop / Resume pill (matches Antigravity's sleek red × End capsule!)
    is_halted = stopped or mode == "paused"
    stop_lbl = "Resume" if stopped else "Stop"
    stop_w = (72.0 if stopped else 66.0) * scale
    stop_h = 29.0 * scale
    stop_x = right_edge - stop_w
    stop_y = cy - stop_h * 0.5
    rounded_rect(ctx, stop_x, stop_y, stop_w, stop_h, stop_h * 0.5)
    if stopped:
        base_c = EMERALD if hover_id != "stop" else EMERALD_BRIGHT
        ctx.set_source_rgba(base_c[0], base_c[1], base_c[2], 0.95)
    else:
        base_c = RED_BRIGHT if hover_id == "stop" else RED
        ctx.set_source_rgba(base_c[0], base_c[1], base_c[2], 0.94)
    ctx.fill()

    if stopped:
        # Play triangle
        ix = stop_x + 12.0 * scale
        ctx.new_path()
        ctx.move_to(ix, cy - 4.5 * scale)
        ctx.line_to(ix + 7.5 * scale, cy)
        ctx.line_to(ix, cy + 4.5 * scale)
        ctx.close_path()
        ctx.set_source_rgba(WHITE[0], WHITE[1], WHITE[2], 0.98)
        ctx.fill()
        lbl_x = ix + 11.0 * scale
    else:
        # Tiny rounded square stop glyph
        sq = 7.6 * scale
        rounded_rect(ctx, stop_x + 12.0 * scale, cy - sq * 0.5, sq, sq, 1.8 * scale)
        ctx.set_source_rgba(WHITE[0], WHITE[1], WHITE[2], 0.98)
        ctx.fill()
        lbl_x = stop_x + 24.5 * scale

    _select_font(ctx, FONT_UI, bold=True, size=11.0 * scale)
    ext = ctx.text_extents(stop_lbl)
    ctx.move_to(lbl_x, cy - ext.y_bearing * 0.5 - ext.height * 0.05)
    ctx.set_source_rgba(WHITE[0], WHITE[1], WHITE[2], 0.98)
    ctx.show_text(stop_lbl)
    metrics.hit_rects["stop"] = (stop_x, stop_y, stop_x + stop_w, stop_y + stop_h)
    right_edge = stop_x - 6.0 * scale

    # Pause / Play circular icon button
    p_sz = 28.0 * scale
    p_x = right_edge - p_sz
    p_y = cy - p_sz * 0.5
    rounded_rect(ctx, p_x, p_y, p_sz, p_sz, p_sz * 0.5)
    ctx.set_source_rgba(1.0, 1.0, 1.0, 0.14 if hover_id == "pause" else 0.065)
    ctx.fill()
    if is_halted:
        ctx.new_path()
        ctx.move_to(p_x + 11.2 * scale, cy - 4.8 * scale)
        ctx.line_to(p_x + 19.0 * scale, cy)
        ctx.line_to(p_x + 11.2 * scale, cy + 4.8 * scale)
        ctx.close_path()
        ctx.set_source_rgba(EMERALD_BRIGHT[0], EMERALD_BRIGHT[1], EMERALD_BRIGHT[2], 0.96)
        ctx.fill()
    else:
        rounded_rect(ctx, p_x + 10.0 * scale, cy - 4.8 * scale, 2.7 * scale, 9.6 * scale, 1.0 * scale)
        ctx.set_source_rgba(WHITE[0], WHITE[1], WHITE[2], 0.90)
        ctx.fill()
        rounded_rect(ctx, p_x + 15.3 * scale, cy - 4.8 * scale, 2.7 * scale, 9.6 * scale, 1.0 * scale)
        ctx.fill()
    metrics.hit_rects["pause"] = (p_x, p_y, p_x + p_sz, p_y + p_sz)
    right_edge = p_x - 5.0 * scale

    # Quick-Command (>_) and Region-Snip ([]) compact icon buttons
    for bid, is_on in (("snip", False), ("command", command_open)):
        b_sz = 26.0 * scale
        bx = right_edge - b_sz
        by_b = cy - b_sz * 0.5
        if hover_id == bid or is_on:
            rounded_rect(ctx, bx, by_b, b_sz, b_sz, b_sz * 0.5)
            ctx.set_source_rgba(G_BLUE[0] if is_on else 1.0, G_BLUE[1] if is_on else 1.0, G_BLUE[2] if is_on else 1.0, 0.28 if is_on else 0.12)
            ctx.fill()
        ctx.set_line_cap(cairo.LINE_CAP_ROUND)
        ctx.set_line_join(cairo.LINE_JOIN_ROUND)
        ctx.set_line_width(1.6 * scale)
        ctx.set_source_rgba(WHITE[0] if (is_on or hover_id == bid) else TEXT_MUTED[0], WHITE[1] if (is_on or hover_id == bid) else TEXT_MUTED[1], WHITE[2] if (is_on or hover_id == bid) else TEXT_MUTED[2], 0.94)
        if bid == "snip":
            # Crisp viewfinder corner brackets
            s_pad = 7.5 * scale
            cl = 4.0 * scale
            lx0, ly0, rx1, ry1 = bx + s_pad, by_b + s_pad, bx + b_sz - s_pad, by_b + b_sz - s_pad
            for vx, vy, dx, dy in ((lx0, ly0, 1, 1), (rx1, ly0, -1, 1), (lx0, ry1, 1, -1), (rx1, ry1, -1, -1)):
                ctx.move_to(vx + dx * cl, vy); ctx.line_to(vx, vy); ctx.line_to(vx, vy + dy * cl); ctx.stroke()
        else:
            # Minimalist chevron prompt glyph `>`
            ctx.move_to(bx + 10.0 * scale, cy - 4.0 * scale)
            ctx.line_to(bx + 14.5 * scale, cy)
            ctx.line_to(bx + 10.0 * scale, cy + 4.0 * scale)
            ctx.stroke()
            ctx.move_to(bx + 14.5 * scale, cy + 4.0 * scale)
            ctx.line_to(bx + 17.5 * scale, cy + 4.0 * scale)
            ctx.stroke()
        metrics.hit_rects[bid] = (bx, by_b, bx + b_sz, by_b + b_sz)
        right_edge = bx - 4.0 * scale
    right_edge -= 3.0 * scale

    # 4. Latency badge (e.g. "5ms") & optional background worker badge (e.g. "bg: Chrome")
    bg_lbl = str(state.get("bg_label") or "").strip()
    if bg_lbl and right_edge - cur_x > 135 * scale:
        _select_font(ctx, FONT_MONO, bold=False, size=9.2 * scale)
        bext = ctx.text_extents(bg_lbl)
        bw_pill = bext.x_advance + 12.0 * scale
        bh_pill = 19.0 * scale
        bx_p = right_edge - bw_pill
        by_p = cy - bh_pill * 0.5
        rounded_rect(ctx, bx_p, by_p, bw_pill, bh_pill, bh_pill * 0.5)
        ctx.set_source_rgba(SKY[0], SKY[1], SKY[2], 0.16)
        ctx.fill_preserve()
        ctx.set_source_rgba(SKY[0], SKY[1], SKY[2], 0.45)
        ctx.set_line_width(0.9 * scale)
        ctx.stroke()
        ctx.move_to(bx_p + 6.0 * scale, cy + bext.height * 0.5 - 0.5 * scale)
        ctx.set_source_rgba(SKY[0], SKY[1], SKY[2], 0.98)
        ctx.show_text(bg_lbl)
        right_edge = bx_p - 6.0 * scale

    lat = state.get("latency_ms")
    if isinstance(lat, (int, float)) and lat >= 0 and right_edge - cur_x > 110 * scale:
        lat_txt = f"{int(round(lat))}ms" if lat >= 1 else "<1ms"
        _select_font(ctx, FONT_MONO, bold=False, size=9.6 * scale)
        lext = ctx.text_extents(lat_txt)
        lw_pill = lext.x_advance + 10.0 * scale
        lh_pill = 19.0 * scale
        lx = right_edge - lw_pill
        ly = cy - lh_pill * 0.5
        rounded_rect(ctx, lx, ly, lw_pill, lh_pill, lh_pill * 0.5)
        ctx.set_source_rgba(1.0, 1.0, 1.0, 0.06)
        ctx.fill()
        ctx.move_to(lx + 5.0 * scale, cy + lext.height * 0.5 - 0.5 * scale)
        ctx.set_source_rgba(TEXT_DIM[0], TEXT_DIM[1], TEXT_DIM[2], 0.96)
        ctx.show_text(lat_txt)
        right_edge = lx - 8.0 * scale

    # 5. Status dot + live ticker text
    if right_edge - cur_x > 30 * scale:
        dot_r = 3.2 * scale
        ctx.arc(cur_x + dot_r, cy, dot_r, 0, math.tau)
        ctx.set_source_rgba(primary[0], primary[1], primary[2], 0.85 + 0.15 * pulse)
        ctx.fill()
        tx0 = cur_x + dot_r * 2 + 7.0 * scale

        raw_status = (
            "Stopped (Esc×2)"
            if stopped
            else (state.get("action_label") or state.get("status_text") or mode.upper())
        )
        _select_font(ctx, FONT_UI, bold=False, size=11.6 * scale)
        clipped = _truncate(ctx, str(raw_status), max(24.0, right_edge - tx0))
        ext = ctx.text_extents(clipped)
        ctx.move_to(tx0, cy + ext.height * 0.5 - 0.6 * scale)
        ctx.set_source_rgba(WHITE[0], WHITE[1], WHITE[2], 0.92)
        ctx.show_text(clipped)

    next_y = py + pill_h + 10.0 * scale

    # ---------------- Inline Quick-Command Bar (Phase 2) ----------------
    if command_open:
        ch_cmd = 40.0 * scale
        cw_cmd = pill_w * 0.94
        cx_cmd = px + (pill_w - cw_cmd) * 0.5
        _draw_shadow_rounded(ctx, cx_cmd, next_y, cw_cmd, ch_cmd, 20.0 * scale, spread=6.0 * scale, alpha=0.34)
        rounded_rect(ctx, cx_cmd, next_y, cw_cmd, ch_cmd, 20.0 * scale)
        ctx.set_source_rgba(CARD_BG[0], CARD_BG[1], CARD_BG[2], 0.96)
        ctx.fill_preserve()
        ctx.set_source_rgba(G_BLUE[0], G_BLUE[1], G_BLUE[2], 0.62)
        ctx.set_line_width(1.25 * scale)
        ctx.stroke()

        _select_font(ctx, FONT_UI, bold=False, size=12.0 * scale)
        placeholder = "Ask Antigravity Skydive… (Enter to send, Esc to close)"
        display_txt = command_text if command_text else placeholder
        text_col = WHITE if command_text else TEXT_DIM
        avail = cw_cmd - 92.0 * scale
        clipped_cmd = _truncate(ctx, display_txt, avail)
        # Keep right-hand tail visible when typing long prompt
        if command_text and ctx.text_extents(command_text).x_advance > avail:
            lo, hi = 0, len(command_text)
            best = command_text[-1:]
            while lo <= hi:
                mid = (lo + hi) // 2
                cand = "…" + command_text[mid:]
                if ctx.text_extents(cand).x_advance <= avail:
                    best = cand
                    hi = mid - 1
                else:
                    lo = mid + 1
            clipped_cmd = best
        ext_cmd = ctx.text_extents(clipped_cmd)
        cy_cmd = next_y + ch_cmd * 0.5
        ctx.move_to(cx_cmd + 16.0 * scale, cy_cmd - ext_cmd.y_bearing * 0.5 - ext_cmd.height * 0.05)
        ctx.set_source_rgba(text_col[0], text_col[1], text_col[2], 0.95)
        ctx.show_text(clipped_cmd)

        # Blinking caret
        if int(now * 2.2) % 2 == 0:
            caret_x = cx_cmd + 17.5 * scale + (ext_cmd.x_advance if command_text else 0.0)
            ctx.move_to(caret_x, cy_cmd - 7.5 * scale)
            ctx.line_to(caret_x, cy_cmd + 7.5 * scale)
            ctx.set_source_rgba(SKY[0], SKY[1], SKY[2], 0.92)
            ctx.set_line_width(1.5 * scale)
            ctx.stroke()

        # Send pill
        s_w, s_h = 56.0 * scale, 26.0 * scale
        sx_b = cx_cmd + cw_cmd - s_w - 8.0 * scale
        sy_b = cy_cmd - s_h * 0.5
        rounded_rect(ctx, sx_b, sy_b, s_w, s_h, s_h * 0.5)
        ctx.set_source_rgba(G_BLUE[0], G_BLUE[1], G_BLUE[2], 0.96 if hover_id == "command_send" else 0.85)
        ctx.fill()
        _select_font(ctx, FONT_UI, bold=True, size=10.6 * scale)
        slbl = "Send"
        sext = ctx.text_extents(slbl)
        ctx.move_to(sx_b + (s_w - sext.x_advance) * 0.5, cy_cmd - sext.y_bearing * 0.5 - sext.height * 0.05)
        ctx.set_source_rgba(WHITE[0], WHITE[1], WHITE[2], 0.99)
        ctx.show_text(slbl)
        metrics.hit_rects["command_send"] = (sx_b, sy_b, sx_b + s_w, sy_b + s_h)
        metrics.hit_rects["command_input"] = (cx_cmd, next_y, sx_b - 4.0 * scale, next_y + ch_cmd)
        next_y += ch_cmd + 10.0 * scale

    # ---------------- Inline Batch Step Progress Strip ----------------
    bp = state.get("batch_progress")
    if isinstance(bp, dict) and bp.get("total", 0) > 0:
        sh = 34.0 * scale
        sw_card = pill_w * 0.94
        sx = px + (pill_w - sw_card) * 0.5
        _draw_shadow_rounded(ctx, sx, next_y, sw_card, sh, 12.0 * scale, spread=5.0 * scale, alpha=0.26)
        rounded_rect(ctx, sx, next_y, sw_card, sh, 12.0 * scale)
        ctx.set_source_rgba(CARD_BG[0], CARD_BG[1], CARD_BG[2], 0.94)
        ctx.fill_preserve()
        ctx.set_source_rgba(1.0, 1.0, 1.0, 0.11)
        ctx.set_line_width(1.0 * scale)
        ctx.stroke()

        cur_step = int(bp.get("current", 0))
        tot_step = max(1, int(bp.get("total", 1)))
        lbl = f"{cur_step}/{tot_step} · {bp.get('label', 'Running')}"
        _select_font(ctx, FONT_UI, bold=False, size=10.8 * scale)
        clipped = _truncate(ctx, lbl, sw_card - 28.0 * scale)
        ctx.move_to(sx + 14.0 * scale, next_y + 18.0 * scale)
        ctx.set_source_rgba(WHITE[0], WHITE[1], WHITE[2], 0.93)
        ctx.show_text(clipped)

        # Glowing thin progress bar
        bar_x, bar_y, bar_w_full, bar_h = sx + 14.0 * scale, next_y + sh - 7.5 * scale, sw_card - 28.0 * scale, 3.0 * scale
        rounded_rect(ctx, bar_x, bar_y, bar_w_full, bar_h, bar_h * 0.5)
        ctx.set_source_rgba(1.0, 1.0, 1.0, 0.10)
        ctx.fill()
        fill_w = bar_w_full * max(0.04, min(1.0, cur_step / tot_step))
        rounded_rect(ctx, bar_x, bar_y, fill_w, bar_h, bar_h * 0.5)
        pg = cairo.LinearGradient(bar_x, bar_y, bar_x + fill_w, bar_y)
        pg.add_color_stop_rgba(0.0, primary[0], primary[1], primary[2], 1.0)
        pg.add_color_stop_rgba(1.0, secondary[0], secondary[1], secondary[2], 1.0)
        ctx.set_source(pg)
        ctx.fill()
        next_y += sh + 10.0 * scale

    # ---------------- Inline Action Approval Card (Skydive Safety Prompt) ----------------
    if confirm:
        cw = pill_w * 0.94
        ch = 98.0 * scale
        cx0 = px + (pill_w - cw) * 0.5
        _draw_shadow_rounded(ctx, cx0, next_y, cw, ch, 16.0 * scale, spread=6.0 * scale, alpha=0.34)
        rounded_rect(ctx, cx0, next_y, cw, ch, 16.0 * scale)
        ctx.set_source_rgba(CARD_BG[0], CARD_BG[1], CARD_BG[2], 0.96)
        ctx.fill_preserve()
        ctx.set_source_rgba(AMBER[0], AMBER[1], AMBER[2], 0.65)
        ctx.set_line_width(1.3 * scale)
        ctx.stroke()

        _select_font(ctx, FONT_UI, bold=True, size=12.0 * scale)
        ctx.move_to(cx0 + 16.0 * scale, next_y + 24.0 * scale)
        ctx.set_source_rgba(WHITE[0], WHITE[1], WHITE[2], 0.98)
        ctx.show_text(_truncate(ctx, str(confirm.get("title", "Confirm action")), cw - 32.0 * scale))

        _select_font(ctx, FONT_UI, bold=False, size=10.6 * scale)
        ctx.move_to(cx0 + 16.0 * scale, next_y + 44.0 * scale)
        ctx.set_source_rgba(TEXT_MUTED[0], TEXT_MUTED[1], TEXT_MUTED[2], 0.95)
        ctx.show_text(_truncate(ctx, str(confirm.get("detail", "")), cw - 32.0 * scale))

        # Action pills: [Esc] Deny  |  [Enter] Allow
        btn_h = 28.0 * scale
        by_btn = next_y + ch - btn_h - 11.0 * scale

        allow_w = 112.0 * scale
        allow_x = cx0 + cw - allow_w - 14.0 * scale
        rounded_rect(ctx, allow_x, by_btn, allow_w, btn_h, btn_h * 0.5)
        ctx.set_source_rgba(EMERALD_BRIGHT[0], EMERALD_BRIGHT[1], EMERALD_BRIGHT[2], 0.96 if hover_id == "confirm_allow" else 0.88)
        ctx.fill()
        _select_font(ctx, FONT_UI, bold=True, size=10.8 * scale)
        albl = "Allow (Enter)"
        aext = ctx.text_extents(albl)
        ctx.move_to(allow_x + (allow_w - aext.x_advance) * 0.5, by_btn + btn_h * 0.5 + aext.height * 0.5 - 0.8 * scale)
        ctx.set_source_rgba(WHITE[0], WHITE[1], WHITE[2], 0.99)
        ctx.show_text(albl)
        metrics.hit_rects["confirm_allow"] = (allow_x, by_btn, allow_x + allow_w, by_btn + btn_h)

        deny_w = 96.0 * scale
        deny_x = allow_x - deny_w - 8.0 * scale
        rounded_rect(ctx, deny_x, by_btn, deny_w, btn_h, btn_h * 0.5)
        ctx.set_source_rgba(1.0, 1.0, 1.0, 0.14 if hover_id == "confirm_deny" else 0.08)
        ctx.fill()
        dlbl = "Deny (Esc)"
        dext = ctx.text_extents(dlbl)
        ctx.move_to(deny_x + (deny_w - dext.x_advance) * 0.5, by_btn + btn_h * 0.5 + dext.height * 0.5 - 0.8 * scale)
        ctx.set_source_rgba(WHITE[0], WHITE[1], WHITE[2], 0.92)
        ctx.show_text(dlbl)
        metrics.hit_rects["confirm_deny"] = (deny_x, by_btn, deny_x + deny_w, by_btn + btn_h)

        # Countdown bar along bottom of confirm card
        deadline = float(confirm.get("deadline", now + 1))
        total_t = max(0.5, float(confirm.get("timeout_sec", 30.0)))
        frac = max(0.0, min(1.0, (deadline - now) / total_t))
        rounded_rect(ctx, cx0 + 14.0 * scale, next_y + ch - 4.5 * scale, (cw - 28.0 * scale) * frac, 2.2 * scale, 1.2 * scale)
        ctx.set_source_rgba(AMBER[0], AMBER[1], AMBER[2], 0.82)
        ctx.fill()

    return metrics

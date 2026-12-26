"""Lightweight Time-Machine session recorder & HTML replay exporter (Phase 4).

- 0% overhead when not recording (explicit opt-in session start/stop).
- Stores compact redacted thumbnails (480px JPEG, ~12-20 KB each) in a bounded ring
  under `logs/sessions/<session_id>/` — always passing through Phase 1 Privacy Shield!
- Exports a self-contained dark Antigravity-styled HTML replay timeline with
  embedded before/after frame comparisons, latency chips, and layer badges.
"""

from __future__ import annotations

import base64
import html
import json
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any

import cv2
import mss
import numpy as np

from src.privacy import redact_bgr_frame
from src.safety import LOGS_DIR, _redact

SESSIONS_DIR = LOGS_DIR / "sessions"
SESSIONS_DIR.mkdir(parents=True, exist_ok=True)


def _grab_thumb_jpeg(max_width: int = 480, quality: int = 62, monitor: int = 1) -> tuple[bytes, np.ndarray | None]:
    try:
        with mss.mss() as sct:
            idx = monitor if 0 <= monitor < len(sct.monitors) else 1
            mon = sct.monitors[idx]
            raw = sct.grab(mon)
            arr = np.frombuffer(raw.bgra, dtype=np.uint8).reshape((raw.height, raw.width, 4))[:, :, :3]
            arr, _ = redact_bgr_frame(arr, monitor_left=int(mon.get("left", 0)), monitor_top=int(mon.get("top", 0)))
            h, w = arr.shape[:2]
            if w > max_width:
                r = max_width / float(w)
                arr = cv2.resize(arr, (max_width, max(1, int(round(h * r)))), interpolation=cv2.INTER_AREA)
            ok, enc = cv2.imencode(".jpg", arr, [int(cv2.IMWRITE_JPEG_QUALITY), quality])
            return (enc.tobytes() if ok else b""), cv2.cvtColor(arr, cv2.COLOR_BGR2GRAY)
    except Exception:
        return b"", None


class SessionRecorder:
    def __init__(self, max_steps: int = 120) -> None:
        self._lock = threading.Lock()
        self.max_steps = max(10, int(max_steps))
        self.active = False
        self.session_id = ""
        self.session_name = ""
        self.session_dir: Path | None = None
        self.started_at = 0.0
        self._seq = 0
        self._steps: deque[dict[str, Any]] = deque(maxlen=self.max_steps)

    def start(self, name: str = "") -> dict[str, Any]:
        with self._lock:
            ts = time.strftime("%Y%m%d_%H%M%S")
            safe_slug = "".join(c if c.isalnum() or c in "-_" else "_" for c in (name or "session")).strip("_")[:32] or "session"
            self.session_id = f"{ts}_{safe_slug}"
            self.session_name = name or safe_slug
            self.session_dir = SESSIONS_DIR / self.session_id
            self.session_dir.mkdir(parents=True, exist_ok=True)
            self.started_at = time.time()
            self._seq = 0
            self._steps.clear()
            self.active = True
            return {
                "ok": True,
                "active": True,
                "session_id": self.session_id,
                "session_dir": str(self.session_dir),
            }

    def stop(self) -> dict[str, Any]:
        with self._lock:
            if not self.active:
                return {"ok": True, "active": False, "steps": len(self._steps)}
            self.active = False
            self._persist_index_locked()
            return {
                "ok": True,
                "active": False,
                "session_id": self.session_id,
                "steps": len(self._steps),
                "session_dir": str(self.session_dir) if self.session_dir else "",
            }

    def capture_before(self) -> tuple[bytes, np.ndarray | None]:
        if not self.active:
            return b"", None
        return _grab_thumb_jpeg()

    def record_step(
        self,
        tool: str,
        args: dict[str, Any],
        result: dict[str, Any] | str,
        before_data: tuple[bytes, np.ndarray | None] | None = None,
        after_data: tuple[bytes, np.ndarray | None] | None = None,
    ) -> dict[str, Any] | None:
        if not self.active or self.session_dir is None:
            return None
        with self._lock:
            self._seq += 1
            idx = self._seq
            sdir = self.session_dir
            before_file = ""
            after_file = ""
            diff_score = 0.0

            if before_data and before_data[0]:
                bp = sdir / f"step_{idx:03d}_before.jpg"
                try:
                    bp.write_bytes(before_data[0])
                    before_file = bp.name
                except OSError:
                    pass
            if after_data and after_data[0]:
                ap = sdir / f"step_{idx:03d}_after.jpg"
                try:
                    ap.write_bytes(after_data[0])
                    after_file = ap.name
                except OSError:
                    pass
            if (
                before_data and after_data
                and before_data[1] is not None and after_data[1] is not None
                and before_data[1].shape == after_data[1].shape
            ):
                diff_score = round(float(np.mean(cv2.absdiff(before_data[1], after_data[1]))), 2)

            res_dict = result if isinstance(result, dict) else {"raw": str(result)[:300]}
            entry = {
                "step": idx,
                "ts": time.time(),
                "tool": tool,
                "args": _redact(args),
                "ok": bool(res_dict.get("ok", True)),
                "layer": str(res_dict.get("layer", res_dict.get("transport", ""))),
                "latency_ms": res_dict.get("latency_ms", res_dict.get("total_ms")),
                "error": str(res_dict.get("error", ""))[:200] if not res_dict.get("ok", True) else "",
                "before": before_file,
                "after": after_file,
                "diff_score": diff_score,
            }
            self._steps.append(entry)
            self._persist_index_locked()
            return entry

    def _persist_index_locked(self) -> None:
        if self.session_dir is None:
            return
        idx_file = self.session_dir / "timeline.json"
        payload = {
            "session_id": self.session_id,
            "name": self.session_name,
            "started_at": self.started_at,
            "steps": list(self._steps),
        }
        try:
            tmp = idx_file.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
            tmp.replace(idx_file)
        except OSError:
            pass

    def get_timeline(self, limit: int = 30) -> dict[str, Any]:
        with self._lock:
            steps = list(self._steps)[-max(1, limit):]
            return {
                "ok": True,
                "active": self.active,
                "session_id": self.session_id,
                "session_name": self.session_name,
                "count": len(steps),
                "total": len(self._steps),
                "session_dir": str(self.session_dir) if self.session_dir else "",
                "steps": steps,
            }

    def export_html(self, out_path: str = "") -> dict[str, Any]:
        with self._lock:
            if not self.session_dir:
                return {"ok": False, "error": "No session has been recorded yet."}
            sdir = self.session_dir
            steps = list(self._steps)
            sid = self.session_id
            sname = self.session_name

        def _img_tag(filename: str, alt: str) -> str:
            if not filename:
                return '<div class="empty">no frame</div>'
            p = sdir / filename
            if not p.exists():
                return '<div class="empty">missing</div>'
            b64 = base64.b64encode(p.read_bytes()).decode("ascii")
            return f'<img alt="{html.escape(alt)}" src="data:image/jpeg;base64,{b64}"/>'

        cards = []
        for s in steps:
            badge_cls = "ok" if s.get("ok") else "err"
            lat = f"{s['latency_ms']} ms" if s.get("latency_ms") is not None else "—"
            layer = html.escape(str(s.get("layer") or "—"))
            args_s = html.escape(json.dumps(s.get("args", {}), ensure_ascii=False))
            cards.append(
                f"""<article class="card">
  <div class="meta">
    <span class="num">#{s['step']}</span>
    <span class="tool">{html.escape(s['tool'])}</span>
    <span class="pill {badge_cls}">{'OK' if s.get('ok') else 'ERR'}</span>
    <span class="pill muted">{layer}</span>
    <span class="pill muted">{lat}</span>
    <span class="pill muted">diff {s.get('diff_score', 0)}</span>
  </div>
  <pre class="args">{args_s}</pre>
  <div class="frames">
    <figure><figcaption>Before</figcaption>{_img_tag(s.get('before', ''), 'before')}</figure>
    <figure><figcaption>After</figcaption>{_img_tag(s.get('after', ''), 'after')}</figure>
  </div>
</article>"""
            )

        doc = f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"/>
<title>Antigravity Skydive · {html.escape(sname)}</title>
<style>
  :root {{ color-scheme: dark; }}
  body {{ margin:0; padding:28px; background:#0d0e12; color:#f8f9fa; font:14px/1.5 "Segoe UI Variable","Segoe UI",sans-serif; }}
  header {{ display:flex; align-items:center; justify-content:space-between; border-bottom:1px solid rgba(255,255,255,.1); padding-bottom:16px; margin-bottom:24px; }}
  h1 {{ margin:0; font-size:20px; letter-spacing:-0.02em; }}
  .sub {{ color:#9aa0a6; font-size:12px; }}
  .grid {{ display:grid; gap:16px; max-width:1100px; }}
  .card {{ background:#16181e; border:1px solid rgba(255,255,255,.09); border-radius:16px; padding:16px; }}
  .meta {{ display:flex; gap:8px; align-items:center; flex-wrap:wrap; margin-bottom:10px; }}
  .num {{ background:#4285f4; color:#fff; border-radius:999px; padding:2px 9px; font-weight:700; font-size:12px; }}
  .tool {{ font-weight:600; }}
  .pill {{ border-radius:999px; padding:2px 9px; font-size:11px; }}
  .ok {{ background:rgba(52,168,83,.2); color:#4ade80; }}
  .err {{ background:rgba(234,67,53,.2); color:#f87171; }}
  .muted {{ background:rgba(255,255,255,.07); color:#a3a8b2; font-family:"Cascadia Code",monospace; }}
  .args {{ background:#0f1116; border-radius:10px; padding:10px 12px; overflow-x:auto; font:12px "Cascadia Code",monospace; color:#cbd5e1; margin:0 0 12px; }}
  .frames {{ display:grid; grid-template-columns:1fr 1fr; gap:12px; }}
  figure {{ margin:0; }} figcaption {{ font-size:11px; color:#9aa0a6; margin-bottom:4px; }}
  img {{ width:100%; border-radius:10px; border:1px solid rgba(255,255,255,.08); display:block; }}
  .empty {{ height:120px; border-radius:10px; background:#0f1116; display:flex; align-items:center; justify-content:center; color:#6e7480; font-size:12px; }}
</style></head><body>
<header><div><h1>Antigravity Skydive · Time-Machine Replay</h1><div class="sub">{html.escape(sid)} — {len(steps)} recorded steps (Privacy Shield redacted)</div></div></header>
<main class="grid">{''.join(cards) if cards else '<p class="sub">No steps recorded.</p>'}</main>
</body></html>"""

        target = Path(out_path) if out_path else (sdir / "report.html")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(doc, encoding="utf-8")
        return {"ok": True, "path": str(target), "steps": len(steps), "bytes": target.stat().st_size}


_shared_recorder = SessionRecorder()


def get_recorder() -> SessionRecorder:
    return _shared_recorder

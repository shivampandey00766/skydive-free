"""Minimal obsidian-glass "Connect Coding Agents" window for non-technical users.

Zero external GUI dependencies (uses built-in tkinter). Provides:
- Live status indicators (Daemon, HUD overlay, cua-driver, safe SHOW/DO mode)
- Auto-detected coding agent checkboxes (Freebuff, Pi, Antigravity, Claude Code, etc.)
- One-click Connect / Disconnect (safe backup-and-merge, zero JSON editing)
- Tool profile toggle (Full vs Light for free/small models)
- One-click "Copy Prompt for Any Agent" for unknown terminal tools
- Plain-English "Test Connection" button
"""

from __future__ import annotations

import sys
import threading
import tkinter as tk
from pathlib import Path
from tkinter import messagebox

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.connectors import build_connect_prompt, connect_agent, detect_agents
from src.daemon import call_daemon_tool, daemon_request, ensure_daemon_running, is_daemon_alive
from src.paths import resolve_cua_driver_exe

BG = "#0B0E14"
CARD = "#141A24"
CARD_ALT = "#1A2230"
BORDER = "#253044"
TEXT = "#EAF0FA"
MUTED = "#95A4BC"
BLUE = "#5B9BFF"
BLUE_DARK = "#3B7CE6"
GREEN = "#34D399"
AMBER = "#FBBF24"
RED = "#F87171"


class ConnectSkydiveApp:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title("Skydive — Connect Coding Agents")
        self.root.geometry("690x640")
        self.root.minsize(640, 560)
        self.root.configure(bg=BG)

        self.agent_vars: dict[str, tk.BooleanVar] = {}
        self.status_labels: dict[str, tk.Label] = {}
        self.profile_var = tk.StringVar(value="full")
        self.feedback_var = tk.StringVar(value="Pick the coding agents you use and click Connect.")
        self.health_var = tk.StringVar(value="Checking Skydive status...")
        self.health_dot_color = AMBER

        self._build_ui()
        self.refresh_all()

    def _build_ui(self) -> None:
        outer = tk.Frame(self.root, bg=BG, padx=22, pady=18)
        outer.pack(fill="both", expand=True)

        # Header
        tk.Label(
            outer,
            text="Connect Skydive to Any Coding Agent",
            bg=BG,
            fg=TEXT,
            font=("Segoe UI", 16, "bold"),
            anchor="w",
        ).pack(fill="x")
        tk.Label(
            outer,
            text="No JSON editing needed. Every connected agent shares your STOP button, Privacy Shield, and SHOW/DO mode.",
            bg=BG,
            fg=MUTED,
            font=("Segoe UI", 9),
            anchor="w",
            wraplength=630,
            justify="left",
        ).pack(fill="x", pady=(3, 12))

        # Status Card
        status_card = tk.Frame(outer, bg=CARD, highlightbackground=BORDER, highlightthickness=1, padx=14, pady=10)
        status_card.pack(fill="x", pady=(0, 12))
        self.dot_lbl = tk.Label(status_card, text="●", bg=CARD, fg=AMBER, font=("Segoe UI", 12))
        self.dot_lbl.pack(side="left", padx=(0, 8))
        tk.Label(status_card, textvariable=self.health_var, bg=CARD, fg=TEXT, font=("Segoe UI", 9), anchor="w").pack(
            side="left", fill="x", expand=True
        )
        tk.Button(
            status_card,
            text="Start Skydive",
            command=self._on_start,
            bg=CARD_ALT,
            fg=TEXT,
            activebackground=BORDER,
            activeforeground=TEXT,
            relief="flat",
            padx=12,
            pady=5,
            font=("Segoe UI", 9, "bold"),
            cursor="hand2",
        ).pack(side="right", padx=(6, 0))
        tk.Button(
            status_card,
            text="Test",
            command=self._on_test,
            bg=CARD_ALT,
            fg=BLUE,
            activebackground=BORDER,
            activeforeground=BLUE,
            relief="flat",
            padx=10,
            pady=5,
            font=("Segoe UI", 9),
            cursor="hand2",
        ).pack(side="right")

        # Agents List Card
        list_header = tk.Frame(outer, bg=BG)
        list_header.pack(fill="x", pady=(2, 6))
        tk.Label(list_header, text="Coding Agents on This PC", bg=BG, fg=TEXT, font=("Segoe UI", 10, "bold")).pack(
            side="left"
        )
        tk.Button(
            list_header,
            text="Refresh",
            command=self.refresh_all,
            bg=BG,
            fg=MUTED,
            activebackground=BG,
            activeforeground=TEXT,
            relief="flat",
            font=("Segoe UI", 9),
            cursor="hand2",
        ).pack(side="right")

        self.agents_frame = tk.Frame(outer, bg=CARD, highlightbackground=BORDER, highlightthickness=1, padx=10, pady=6)
        self.agents_frame.pack(fill="both", expand=True, pady=(0, 10))

        # Tool profile row
        prof_row = tk.Frame(outer, bg=BG)
        prof_row.pack(fill="x", pady=(0, 10))
        tk.Label(prof_row, text="Tool pack:", bg=BG, fg=MUTED, font=("Segoe UI", 9)).pack(side="left", padx=(0, 8))
        tk.Radiobutton(
            prof_row,
            text="Full (all 61 tools)",
            variable=self.profile_var,
            value="full",
            bg=BG,
            fg=TEXT,
            selectcolor=CARD,
            activebackground=BG,
            activeforeground=TEXT,
            font=("Segoe UI", 9),
        ).pack(side="left", padx=(0, 14))
        tk.Radiobutton(
            prof_row,
            text="Light (16 core tools — best for free/small models)",
            variable=self.profile_var,
            value="core",
            bg=BG,
            fg=TEXT,
            selectcolor=CARD,
            activebackground=BG,
            activeforeground=TEXT,
            font=("Segoe UI", 9),
        ).pack(side="left")

        # Primary Action Buttons
        btn_row = tk.Frame(outer, bg=BG)
        btn_row.pack(fill="x", pady=(0, 8))
        tk.Button(
            btn_row,
            text="Connect Selected",
            command=self._on_connect,
            bg=BLUE,
            fg="#06101F",
            activebackground=BLUE_DARK,
            activeforeground="#06101F",
            relief="flat",
            padx=18,
            pady=9,
            font=("Segoe UI", 10, "bold"),
            cursor="hand2",
        ).pack(side="left")
        tk.Button(
            btn_row,
            text="Copy Prompt for Any Other Agent",
            command=self._on_copy_prompt,
            bg=CARD,
            fg=TEXT,
            activebackground=CARD_ALT,
            activeforeground=TEXT,
            highlightbackground=BORDER,
            highlightthickness=1,
            relief="flat",
            padx=14,
            pady=9,
            font=("Segoe UI", 9, "bold"),
            cursor="hand2",
        ).pack(side="left", padx=(10, 0))
        tk.Button(
            btn_row,
            text="Disconnect Selected",
            command=self._on_disconnect,
            bg=BG,
            fg=MUTED,
            activebackground=CARD,
            activeforeground=RED,
            relief="flat",
            padx=10,
            pady=9,
            font=("Segoe UI", 9),
            cursor="hand2",
        ).pack(side="right")

        # Feedback line
        tk.Label(
            outer,
            textvariable=self.feedback_var,
            bg=BG,
            fg=GREEN,
            font=("Segoe UI", 9),
            anchor="w",
            wraplength=630,
            justify="left",
        ).pack(fill="x", pady=(2, 0))

    def _populate_agents(self, agents: list[dict]) -> None:
        for child in self.agents_frame.winfo_children():
            child.destroy()
        self.agent_vars.clear()
        self.status_labels.clear()

        for idx, agent in enumerate(agents):
            row = tk.Frame(self.agents_frame, bg=CARD, pady=5, padx=4)
            row.pack(fill="x")
            if idx < len(agents) - 1:
                tk.Frame(self.agents_frame, bg=BORDER, height=1).pack(fill="x")

            var = tk.BooleanVar(value=bool(agent["installed"] and not agent["connected"]))
            self.agent_vars[agent["id"]] = var

            chk = tk.Checkbutton(
                row,
                variable=var,
                bg=CARD,
                activebackground=CARD,
                selectcolor=CARD_ALT,
                cursor="hand2",
            )
            chk.pack(side="left", padx=(0, 4))

            text_col = tk.Frame(row, bg=CARD)
            text_col.pack(side="left", fill="x", expand=True)

            title = agent["name"] + ("  [FREE]" if agent.get("free_tier") else "")
            tk.Label(text_col, text=title, bg=CARD, fg=TEXT, font=("Segoe UI", 9, "bold"), anchor="w").pack(fill="x")
            tk.Label(text_col, text=agent["description"], bg=CARD, fg=MUTED, font=("Segoe UI", 8), anchor="w").pack(fill="x")

            if agent["connected"]:
                badge_text, badge_fg = "✓ Connected", GREEN
            elif agent["installed"]:
                badge_text, badge_fg = "Ready", BLUE
            else:
                badge_text, badge_fg = "Not found", MUTED

            lbl = tk.Label(row, text=badge_text, bg=CARD, fg=badge_fg, font=("Segoe UI", 9, "bold"), width=12, anchor="e")
            lbl.pack(side="right")
            self.status_labels[agent["id"]] = lbl

    def refresh_all(self) -> None:
        agents = detect_agents()
        self._populate_agents(agents)
        threading.Thread(target=self._refresh_health_bg, daemon=True).start()

    def _refresh_health_bg(self) -> None:
        alive, info = is_daemon_alive(timeout=0.4)
        drv_ok = resolve_cua_driver_exe().exists()
        if alive and info:
            st = daemon_request("GET", "/api/status", auto_start=False)
            hud_ok = bool(st.get("hud_ipc_connected"))
            mode = str((st.get("state") or {}).get("mode", "show")).upper()
            text = f"Daemon ON · HUD {'ON' if hud_ok else 'OFF'} · Driver {'OK' if drv_ok else 'MISSING'} · Mode: {mode}"
            color = GREEN if (hud_ok and drv_ok) else AMBER
        else:
            text = f"Daemon offline (auto-starts when needed) · Driver {'OK' if drv_ok else 'MISSING'}"
            color = AMBER if drv_ok else RED
        self.root.after(0, lambda: self._set_health(text, color))

    def _set_health(self, text: str, color: str) -> None:
        self.health_var.set(text)
        self.dot_lbl.configure(fg=color)

    def _selected_ids(self) -> list[str]:
        return [aid for aid, var in self.agent_vars.items() if var.get()]

    def _on_start(self) -> None:
        self.feedback_var.set("Starting Skydive daemon and floating HUD...")

        def worker() -> None:
            d = ensure_daemon_running()
            if not d.get("ok"):
                self.root.after(0, lambda: self.feedback_var.set(f"Could not start daemon: {d.get('error')}"))
                return
            h = call_daemon_tool("skydive_start_overlay", {}, auto_start=False)
            msg = "Skydive is running and ready." if h.get("ok") else f"Daemon running; HUD warning: {h.get('error')}"
            self.root.after(0, lambda: (self.feedback_var.set(msg), self.refresh_all()))

        threading.Thread(target=worker, daemon=True).start()

    def _on_test(self) -> None:
        def worker() -> None:
            d = ensure_daemon_running()
            if not d.get("ok"):
                self.root.after(0, lambda: messagebox.showerror("Skydive Test", f"Daemon failed: {d.get('error')}"))
                return
            st = daemon_request("GET", "/api/status", auto_start=False)
            drv = "OK" if st.get("cua_driver_found") else "Missing"
            hud = "Connected" if st.get("hud_ipc_connected") else "Offline (click Start Skydive)"
            mode = str((st.get("state") or {}).get("mode", "show")).upper()
            total = (st.get("daemon") or {}).get("tools_total", 61)
            msg = (
                f"✓ Shared daemon: Running ({(st.get('daemon') or {}).get('url')})\n"
                f"✓ Tools available: {total}\n"
                f"• HUD overlay: {hud}\n"
                f"• Desktop driver: {drv}\n"
                f"• Safety mode: {mode}\n\n"
                "Any connected agent can now use Skydive safely."
            )
            self.root.after(0, lambda: (messagebox.showinfo("Skydive Test Passed", msg), self.refresh_all()))

        threading.Thread(target=worker, daemon=True).start()

    def _on_connect(self) -> None:
        ids = self._selected_ids()
        if not ids:
            self.feedback_var.set("Check at least one coding agent first.")
            return
        prof = self.profile_var.get()
        results = [connect_agent(aid, profile=prof, uninstall=False) for aid in ids]
        ok_names = [r.get("name", r["target"]) for r in results if r.get("ok")]
        bad = [f"{r.get('name', r['target'])}: {r.get('error')}" for r in results if not r.get("ok")]
        self.refresh_all()
        if bad:
            self.feedback_var.set("Some failed: " + "; ".join(bad))
            messagebox.showwarning("Connect Results", "\n".join(bad))
        else:
            self.feedback_var.set(
                f"Connected: {', '.join(ok_names)}. Backups were saved automatically—restart those agents to use Skydive."
            )

    def _on_disconnect(self) -> None:
        ids = self._selected_ids()
        if not ids:
            self.feedback_var.set("Check the agent(s) you want to disconnect first.")
            return
        results = [connect_agent(aid, uninstall=True) for aid in ids]
        ok_names = [r.get("name", r["target"]) for r in results if r.get("ok")]
        self.refresh_all()
        self.feedback_var.set(f"Disconnected: {', '.join(ok_names)}.")

    def _on_copy_prompt(self) -> None:
        prompt = build_connect_prompt()
        self.root.clipboard_clear()
        self.root.clipboard_append(prompt)
        self.root.update()
        self.feedback_var.set("Copied! Paste this one line into ANY coding agent terminal:\n" + prompt)


def main() -> None:
    root = tk.Tk()
    ConnectSkydiveApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()

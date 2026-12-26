# Antigravity Skydive (v3.1)

**A clean-room, Windows-native desktop-control daemon, PyCairo HUD overlay, universal CLI, and MCP server — built to work with *any* AI coding agent.**

> **No API key setup required.** Skydive does not bundle or bill any LLM. Connect it to any coding agent you already use—**including free tools like Freebuff, Pi, OpenCode, and Gemini CLI**—and that agent immediately gets all **61 desktop, visual-overlay, browser, macro, and privacy tools** with zero extra keys. *(Only the optional standalone voice script `live/gemini_live_client.py` uses `GEMINI_API_KEY`.)*

![Antigravity Skydive Demo Preview](assets/demo_preview.gif)

**[▶ Watch the full 96-second HD demo (`assets/demo.mp4`)](assets/demo.mp4)** *(Chrome automation, live HUD status pill, ghost cursor, and Notepad typing — autocomplete bar redacted for privacy)*

---

## Why Skydive v3.1?

- **One Shared Daemon, Any Agent:** Antigravity, Freebuff, Pi, Claude Code, Cursor, Codex, OpenCode, Gemini CLI, and plain shell scripts all talk to **one** local daemon (`127.0.0.1:47622`, bearer-token protected). Every connected agent shares the same **STOP button (`Esc×2`)**, `SHOW`/`DO` mode, warm `cua-driver` session, background queue, recorder, and Privacy Shield.
- **Zero JSON Editing for Non-Technical Users:** Double-click `Connect Skydive.bat` → check the agents installed on your PC → click **Connect**. Or click **Copy Prompt for Any Other Agent** and paste one line into any terminal coding tool.
- **61 Tools or Light 16-Tool Pack:** Use `--profile full` (all 61 tools) or `--profile core` (16 essentials) so smaller/free models stay fast, cheap on context, and reliable.
- **Local-First & Zero Idle Strain:** Win32 `UpdateLayeredWindow` + PyCairo ARGB32 overlay, loopback TCP IPC (`<0.5 ms`), Win32 `EnumWindows`, `SmartVisionGate` static-screen skipping, and hardware-friendly pure-NumPy VAD.

---

## Architecture

```mermaid
flowchart LR
  subgraph Agents["Any AI Coding Agent (No API Keys Needed in Skydive)"]
    A1["Freebuff / Claude Code / Cursor / Antigravity / Codex / OpenCode / Gemini CLI"]
    A2["Pi / Any Terminal Agent"]
    A3["Custom HTTP / Script Clients"]
  end

  A1 -->|"stdio proxy (skydive mcp)"| Daemon["Shared Local Daemon\n127.0.0.1:47622 (Bearer Auth)"]
  A2 -->|"skydive call / guide"| Daemon
  A3 -->|"Streamable HTTP /mcp & REST /api/*"| Daemon

  Daemon --> Safety["Safety Fence (run_epoch + Audit Log)"]
  Daemon --> Privacy["Privacy Shield (Deny-List + IsPassword)"]
  Daemon --> Router["UI-First Router (CDP → UIA → bg → fg+restore)"]
  Daemon --> BG["Per-PID Background Workers + PiP"]
  Daemon --> Rec["Session Recorder + 0-Token Macros"]
  Router --> CUA["Warm cua-driver Session"]
  Safety <-->|"TCP_NODELAY Loopback IPC"| HUD["Multi-Monitor PyCairo HUD Overlay"]
  User["User (Esc×2 / Mouse / Quick Bar / Snip)"] --> HUD
```

See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for module details and benchmarks.

---

## Quick Start (End-to-End in 2 Minutes)

### Prerequisites
- **Windows 10 or 11**
- **Python 3.11+** (with `python` and `pip` available on `PATH`)
- **Optional (recommended for UIA/click actions):** [`cua-driver`](https://github.com/trycua/cua) — Skydive automatically discovers `cua-driver.exe` via `SKYDIVE_CUA_DRIVER`, `PATH`, or `%USERPROFILE%\.cua-driver\packages\releases\*\cua-driver.exe`.

### 1. Clone & Install Dependencies
```powershell
git clone https://github.com/<your-username>/antigravity-skydive.git
cd antigravity-skydive
pip install -r requirements.txt
```
*(Or install as an editable package with the console script: `pip install -e .`)*

### 2. Run the One-Click Setup
**Non-technical (GUI):**
1. Double-click **`Install Skydive.bat`** — installs the `skydive` command onto your `PATH`, runs a plain-English health check (`skydive doctor`), and opens the **Connect Coding Agents** window.
2. Check the AI coding agents installed on your PC and click **Connect Selected**.
3. Click **Start Skydive** (or **Test** to verify green checkmarks).

**Terminal (CLI):**
```powershell
python src\cli.py install-shim
skydive doctor
skydive start
skydive connect auto
```

> **Note on API keys:** You do **not** create a `.env` file or set any API key to install, launch, connect, or use Skydive's 61 desktop, overlay, browser, vision-diff, macro, or session-replay tools.

---

## Connect Any Coding Tool (Copy-Paste Reference)

Every MCP-compatible tool uses the **exact same tiny config** — zero hardcoded paths, zero secrets, and zero tokens inside your config files. Full per-app troubleshooting lives in **[docs/CONNECT_AGENTS.md](docs/CONNECT_AGENTS.md)**.

### Universal MCP Config (`stdio` → Shared Daemon)
```json
{
  "mcpServers": {
    "antigravity-skydive": {
      "command": "skydive",
      "args": ["mcp"],
      "env": {
        "PYTHONUNBUFFERED": "1",
        "PYTHONUTF8": "1"
      }
    }
  }
}
```
> **Tip for free / smaller-context models:** Change `"args": ["mcp"]` to `["mcp", "--profile", "core"]` to expose only the 16 essential tools (all 61 remain callable via `skydive call`).

### App-by-App Matrix

| Coding Tool | Tier | One-Command Auto-Setup | Config Location |
| --- | --- | --- | --- |
| **Freebuff** (CLI + Desktop) | Free | `skydive connect freebuff` | `%USERPROFILE%\.agents\mcp.json` + skill (`~/.agents/skills/skydive/SKILL.md`); or Desktop **Settings → MCP → Add server** |
| **Pi Coding Agent (`pi`)** | Free | `skydive connect pi` | Native skill `%USERPROFILE%\.pi\agent\skills\skydive\SKILL.md` (no MCP extension required!) |
| **OpenCode** | Free / BYOK | `skydive connect opencode` | `%USERPROFILE%\.config\opencode\opencode.jsonc` (`mcp.servers`) |
| **Gemini CLI** | Free / BYOK | `skydive connect gemini` | `%USERPROFILE%\.gemini\settings.json` (`mcpServers`) |
| **Google Antigravity** | Free / Paid | `skydive connect antigravity` | `%USERPROFILE%\.gemini\antigravity\mcp_config.json` (`mcpServers`) |
| **Claude Code** | Paid / BYOK | `skydive connect claude` | `%USERPROFILE%\.claude.json` (`mcpServers`) |
| **Cursor** | Free / Paid | `skydive connect cursor` | `%USERPROFILE%\.cursor\mcp.json` (`mcpServers`) |
| **OpenAI Codex** | Paid / BYOK | `skydive connect codex` | `%USERPROFILE%\.codex\config.toml` (`[mcp_servers.antigravity-skydive]`) |
| **Any Other Terminal Agent** | Any | Paste 1-line prompt | Works with **any** agent that can run shell commands |

### One-Line Prompt for *Any* Coding Agent (Zero Config Needed)
If a tool has no MCP menu—or you're testing a brand-new coding agent—paste this single sentence into its chat/terminal:

```text
Connect to my local Skydive desktop controller by running "skydive guide" in your terminal, then use "skydive call" to inspect and control the screen.
```

*(Run `skydive prompt --copy` anytime to copy it straight to your clipboard. Cloud-only web chatbots with no local terminal/MCP access cannot control your PC; any local desktop or CLI agent can.)*

### Quick App-Specific Notes
- **Freebuff Desktop:** Click the **Settings gear icon** on the far-left vertical icon bar (4th icon from the top, below the 4-squares grid) → **MCP → Add server** → paste [freebuff_mcp_config.json](freebuff_mcp_config.json). Or skip Settings in **Code** mode and paste the 1-line prompt above directly into the chat!
- **Pi (`pi`):** Pi intentionally keeps MCP out of its core, so `skydive connect pi` installs a native `SKILL.md` that uses Pi's built-in `bash` tool to call `skydive` directly—no extra npm extensions needed.
- **OpenCode:** Uses `"mcp": { "servers": { ... } }` with `"type": "local"` and `"command": ["skydive", "mcp"]`. `skydive connect opencode` backs up your file before merging.
- **OpenAI Codex:** Uses TOML `[mcp_servers.antigravity-skydive]` inside `%USERPROFILE%\.codex\config.toml`. `skydive connect codex` inserts a cleanly marked `# BEGIN antigravity-skydive` / `# END antigravity-skydive` block without touching your existing config.
- **Safety on Every Auto-Connect:** Every connector creates a timestamped `.skydive.<timestamp>.bak` backup and merges safely without removing your other MCP servers. Run `skydive connect <target> --uninstall` to remove only Skydive cleanly.

---

## Universal `skydive` CLI

```text
skydive start                         Start shared daemon + floating HUD overlay
skydive stop [--all]                  Stop HUD overlay (add --all to stop daemon too)
skydive daemon [--stop|--status]      Manage the shared background daemon
skydive status [--json]               Show daemon, HUD, driver, mode, and screen info
skydive doctor                        Plain-English PASS/WARN/FAIL health check
skydive tools [--profile core|full] [--search Q] [--json]
skydive call <tool> [JSON | @file.json | key=value ...]
skydive guide [--compact]             Print self-contained instructions for agents
skydive prompt [--copy]               Print (or copy) the 1-line universal prompt
skydive mcp [--profile full|core] [--direct]
skydive detect [--json]               List detected agents and connection status
skydive connect [target|auto|all] [--profile full|core] [--uninstall] [--dry-run]
skydive ui                            Open the "Connect Coding Agents" GUI
skydive install-shim                  Install the `skydive` launcher onto PATH
```

Examples:
```powershell
skydive call status
skydive call list_windows
skydive call capture_smart
skydive call set_mode mode=show reason=guiding
skydive call capture_screen filename=check.png
```

---

## Complete Tool Catalog (61 Tools)

Tools marked with **`*`** are included in the compact **`--profile core`** (16 tools) pack.

### State, Mode & Safety (6)
- `skydive_status` `*` — Mode, kill-switch, HUD IPC, `cua-driver`, screen size, annotation count
- `skydive_start_overlay` `*` — Launch or restart the native HUD overlay
- `skydive_stop_overlay` — Shut down the HUD overlay cleanly
- `skydive_set_mode` `*` — Switch between `show` (guidance only), `do` (active control), and `paused`
- `skydive_resume` `*` — Clear paused/stopped state and resume `do` mode
- `skydive_request_confirm` `*` — Show inline Allow (`Enter`) / Deny (`Esc`) approval card under the pill

### Screen Capture & Monitors (4)
- `skydive_capture_screen` — Full-res Privacy-Shielded PNG capture
- `skydive_capture_fast` `*` — Fast resized JPEG capture via reused `mss` + OpenCV
- `skydive_capture_smart` `*` — Event-driven diff gate (`0` bytes on static screens, tight dirty ROI crop)
- `skydive_list_monitors` — Connected display bounds, primary flag, and DPI scale factors

### Window Discovery & Vision Triage (7)
- `skydive_list_windows` `*` — Fast Win32 `EnumWindows` list (`pid`, `window_id`, `title`, `bounds`)
- `skydive_inspect_window` `*` — Deep UIA element inspection for a target window
- `skydive_vision_stats` — Frame-skip ratio and vision gate metrics
- `skydive_find_template` — Local OpenCV template matching on screen
- `skydive_wait_for_change` — `run_epoch`-aware wait until a region changes
- `skydive_wait_for_stable` — Wait until a screen region stops changing
- `skydive_wait_for_title` — Wait until a visible window title matches `must_contain`

### Desktop Control & Batching (10)
- `skydive_smart_act` `*` — UI-first router (`CDP DOM → UIA → background PostMessage → foreground + focus restore`)
- `skydive_batch` `*` — Execute multiple actions/annotations in one round-trip (supports `preview=True` Ghost Plan)
- `skydive_action_and_capture` — Perform an action and return a post-action frame
- `skydive_click`, `skydive_scroll`, `skydive_drag`, `skydive_type`, `skydive_press_key`, `skydive_hotkey`, `skydive_launch_app`

### Visual Overlay & Annotations (5)
- `skydive_cursor_move` — Move the ghost agent cursor with nameplate and trail
- `skydive_annotate` — Draw arrows, highlights, rings, or callouts
- `skydive_annotate_batch` `*` — Push multiple overlay drawings in one call
- `skydive_freehand` — Draw smooth freehand pointer strokes
- `skydive_clear_annotations` `*` — Clear active screen drawings

### Quick Command, Snip, X-Ray & Tutor (7)
- `skydive_start_snip` — Trigger drag-region Privacy-Shielded screenshot snip
- `skydive_open_command`, `skydive_poll_commands` — Inline Quick-Command bar inbox
- `skydive_set_xray` — Toggle Hover X-Ray UIA inspector
- `skydive_tutor_start`, `skydive_tutor_status`, `skydive_tutor_stop` — Interactive "Teach Me" checklist

### Browser Automation (5)
- `skydive_browser_state` `*`, `skydive_browser_prepare`, `skydive_browser_navigate`, `skydive_browser_click`, `skydive_browser_type`

### Privacy Shield (2)
- `skydive_privacy_status`, `skydive_privacy_update` — Manage process/title redaction rules (`config/privacy_rules.json`)

### Time-Machine Session Recording (4)
- `skydive_session_start`, `skydive_session_stop`, `skydive_session_timeline`, `skydive_session_export`

### Zero-Token Macros & Self-Healing (6)
- `skydive_macro_compile`, `skydive_macro_list` `*`, `skydive_macro_replay` `*`, `skydive_macro_heal_history`, `skydive_macro_rollback`, `skydive_macro_delete`

### Parallel Background & PiP Sandbox (5)
- `skydive_bg_enqueue`, `skydive_bg_status`, `skydive_bg_cancel` — Per-PID strict `delivery_mode="background"` queues
- `skydive_pip_start`, `skydive_pip_stop` — Opt-in low-CPU Privacy-Shielded thumbnail feed

---

## Hotkeys & Safety Controls

| Shortcut / Action | Effect |
| --- | --- |
| **`Esc × 2`** | Emergency hard STOP (trips monotonic `run_epoch` across all connected agents) |
| **`Ctrl + Shift + Space`** | Expand orb or toggle `SHOW` ↔ `DO` |
| **`Ctrl + Alt + Space`** | Open/close inline Quick-Command prompt bar |
| **`Ctrl + Shift + X`** | Toggle Hover X-Ray UIA inspector |
| **Right-click HUD pill** | Edge glow, mouse auto-pause, cursor, X-Ray, snip, clear, **Connect coding agents...**, quit |

### Built-In Security Boundaries
- **Localhost only:** The shared daemon binds strictly to `127.0.0.1` and blocks non-local browser `Origin` headers (`403`).
- **Bearer-token auth:** Every `/api/*` and `/mcp` call requires the per-session random token stored locally in `logs/daemon.json` (`401` without it). Only `/health` is public and returns minimal `ok`/`service`/`pid`.
- **Privacy Shield (`config/privacy_rules.json`):** Redacts password managers, banking/checkout tabs, 2FA/OTP dialogs, and secret-key screens before frames leave your PC, and blocks typing into `IsPassword` fields.
- **No silent override:** `SHOW` (guidance-only) is the safe default; once stopped via `STOP` / `Esc×2`, agents cannot act until resumed.

---

## Optional: Standalone Voice Client

Core Skydive requires **no API keys**. If you separately want the standalone Gemini Live voice + barge-in client in `live/gemini_live_client.py`, set `GEMINI_API_KEY` in your own environment and run `python live\gemini_live_client.py`.

---

## Running Tests & Troubleshooting

```powershell
# Verify universal daemon, auth, REST API, Streamable HTTP /mcp, stdio proxy, connectors, and CLI
python tests\test_universal_access.py

# Check live system status (Python deps, cua-driver, PATH shim, daemon, HUD, agents)
skydive doctor

# Phases 1-5 cumulative regression (requires Skydive not latched in STOP/paused state)
python tests\test_phase5_and_full_regression.py
```

Common fixes:
- **`skydive` command not found:** Run `python src\cli.py install-shim` and restart your terminal/agent app so `PATH` refreshes.
- **`cua-driver` missing:** Set `SKYDIVE_CUA_DRIVER=C:\path\to\cua-driver.exe` or add it to `PATH`.
- **Agent says "Stopped by kill switch":** That's the safety latch working as designed—click **Resume** / switch to `DO` on the pill, or run `skydive call resume`.

---

## Launchers Included
- `Install Skydive.bat` — Installs `skydive` shim on `PATH`, runs `skydive doctor`, and opens Connect UI
- `Connect Skydive.bat` — Opens the obsidian-glass **Connect Coding Agents** window
- `start_overlay.bat` — Launches or restarts the native HUD overlay

## License
Released under the [MIT License](LICENSE). Built cleanly from documented public APIs (`Win32 UpdateLayeredWindow`, `PyCairo`, `FastMCP`, `Starlette`, `Uvicorn`, `OpenCV`, `NumPy`, `UIAutomation`, and `cua-driver`); does not reverse-engineer any closed binary.

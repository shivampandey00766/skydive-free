# Architecture Notes (v3.1 — Universal Agent Access)

## High-Level Architecture

```mermaid
flowchart LR
  User["User (Escx2 / Mouse / Quick Bar / Snip / Voice)"] --> HUD["overlay/hud.py + renderer.py (Multi-Monitor PyCairo)"]
  HUD <-->|"TCP_NODELAY Loopback IPC"| Safety["src/safety.py (run_epoch Fence + Async Audit)"]
  MCPAgents["MCP Agents (Freebuff, Antigravity, Claude Code, Cursor, Codex, OpenCode, Gemini CLI)"] --> Proxy["src/mcp_proxy.py (stdio <-> HTTP, core/full profiles)"]
  CLIAgents["Shell Agents (Pi, custom scripts, terminals)"] --> CLI["src/cli.py (`skydive` CLI on PATH)"]
  UI["src/connect_ui.py (Connect Agents GUI)"] --> Connectors["src/connectors.py (Safe Backup + Merge + Skills)"]
  Proxy --> Daemon["src/daemon.py (127.0.0.1:47622, Bearer Auth, /mcp + /api/*)"]
  CLI --> Daemon
  Daemon --> Server["src/mcp_server.py (61 FastMCP Tools, Off-Loop Execution)"]
  Server --> Router["src/router.py (CDP -> UIA -> bg -> fg+restore)"]
  Server --> BG["src/desktop_sandbox.py (Per-PID bg Workers + PiP)"]
  Server --> Rec["src/recorder.py + macro_compiler.py (0-Token Skills)"]
  Router --> Privacy["src/privacy.py (App Deny-List + IsPassword)"]
  Router --> Safety
  Router --> CUA["src/cua_client.py (Auto-Discovered Warm cua-driver MCP)"]
```

## Module Overview

| Module | Responsibility |
| --- | --- |
| `src/paths.py` | Portable discovery for `cua-driver`, Python/pythonw, Scripts dir, and `skydive` CLI |
| `src/daemon.py` | Single shared localhost daemon serving Streamable HTTP `/mcp`, REST `/api/*`, and `/health` |
| `src/mcp_proxy.py` | Thin `stdio` JSON-RPC bridge auto-starting the daemon and supporting `--profile core\|full` |
| `src/cli.py` | Universal `skydive` command (`start`, `stop`, `status`, `doctor`, `tools`, `call`, `guide`, `prompt`, `detect`, `connect`, `ui`, `install-shim`) |
| `src/connectors.py` | Auto-detection, timestamped backups, safe JSON/JSONC/TOML merging, and `SKILL.md` generation for 8 agents |
| `src/connect_ui.py` | Obsidian-glass `tkinter` GUI for non-technical one-click connecting and prompt copying |
| `src/mcp_server.py` | 61 FastMCP tools, `CORE_TOOL_NAMES` (16 tools), off-event-loop execution helper |
| `src/cua_client.py` | Persistent warm `cua-driver mcp` session with auto-discovered executable |
| `src/safety.py` | Monotonic `run_epoch` hard-stop fence, focus restore, IPC state bridge, async audit log |
| `src/privacy.py` | Process/title deny-list pixel redaction and UIA `IsPassword` typing guard |
| `src/router.py` | UI-first routing (`CDP DOM → UIA → background PostMessage → foreground + restore`) |
| `src/vision_diff.py` | Event-driven `SmartVisionGate` static-frame skipping and tight dirty-ROI cropping |
| `src/local_triage.py` | OpenCV template matching and `run_epoch`-aware wait loops |
| `src/recorder.py` | Opt-in redacted before/after session timeline and HTML replay export |
| `src/macro_compiler.py` | Parameterized `{{param}}` zero-token macro compiler, replay, and rollback |
| `src/self_heal.py` | Macro self-healing history and recovery |
| `src/desktop_sandbox.py` | Per-PID parallel background workers and low-CPU redacted PiP thumbnail capture |
| `src/monitors.py` | Per-monitor DPI-aware geometry enumeration |
| `src/xray.py` / `src/tutor.py` | Hover X-Ray UIA inspector and "Teach Me" step verifier |
| `src/voice_vad.py` / `live/gemini_live_client.py` | Optional adaptive NumPy VAD + barge-in client (uses `GEMINI_API_KEY` only if run directly) |
| `overlay/hud.py` / `overlay/renderer.py` | Native Win32 `UpdateLayeredWindow` + PyCairo ARGB32 floating pill and click-through canvas |

## Test Suites

- `tests/test_universal_access.py` — Paths, daemon bearer auth & origin guard, REST API (61/16), Streamable HTTP `/mcp`, stdio proxy profiles, isolated temp-home test for all 8 connectors, and live `skydive` CLI checks.
- `tests/test_phase1.py` .. `tests/test_phase5_and_full_regression.py` — Cumulative Phases 1–5 safety, UX, smart vision, macro, multi-monitor, and background sandbox suites.

"""Auto-detection & safe zero-friction connectors for coding agents.

Supports:
- Freebuff (`~/.agents/mcp.json` + `~/.agents/skills/skydive/SKILL.md`)
- Pi coding agent (`~/.pi/agent/skills/skydive/SKILL.md`, zero-dep CLI skill)
- Antigravity (`~/.gemini/antigravity/mcp_config.json`)
- Claude Code (`~/.claude.json`)
- Cursor (`~/.cursor/mcp.json`)
- Codex (`~/.codex/config.toml` with clean marker block)
- OpenCode (`~/.config/opencode/opencode.jsonc` / `opencode.json`)
- Gemini CLI (`~/.gemini/settings.json`)

Every modification creates a timestamped backup before writing and merges safely
without removing any existing user configuration or MCP servers.
"""

from __future__ import annotations

import json
import re
import shutil
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from src.paths import resolve_python_exe, resolve_skydive_cmd

SERVER_NAME = "antigravity-skydive"
TOML_BEGIN = "# BEGIN antigravity-skydive"
TOML_END = "# END antigravity-skydive"


def _home() -> Path:
    return Path.home()


def build_connect_prompt() -> str:
    """One-line universal prompt any non-technical user can paste into any agent."""
    cmd = resolve_skydive_cmd()
    return (
        f'Connect to my local Skydive desktop controller by running "{cmd} guide" '
        f'in your terminal, then use "{cmd} call" to inspect and control the screen.'
    )


def build_agent_guide(compact: bool = False) -> str:
    """Self-contained instructions for any coding agent (MCP or terminal-only)."""
    cmd = resolve_skydive_cmd()
    if compact:
        return (
            "Skydive local desktop controller is ready.\n"
            f"- Check status: `{cmd} status`\n"
            f"- List tools: `{cmd} tools` (or `{cmd} tools --search click`)\n"
            f"- Call any tool: `{cmd} call <tool_name> '{{\"key\":\"value\"}}'`\n"
            f"  (Example: `{cmd} call list_windows`, `{cmd} call capture_smart`)\n"
            "- Safety: Respect SHOW/DO/PAUSED mode. If paused or stopped, ask before calling `resume`.\n"
            "- Always start with `status` or `capture_smart` / `list_windows` before acting.\n"
        )
    return f"""# Skydive Desktop Controller — Agent Guide

You are connected to **Antigravity Skydive**, a local Windows desktop-control, screen-capture, visual-overlay, browser, macro, and privacy-shield suite running on this machine.

All coding agents share ONE local Skydive daemon, so safety state, kill-switch (`Esc×2` / STOP button), privacy rules, HUD overlay, and `cua-driver` stay unified.

## Quick Commands (Terminal / Shell)
- Check live status & mode:
  `{cmd} status`
- Start daemon + floating HUD overlay:
  `{cmd} start`
- Discover all 61 tools (or filter by keyword / compact core set):
  `{cmd} tools`
  `{cmd} tools --profile core`
  `{cmd} tools --search window`
- Call ANY tool (with or without `skydive_` prefix):
  `{cmd} call status`
  `{cmd} call list_windows`
  `{cmd} call capture_smart`
  `{cmd} call set_mode '{{"mode":"show","reason":"guiding user"}}'`
  `{cmd} call annotate_batch '{{"items":[...]}}'`
  `{cmd} call smart_act '{{"action":"click","x":500,"y":300}}'`
- Pass parameters as `key=value` if quoting JSON is awkward in PowerShell:
  `{cmd} call set_mode mode=show reason=guide`
  `{cmd} call capture_screen filename=check.png`

## Autonomous Operator Loop (NEVER Get Stuck!)
1. Call `{cmd} status` first. Check `state.mode` (`show`, `do`, or `paused`) and `state.stopped`.
2. Plan multi-step goals as a short checklist and finish EVERY step until verified on screen.
3. **Solve routine obstacles yourself WITHOUT asking the user** — Chrome/Edge profile pickers (`Who's using Chrome?`), "Restore pages?" popups, cookie banners, tooltips, unfocused windows, or file dialogs. Inspect with `capture_smart` / `list_windows`, act to clear the blocker, verify `title_changed` / `screen_changed`, and immediately continue the main goal.
4. **Never trust `ok: true` blindly.** Always inspect `screen_changed`, `title_changed`, `obstacle`, and `next_hint` (or capture a fresh frame). If nothing changed, STOP repeating the same call and switch strategy (`inspect_window` UIA → foreground click → hotkey → launch/focus → fresh screenshot).
5. Only pause to ask the user for passwords, payments, destructive deletes, or if the user hit `STOP` / `Esc×2`.
6. Use `{cmd} call launch_app name=chrome` (resolves common aliases fast without hanging) and pass `pid` whenever known (Skydive auto-resolves `window_id` and foreground `pid`).

## Common Tools
- State & HUD: `skydive_status`, `skydive_start_overlay`, `skydive_set_mode`, `skydive_resume`, `skydive_request_confirm`
- Vision & Windows: `skydive_capture_smart`, `skydive_capture_fast`, `skydive_capture_screen`, `skydive_list_windows`, `skydive_inspect_window`, `skydive_list_monitors`
- Actions: `skydive_smart_act`, `skydive_batch`, `skydive_action_and_capture`, `skydive_click`, `skydive_type`, `skydive_hotkey`, `skydive_scroll`, `skydive_drag`, `skydive_launch_app`
- Overlay guidance: `skydive_annotate`, `skydive_annotate_batch`, `skydive_cursor_move`, `skydive_freehand`, `skydive_clear_annotations`
- Browser: `skydive_browser_state`, `skydive_browser_prepare`, `skydive_browser_navigate`, `skydive_browser_click`, `skydive_browser_type`
- Macros & Replay: `skydive_macro_list`, `skydive_macro_compile`, `skydive_macro_replay`, `skydive_session_start`, `skydive_session_stop`, `skydive_session_export`
"""


def build_skill_markdown() -> str:
    """SKILL.md compatible with Freebuff (.agents/skills) and Pi (.pi/agent/skills)."""
    return (
        "---\n"
        "name: skydive\n"
        "description: Control and inspect the user's Windows desktop, visual HUD overlay, windows, browser, and macros via the local Skydive daemon (`skydive` CLI).\n"
        "---\n\n"
        + build_agent_guide(compact=False)
    )


def _strip_jsonc_comments(text: str) -> str:
    """Remove // and /* */ comments and trailing commas outside JSON strings."""
    out: list[str] = []
    i = 0
    n = len(text)
    in_str = False
    while i < n:
        ch = text[i]
        if in_str:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(text[i + 1])
                i += 2
                continue
            if ch == '"':
                in_str = False
            i += 1
            continue
        if ch == '"':
            in_str = True
            out.append(ch)
            i += 1
            continue
        if ch == "/" and i + 1 < n and text[i + 1] == "/":
            i += 2
            while i < n and text[i] != "\n":
                i += 1
            continue
        if ch == "/" and i + 1 < n and text[i + 1] == "*":
            i += 2
            while i + 1 < n and not (text[i] == "*" and text[i + 1] == "/"):
                i += 1
            i += 2
            continue
        out.append(ch)
        i += 1
    cleaned = "".join(out)
    return re.sub(r",\s*([}\]])", r"\1", cleaned)


def _backup_file(path: Path) -> Path | None:
    if not path.exists():
        return None
    stamp = time.strftime("%Y%m%d_%H%M%S")
    backup = path.with_name(f"{path.name}.skydive.{stamp}.bak")
    shutil.copy2(path, backup)
    return backup


def _read_json_obj(path: Path, jsonc: bool = False) -> dict[str, Any]:
    if not path.exists():
        return {}
    raw = path.read_text(encoding="utf-8")
    if not raw.strip():
        return {}
    parsed = json.loads(_strip_jsonc_comments(raw) if jsonc else raw)
    if not isinstance(parsed, dict):
        raise ValueError(f"{path} does not contain a top-level JSON object.")
    return parsed


def _write_json_atomic(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def _mcp_args(profile: str = "full") -> list[str]:
    args = ["mcp"]
    if profile == "core":
        args.extend(["--profile", "core"])
    return args


def _mcp_entry_standard(profile: str = "full") -> dict[str, Any]:
    cmd = resolve_skydive_cmd()
    if cmd == "skydive":
        return {
            "command": "skydive",
            "args": _mcp_args(profile),
            "env": {"PYTHONUNBUFFERED": "1", "PYTHONUTF8": "1"},
        }
    py = str(resolve_python_exe())
    from src.paths import PROJECT_ROOT

    return {
        "command": py,
        "args": [str(PROJECT_ROOT / "src" / "cli.py"), *_mcp_args(profile)],
        "env": {"PYTHONUNBUFFERED": "1", "PYTHONUTF8": "1"},
    }


def _mcp_entry_opencode(profile: str = "full") -> dict[str, Any]:
    cmd = resolve_skydive_cmd()
    if cmd == "skydive":
        full_cmd = ["skydive", *_mcp_args(profile)]
    else:
        from src.paths import PROJECT_ROOT

        full_cmd = [str(resolve_python_exe()), str(PROJECT_ROOT / "src" / "cli.py"), *_mcp_args(profile)]
    return {"type": "local", "command": full_cmd, "disabled": False}


@dataclass(frozen=True)
class AgentTarget:
    id: str
    name: str
    kind: str  # "mcp-json" | "opencode" | "codex-toml" | "skill"
    description: str
    free_tier: bool = False


TARGETS: tuple[AgentTarget, ...] = (
    AgentTarget("freebuff", "Freebuff", "mcp-json", "Connects via ~/.agents/mcp.json + Skydive skill", free_tier=True),
    AgentTarget("pi", "Pi Coding Agent", "skill", "Connects via native ~/.pi/agent/skills/skydive (no MCP needed)", free_tier=True),
    AgentTarget("antigravity", "Google Antigravity", "mcp-json", "Connects via ~/.gemini/antigravity/mcp_config.json"),
    AgentTarget("claude", "Claude Code", "mcp-json", "Connects via ~/.claude.json (user MCP server)"),
    AgentTarget("cursor", "Cursor", "mcp-json", "Connects via ~/.cursor/mcp.json"),
    AgentTarget("codex", "OpenAI Codex", "codex-toml", "Connects via ~/.codex/config.toml"),
    AgentTarget("opencode", "OpenCode", "opencode", "Connects via ~/.config/opencode/opencode.jsonc", free_tier=True),
    AgentTarget("gemini", "Gemini CLI", "mcp-json", "Connects via ~/.gemini/settings.json", free_tier=True),
)

TARGET_MAP: dict[str, AgentTarget] = {t.id: t for t in TARGETS}


def _config_path(target_id: str) -> Path:
    h = _home()
    if target_id == "freebuff":
        return h / ".agents" / "mcp.json"
    if target_id == "pi":
        return h / ".pi" / "agent" / "skills" / "skydive" / "SKILL.md"
    if target_id == "antigravity":
        return h / ".gemini" / "antigravity" / "mcp_config.json"
    if target_id == "claude":
        return h / ".claude.json"
    if target_id == "cursor":
        return h / ".cursor" / "mcp.json"
    if target_id == "codex":
        return h / ".codex" / "config.toml"
    if target_id == "opencode":
        jsonc = h / ".config" / "opencode" / "opencode.jsonc"
        plain = h / ".config" / "opencode" / "opencode.json"
        return jsonc if jsonc.exists() or not plain.exists() else plain
    if target_id == "gemini":
        return h / ".gemini" / "settings.json"
    raise KeyError(f"Unknown target: {target_id}")


def _is_installed(target_id: str) -> bool:
    h = _home()
    if target_id == "freebuff":
        return bool(shutil.which("freebuff")) or (h / ".config" / "freebuff").exists()
    if target_id == "pi":
        return bool(shutil.which("pi")) or (h / ".pi").exists()
    if target_id == "antigravity":
        return (h / ".gemini" / "antigravity").exists()
    if target_id == "claude":
        return bool(shutil.which("claude")) or (h / ".claude").exists() or (h / ".claude.json").exists()
    if target_id == "cursor":
        return bool(shutil.which("cursor")) or (h / ".cursor").exists()
    if target_id == "codex":
        return bool(shutil.which("codex")) or (h / ".codex").exists()
    if target_id == "opencode":
        return bool(shutil.which("opencode")) or (h / ".config" / "opencode").exists()
    if target_id == "gemini":
        return bool(shutil.which("gemini")) or (h / ".gemini" / "settings.json").exists()
    return False


def _is_connected(target_id: str) -> bool:
    p = _config_path(target_id)
    if not p.exists():
        return False
    try:
        if target_id == "pi":
            return "skydive" in p.read_text(encoding="utf-8").lower()
        if target_id == "codex":
            txt = p.read_text(encoding="utf-8")
            return f"[mcp_servers.{SERVER_NAME}]" in txt
        if target_id == "opencode":
            data = _read_json_obj(p, jsonc=True)
            servers = (data.get("mcp") or {}).get("servers") or {}
            return SERVER_NAME in servers
        data = _read_json_obj(p)
        servers = data.get("mcpServers") or {}
        return SERVER_NAME in servers
    except Exception:
        return False


def detect_agents() -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    for t in TARGETS:
        cfg = _config_path(t.id)
        results.append(
            {
                "id": t.id,
                "name": t.name,
                "kind": t.kind,
                "description": t.description,
                "free_tier": t.free_tier,
                "installed": _is_installed(t.id),
                "connected": _is_connected(t.id),
                "config_path": str(cfg),
            }
        )
    return results


def _write_freebuff_skill(dry_run: bool = False) -> Path:
    skill_path = _home() / ".agents" / "skills" / "skydive" / "SKILL.md"
    if not dry_run:
        skill_path.parent.mkdir(parents=True, exist_ok=True)
        skill_path.write_text(build_skill_markdown(), encoding="utf-8")
    return skill_path


def _connect_codex_toml(path: Path, profile: str, uninstall: bool, dry_run: bool) -> dict[str, Any]:
    existing = path.read_text(encoding="utf-8") if path.exists() else ""
    # Strip any prior managed block cleanly
    block_re = re.compile(
        rf"\r?\n?{re.escape(TOML_BEGIN)}.*?{re.escape(TOML_END)}\r?\n?", re.S
    )
    cleaned = block_re.sub("\n", existing).rstrip()

    if uninstall:
        # Also remove an unmanaged [mcp_servers.antigravity-skydive] section if present
        unmanaged_re = re.compile(
            rf"\r?\n?\[mcp_servers\.{re.escape(SERVER_NAME)}\](?:\r?\n(?!\[).*)*", re.S
        )
        cleaned = unmanaged_re.sub("", cleaned).rstrip()
        if not dry_run and path.exists():
            _backup_file(path)
            path.write_text(cleaned + ("\n" if cleaned else ""), encoding="utf-8")
        return {"ok": True, "action": "disconnected", "path": str(path)}

    # Check if user already has an unmanaged entry
    if f"[mcp_servers.{SERVER_NAME}]" in cleaned:
        return {
            "ok": True,
            "action": "already_connected",
            "path": str(path),
            "note": "Existing unmanaged entry preserved.",
        }

    entry = _mcp_entry_standard(profile)
    args_toml = ", ".join(json.dumps(a) for a in entry["args"])
    cmd_toml = json.dumps(entry["command"])
    block = (
        f"{TOML_BEGIN}\n"
        f"[mcp_servers.{SERVER_NAME}]\n"
        f"command = {cmd_toml}\n"
        f"args = [{args_toml}]\n"
        f"{TOML_END}\n"
    )
    new_text = (cleaned + "\n\n" + block) if cleaned else block
    if not dry_run:
        path.parent.mkdir(parents=True, exist_ok=True)
        _backup_file(path)
        path.write_text(new_text, encoding="utf-8")
    return {"ok": True, "action": "connected", "path": str(path)}


def connect_agent(
    target_id: str,
    profile: str = "full",
    uninstall: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Safely connect (or disconnect) a single supported coding agent."""
    if target_id not in TARGET_MAP:
        return {
            "ok": False,
            "target": target_id,
            "error": f"Unknown target {target_id!r}. Supported: {', '.join(TARGET_MAP)}",
        }
    target = TARGET_MAP[target_id]
    path = _config_path(target_id)

    try:
        if target.kind == "skill":
            if uninstall:
                if not dry_run and path.exists():
                    path.unlink(missing_ok=True)
                return {"ok": True, "target": target_id, "name": target.name, "action": "disconnected", "path": str(path)}
            if not dry_run:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(build_skill_markdown(), encoding="utf-8")
            return {
                "ok": True,
                "target": target_id,
                "name": target.name,
                "action": "connected",
                "path": str(path),
                "note": "Restart Pi (or start a new session) and ask it to use the skydive skill.",
            }

        if target.kind == "codex-toml":
            res = _connect_codex_toml(path, profile=profile, uninstall=uninstall, dry_run=dry_run)
            return {"target": target_id, "name": target.name, **res}

        if target.kind == "opencode":
            data = _read_json_obj(path, jsonc=True)
            had_comments = path.exists() and ("//" in path.read_text(encoding="utf-8") or "/*" in path.read_text(encoding="utf-8"))
            mcp_obj = data.setdefault("mcp", {})
            if not isinstance(mcp_obj, dict):
                return {"ok": False, "target": target_id, "error": f"Unexpected 'mcp' shape in {path}"}
            servers = mcp_obj.setdefault("servers", {})
            if uninstall:
                servers.pop(SERVER_NAME, None)
                action = "disconnected"
            else:
                servers[SERVER_NAME] = _mcp_entry_opencode(profile)
                action = "connected"
            if not dry_run:
                backup = _backup_file(path)
                _write_json_atomic(path, data)
            else:
                backup = None
            return {
                "ok": True,
                "target": target_id,
                "name": target.name,
                "action": action,
                "path": str(path),
                "backup": str(backup) if backup else None,
                "note": "Comments normalized to JSON; backup saved." if had_comments and backup else "",
            }

        # Standard mcpServers JSON (Freebuff, Antigravity, Claude Code, Cursor, Gemini CLI)
        data = _read_json_obj(path, jsonc=False)
        servers = data.setdefault("mcpServers", {})
        if not isinstance(servers, dict):
            return {"ok": False, "target": target_id, "error": f"Unexpected 'mcpServers' shape in {path}"}
        if uninstall:
            servers.pop(SERVER_NAME, None)
            action = "disconnected"
            extra_skill = _home() / ".agents" / "skills" / "skydive" / "SKILL.md"
            if target_id == "freebuff" and not dry_run and extra_skill.exists():
                extra_skill.unlink(missing_ok=True)
        else:
            servers[SERVER_NAME] = _mcp_entry_standard(profile)
            action = "connected"
            if target_id == "freebuff":
                _write_freebuff_skill(dry_run=dry_run)
        if not dry_run:
            backup = _backup_file(path)
            _write_json_atomic(path, data)
        else:
            backup = None
        note = "Restart the agent app/CLI so it picks up Skydive."
        if target_id == "freebuff":
            note = "Freebuff CLI picks up ~/.agents/mcp.json + skill automatically. In Freebuff Desktop, paste the same entry under Settings → MCP."
        return {
            "ok": True,
            "target": target_id,
            "name": target.name,
            "action": action,
            "path": str(path),
            "backup": str(backup) if backup else None,
            "note": note if not uninstall else "",
        }
    except Exception as exc:
        return {"ok": False, "target": target_id, "name": target.name, "error": str(exc), "path": str(path)}

"""Universal `skydive` CLI — drive & connect Antigravity Skydive from any terminal or agent.

Commands:
  skydive start                 Start shared daemon + floating HUD overlay
  skydive stop [--all]          Stop HUD overlay (or daemon + HUD with --all)
  skydive daemon [--stop|--status]  Manage the shared local daemon
  skydive status                Show unified status (daemon, HUD, driver, mode, screen)
  skydive doctor                Plain-English health check with PASS/WARN/FAIL
  skydive tools [--search Q] [--profile core|full] [--json]
  skydive call <tool> [JSON | @file.json | key=value ...]
  skydive guide [--compact]     Print agent-ready usage instructions
  skydive prompt [--copy]       Print (or copy) one-line prompt for any coding agent
  skydive mcp [--profile full|core] [--direct]
  skydive detect                List detected coding agents & connection status
  skydive connect [target|auto|all] [--profile full|core] [--uninstall] [--dry-run]
  skydive ui                    Open the minimal "Connect Coding Agents" window
  skydive install-shim          Install `skydive.cmd` onto PATH
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.connectors import (
    TARGET_MAP,
    build_agent_guide,
    build_connect_prompt,
    connect_agent,
    detect_agents,
)
from src.daemon import (
    call_daemon_tool,
    daemon_request,
    ensure_daemon_running,
    is_daemon_alive,
    stop_daemon,
)
from src.paths import (
    resolve_cua_driver_exe,
    resolve_python_exe,
    resolve_pythonw_exe,
    resolve_scripts_dir,
)


def _coerce_value(raw: str) -> Any:
    low = raw.lower()
    if low == "true":
        return True
    if low == "false":
        return False
    if low in ("null", "none"):
        return None
    try:
        if raw.startswith("{") or raw.startswith("["):
            return json.loads(raw)
        if "." in raw:
            return float(raw)
        return int(raw)
    except (ValueError, json.JSONDecodeError):
        return raw


def _parse_call_args(tokens: list[str]) -> dict[str, Any]:
    if not tokens:
        return {}
    if len(tokens) == 1:
        t = tokens[0].strip()
        if t.startswith("@"):
            data = json.loads(Path(t[1:]).read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise ValueError("JSON file must contain an object.")
            return data
        if t.startswith("{"):
            data = json.loads(t)
            if not isinstance(data, dict):
                raise ValueError("Tool arguments must be a JSON object.")
            return data
    out: dict[str, Any] = {}
    for tok in tokens:
        if "=" not in tok:
            raise ValueError(f"Expected JSON object or key=value pair, got: {tok!r}")
        k, v = tok.split("=", 1)
        out[k.strip()] = _coerce_value(v)
    return out


def _copy_to_clipboard(text: str) -> bool:
    if os.name == "nt":
        try:
            subprocess.run(["clip"], input=text, text=True, check=True)
            return True
        except Exception:
            pass
    try:
        import tkinter as tk

        r = tk.Tk()
        r.withdraw()
        r.clipboard_clear()
        r.clipboard_append(text)
        r.update()
        r.destroy()
        return True
    except Exception:
        return False


def install_shim() -> dict[str, Any]:
    """Install a lightweight `skydive.cmd` launcher into Python's Scripts dir (on PATH)."""
    scripts = resolve_scripts_dir()
    scripts.mkdir(parents=True, exist_ok=True)
    py = resolve_python_exe()
    cli = ROOT / "src" / "cli.py"

    if os.name == "nt":
        shim = scripts / "skydive.cmd"
        content = f'@echo off\r\n"{py}" "{cli}" %*\r\n'
        shim.write_text(content, encoding="utf-8")
    else:
        shim = scripts / "skydive"
        content = f'#!/usr/bin/env sh\nexec "{py}" "{cli}" "$@"\n'
        shim.write_text(content, encoding="utf-8")
        shim.chmod(0o755)
    return {"ok": True, "shim": str(shim), "on_path": str(scripts).lower() in os.environ.get("PATH", "").lower()}


def _cmd_start() -> int:
    d_res = ensure_daemon_running()
    if not d_res.get("ok"):
        print(json.dumps(d_res, indent=2))
        return 1
    hud_res = call_daemon_tool("skydive_start_overlay", {}, auto_start=False)
    print(json.dumps({"ok": bool(hud_res.get("ok")), "daemon": d_res.get("already_running") and "running" or "started", "hud": hud_res}, indent=2))
    return 0 if hud_res.get("ok") else 1


def _cmd_stop(stop_all: bool) -> int:
    out: dict[str, Any] = {}
    alive, _ = is_daemon_alive()
    if alive:
        out["hud"] = call_daemon_tool("skydive_stop_overlay", {}, auto_start=False)
        if stop_all:
            out["daemon"] = stop_daemon()
    else:
        out["daemon"] = {"ok": True, "already_stopped": True}
    print(json.dumps(out, indent=2))
    return 0


def _cmd_status(as_json: bool) -> int:
    alive, info = is_daemon_alive()
    if not alive:
        if as_json:
            print(json.dumps({"daemon_alive": False, "hint": "Run `skydive start`."}, indent=2))
        else:
            print("Skydive daemon: OFFLINE  (run `skydive start` to launch)")
        return 0
    data = daemon_request("GET", "/api/status", auto_start=False)
    if as_json:
        print(json.dumps(data, indent=2))
        return 0
    st = data.get("state") or {}
    dm = data.get("daemon") or {}
    print(f"Daemon : ONLINE  ({dm.get('url')}  pid={dm.get('pid')}  tools={dm.get('tools_total')} total / {dm.get('tools_core')} core)")
    print(f"HUD    : {'CONNECTED' if data.get('hud_ipc_connected') else 'OFFLINE'}")
    print(f"Mode   : {str(st.get('mode', '?')).upper()}  stopped={st.get('stopped')}  reason={st.get('reason') or '-'}")
    print(f"Driver : {'FOUND' if data.get('cua_driver_found') else 'MISSING'}  warm={data.get('cua_driver_warm')}  ({data.get('cua_driver_path')})")
    sc = data.get("screen") or {}
    print(f"Screen : {sc.get('width')}x{sc.get('height')}  annotations={data.get('active_annotations', 0)}")
    return 0


def _cmd_doctor() -> int:
    checks: list[tuple[str, str, str]] = []
    # Python & core deps
    try:
        import cairo, cv2, httpx, mcp, mss, uvicorn  # noqa: F401
        checks.append(("PASS", "Python packages", "mcp, uvicorn, httpx, cairo, cv2, mss ready"))
    except Exception as exc:
        checks.append(("FAIL", "Python packages", f"Missing dependency: {exc}"))

    # cua-driver
    drv = resolve_cua_driver_exe()
    if drv.exists():
        checks.append(("PASS", "cua-driver", str(drv)))
    else:
        checks.append(("WARN", "cua-driver", f"Not found at {drv} (set SKYDIVE_CUA_DRIVER or install cua-driver)"))

    # skydive command on PATH
    shim_ok = os.name != "nt" or (resolve_scripts_dir() / "skydive.cmd").exists()
    on_path = str(resolve_scripts_dir()).lower() in os.environ.get("PATH", "").lower()
    if shim_ok and on_path:
        checks.append(("PASS", "skydive CLI on PATH", str(resolve_scripts_dir() / ("skydive.cmd" if os.name == "nt" else "skydive"))))
    else:
        checks.append(("WARN", "skydive CLI on PATH", "Run `skydive install-shim` or add Python Scripts to PATH"))

    # Daemon
    alive, info = is_daemon_alive()
    if alive and info:
        checks.append(("PASS", "Shared daemon", f"Running at {info.get('url')} (pid={info.get('pid')})"))
        st = daemon_request("GET", "/api/status", auto_start=False)
        checks.append(("PASS" if st.get("hud_ipc_connected") else "WARN", "HUD overlay", "Connected" if st.get("hud_ipc_connected") else "Not running (run `skydive start`)"))
    else:
        checks.append(("WARN", "Shared daemon", "Not running yet (auto-starts on first call or `skydive start`)"))

    # Agents
    agents = detect_agents()
    installed = [a["name"] for a in agents if a["installed"]]
    connected = [a["name"] for a in agents if a["connected"]]
    checks.append(("PASS", "Detected agents", ", ".join(installed) if installed else "None detected"))
    checks.append(("PASS" if connected else "WARN", "Connected agents", ", ".join(connected) if connected else "None connected yet (run `skydive ui` or `skydive connect auto`)"))

    failed = False
    for level, label, detail in checks:
        print(f"[{level:4}] {label:22} {detail}")
        if level == "FAIL":
            failed = True
    return 1 if failed else 0


def _cmd_tools(profile: str, search: str, as_json: bool) -> int:
    q = f"?profile={profile}" + (f"&search={search}" if search else "")
    res = daemon_request("GET", f"/api/tools{q}", auto_start=True)
    if as_json:
        print(json.dumps(res, indent=2))
        return 0 if res.get("ok") else 1
    if not res.get("ok"):
        print(json.dumps(res, indent=2))
        return 1
    print(f"Skydive tools ({res['count']}, profile={res['profile']}):")
    for t in res["tools"]:
        star = "*" if t.get("core") else " "
        desc = (t.get("description") or "").splitlines()[0][:88]
        print(f" {star} {t['name']:28} {desc}")
    return 0


def _cmd_connect(targets: list[str], profile: str, uninstall: bool, dry_run: bool) -> int:
    if not targets or targets == ["auto"]:
        chosen = [a["id"] for a in detect_agents() if a["installed"]]
    elif targets == ["all"]:
        chosen = list(TARGET_MAP.keys())
    else:
        chosen = targets

    results = [
        connect_agent(t, profile=profile, uninstall=uninstall, dry_run=dry_run)
        for t in chosen
    ]
    print(json.dumps({"ok": all(r.get("ok") for r in results), "results": results}, indent=2))
    return 0 if all(r.get("ok") for r in results) else 1


def _cmd_ui() -> int:
    pyw = resolve_pythonw_exe()
    ui_script = ROOT / "src" / "connect_ui.py"
    base_flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    subprocess.Popen([str(pyw), str(ui_script)], cwd=str(ROOT), creationflags=base_flags, close_fds=True)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(prog="skydive", description="Universal CLI for Antigravity Skydive")
    sub = parser.add_subparsers(dest="command")

    sub.add_parser("start", help="Start shared daemon and HUD overlay")
    p_stop = sub.add_parser("stop", help="Stop HUD overlay (and optionally daemon)")
    p_stop.add_argument("--all", action="store_true", help="Also stop the shared daemon")

    p_daemon = sub.add_parser("daemon", help="Manage the shared local daemon")
    p_daemon.add_argument("--stop", action="store_true")
    p_daemon.add_argument("--status", action="store_true")

    p_status = sub.add_parser("status", help="Show live Skydive status")
    p_status.add_argument("--json", action="store_true")

    sub.add_parser("doctor", help="Plain-English health check")

    p_tools = sub.add_parser("tools", help="List available tools")
    p_tools.add_argument("--profile", choices=("full", "core"), default="full")
    p_tools.add_argument("--search", default="")
    p_tools.add_argument("--json", action="store_true")

    p_call = sub.add_parser("call", help="Invoke any Skydive tool via the shared daemon")
    p_call.add_argument("tool", help="Tool name (with or without skydive_ prefix)")
    p_call.add_argument("args", nargs="*", help="JSON object, @file.json, or key=value pairs")

    p_guide = sub.add_parser("guide", help="Print agent-readable instructions")
    p_guide.add_argument("--compact", action="store_true")

    p_prompt = sub.add_parser("prompt", help="Print one-line universal connect prompt")
    p_prompt.add_argument("--copy", action="store_true", help="Copy prompt to clipboard")

    p_mcp = sub.add_parser("mcp", help="Run MCP stdio proxy connected to the shared daemon")
    p_mcp.add_argument("--profile", choices=("full", "core"), default="full")
    p_mcp.add_argument("--direct", action="store_true")

    p_detect = sub.add_parser("detect", help="Detect installed coding agents")
    p_detect.add_argument("--json", action="store_true")

    p_connect = sub.add_parser("connect", help="Connect Skydive to one or more coding agents")
    p_connect.add_argument("targets", nargs="*", default=["auto"])
    p_connect.add_argument("--profile", choices=("full", "core"), default="full")
    p_connect.add_argument("--uninstall", action="store_true")
    p_connect.add_argument("--dry-run", action="store_true")

    sub.add_parser("ui", help="Open the Connect Coding Agents setup window")
    sub.add_parser("install-shim", help="Install skydive command launcher onto PATH")

    args = parser.parse_args()
    cmd = args.command

    if cmd is None or cmd == "status":
        return _cmd_status(as_json=bool(getattr(args, "json", False)))
    if cmd == "start":
        return _cmd_start()
    if cmd == "stop":
        return _cmd_stop(stop_all=args.all)
    if cmd == "daemon":
        if args.stop:
            print(json.dumps(stop_daemon(), indent=2))
            return 0
        if args.status:
            alive, info = is_daemon_alive()
            out = {"alive": alive}
            if info:
                out.update({k: v for k, v in info.items() if k != "token"})
            print(json.dumps(out, indent=2))
            return 0
        res = ensure_daemon_running()
        if res.get("info"):
            res = {**res, "info": {k: v for k, v in res["info"].items() if k != "token"}}
        print(json.dumps(res, indent=2))
        return 0 if res.get("ok") else 1
    if cmd == "doctor":
        return _cmd_doctor()
    if cmd == "tools":
        return _cmd_tools(args.profile, args.search, args.json)
    if cmd == "call":
        try:
            call_args = _parse_call_args(args.args)
        except Exception as exc:
            print(json.dumps({"ok": False, "error": f"Invalid arguments: {exc}"}, indent=2))
            return 2
        res = call_daemon_tool(args.tool, call_args, auto_start=True)
        print(json.dumps(res, indent=2))
        return 0 if res.get("ok", True) is not False else 1
    if cmd == "guide":
        print(build_agent_guide(compact=args.compact))
        return 0
    if cmd == "prompt":
        prompt = build_connect_prompt()
        print(prompt)
        if args.copy:
            ok = _copy_to_clipboard(prompt)
            sys.stderr.write("Copied to clipboard.\n" if ok else "Could not access clipboard.\n")
        return 0
    if cmd == "mcp":
        if args.direct:
            from src.mcp_server import run_direct_stdio

            run_direct_stdio()
        else:
            from src.mcp_proxy import run_stdio_proxy

            run_stdio_proxy(profile=args.profile, fallback_direct=True)
        return 0
    if cmd == "detect":
        agents = detect_agents()
        if args.json:
            print(json.dumps(agents, indent=2))
        else:
            for a in agents:
                inst = "installed" if a["installed"] else "not found"
                conn = "CONNECTED" if a["connected"] else "-"
                free = " [free]" if a["free_tier"] else ""
                print(f"  {a['id']:12} {a['name']:20}{free:8} {inst:10} {conn:10} {a['config_path']}")
        return 0
    if cmd == "connect":
        return _cmd_connect(args.targets, args.profile, args.uninstall, args.dry_run)
    if cmd == "ui":
        return _cmd_ui()
    if cmd == "install-shim":
        print(json.dumps(install_shim(), indent=2))
        return 0

    parser.print_help()
    return 1


if __name__ == "__main__":
    raise SystemExit(main())

"""Thin stdio <-> shared Skydive daemon MCP proxy.

Every MCP-capable coding agent (Antigravity, Freebuff, Claude Code, Codex, Cursor,
OpenCode, Gemini CLI, Pi with an MCP extension) spawns `skydive mcp [--profile core|full]`.
Instead of spawning isolated Python servers with split state, this proxy:
1. Auto-starts the single shared Skydive daemon if not already running.
2. Reads the dynamic bearer token from `logs/daemon.json` (zero secrets in agent configs).
3. Forwards every JSON-RPC line on stdin to `POST /mcp` on the shared daemon.
4. Filters `tools/list` to `CORE_TOOL_NAMES` when `--profile core` is requested
   (keeping smaller/free models fast and uncluttered while still allowing direct calls).
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path
from typing import Any

import httpx

logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.daemon import ensure_daemon_running, is_daemon_alive


def _parse_mcp_response(resp: httpx.Response) -> list[dict[str, Any]]:
    """Decode either a JSON body or SSE `data:` frames from Streamable HTTP."""
    ctype = (resp.headers.get("content-type") or "").lower()
    text = resp.text.strip()
    if not text:
        return []
    if "text/event-stream" in ctype or text.startswith("event:") or text.startswith("data:"):
        messages: list[dict[str, Any]] = []
        for line in text.splitlines():
            if line.startswith("data:"):
                raw = line[5:].strip()
                if not raw:
                    continue
                try:
                    parsed = json.loads(raw)
                    if isinstance(parsed, dict):
                        messages.append(parsed)
                except json.JSONDecodeError:
                    pass
        return messages
    parsed = json.loads(text)
    if isinstance(parsed, list):
        return [m for m in parsed if isinstance(m, dict)]
    if isinstance(parsed, dict):
        return [parsed]
    return []


def _filter_tools_list(msg: dict[str, Any], allowed: set[str]) -> dict[str, Any]:
    result = msg.get("result")
    if isinstance(result, dict) and isinstance(result.get("tools"), list):
        result["tools"] = [t for t in result["tools"] if t.get("name") in allowed]
    return msg


def _write_stdout(msg: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(msg, separators=(",", ":")) + "\n")
    sys.stdout.flush()


def _error_reply(req_id: Any, message: str, code: int = -32000) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


def run_stdio_proxy(profile: str = "full", fallback_direct: bool = True) -> None:
    from src.mcp_server import CORE_TOOL_NAMES, run_direct_stdio

    # Ensure shared daemon is live (fall back to direct stdio only if daemon fails)
    ready = ensure_daemon_running(timeout=10.0)
    if not ready.get("ok"):
        if fallback_direct:
            sys.stderr.write(
                f"[skydive-proxy] Shared daemon unavailable ({ready.get('error')}); falling back to direct stdio.\n"
            )
            sys.stderr.flush()
            run_direct_stdio()
            return
        sys.stderr.write(f"[skydive-proxy] Failed to start daemon: {ready.get('error')}\n")
        sys.stderr.flush()
        sys.exit(1)

    allowed = set(CORE_TOOL_NAMES) if profile == "core" else None

    with httpx.Client(timeout=120.0, trust_env=False) as client:
        for raw_line in sys.stdin:
            line = raw_line.strip()
            if not line:
                continue
            try:
                payload = json.loads(line)
            except json.JSONDecodeError as exc:
                _write_stdout(_error_reply(None, f"Invalid JSON: {exc}", code=-32700))
                continue

            req_id = payload.get("id") if isinstance(payload, dict) else None
            method = payload.get("method") if isinstance(payload, dict) else None
            is_notification = isinstance(payload, dict) and ("id" not in payload)

            # Retry once if the daemon was restarted or rotated its token
            responses: list[dict[str, Any]] | None = None
            last_err: str | None = None
            for attempt in range(2):
                alive, info = is_daemon_alive(timeout=0.35)
                if not alive or not info:
                    res = ensure_daemon_running(timeout=8.0)
                    if not res.get("ok"):
                        last_err = str(res.get("error", "daemon unavailable"))
                        continue
                    info = res["info"]

                mcp_url = str(info.get("mcp_url") or f"{info['url'].rstrip('/')}/mcp")
                headers = {
                    "Authorization": f"Bearer {info['token']}",
                    "Content-Type": "application/json",
                    "Accept": "application/json, text/event-stream",
                }
                try:
                    resp = client.post(mcp_url, content=json.dumps(payload), headers=headers)
                    if resp.status_code == 401 and attempt == 0:
                        last_err = "unauthorized (retrying with fresh daemon token)"
                        continue
                    if resp.status_code == 202 or is_notification:
                        responses = []
                        break
                    if resp.status_code >= 400:
                        last_err = f"HTTP {resp.status_code}: {resp.text[:400]}"
                        responses = None
                        break
                    responses = _parse_mcp_response(resp)
                    break
                except httpx.RequestError as exc:
                    last_err = str(exc)
                    if attempt == 0:
                        continue

            if is_notification:
                continue
            if responses is None:
                if req_id is not None:
                    _write_stdout(_error_reply(req_id, last_err or "Skydive daemon unreachable"))
                continue

            for msg in responses:
                if allowed is not None and method == "tools/list":
                    msg = _filter_tools_list(msg, allowed)
                _write_stdout(msg)


def main() -> None:
    parser = argparse.ArgumentParser(description="Skydive MCP stdio proxy to shared daemon")
    parser.add_argument("--profile", choices=("full", "core"), default="full")
    parser.add_argument("--no-fallback", action="store_true")
    args = parser.parse_args()
    run_stdio_proxy(profile=args.profile, fallback_direct=not args.no_fallback)


if __name__ == "__main__":
    main()

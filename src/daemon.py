"""Shared local Antigravity Skydive daemon (single source of truth).

Hosts:
- Streamable HTTP MCP endpoint at `/mcp` (stateless JSON-RPC, bearer-protected)
- Fast REST JSON API at `/api/status`, `/api/tools`, `/api/tools/{name}`, `/api/shutdown`
- Minimal unauthenticated `/health` probe (no secrets or desktop data)

Why one shared daemon:
- Antigravity, Freebuff, Pi, Claude Code, Cursor, Codex, OpenCode, and `skydive` CLI
  all share ONE `run_epoch` kill-switch, ONE warm `cua-driver` session, ONE HUD IPC bridge,
  ONE background worker pool, ONE recorder, and ONE privacy shield.
- Strictly binds to `127.0.0.1`, validates `Authorization: Bearer <token>`, and blocks
  cross-origin browser requests.
"""

from __future__ import annotations

import argparse
import contextlib
import hmac
import json
import os
import secrets
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import anyio
import httpx
import uvicorn
from starlette.applications import Starlette
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.paths import (
    DAEMON_FILE,
    DEFAULT_DAEMON_HOST,
    DEFAULT_DAEMON_PORT,
    LOGS_DIR,
    resolve_python_exe,
)

LOCK_FILE = LOGS_DIR / "daemon.start.lock"
ALLOWED_ORIGIN_HOSTS = {"127.0.0.1", "localhost", "::1"}


def _write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    tmp.replace(path)


def read_daemon_info() -> dict[str, Any] | None:
    if not DAEMON_FILE.exists():
        return None
    try:
        data = json.loads(DAEMON_FILE.read_text(encoding="utf-8"))
        if isinstance(data, dict) and "port" in data and "token" in data:
            return data
    except (OSError, json.JSONDecodeError):
        pass
    return None


def clear_daemon_info(pid: int) -> None:
    info = read_daemon_info()
    if info and info.get("pid") == pid:
        try:
            DAEMON_FILE.unlink(missing_ok=True)
        except OSError:
            pass


def _is_health_ok(url: str, timeout: float = 0.5) -> bool:
    try:
        with httpx.Client(timeout=timeout, trust_env=False) as client:
            resp = client.get(f"{url.rstrip('/')}/health")
            if resp.status_code == 200:
                data = resp.json()
                return bool(data.get("ok") and data.get("service") == "antigravity-skydive")
    except Exception:
        return False
    return False


def is_daemon_alive(timeout: float = 0.5) -> tuple[bool, dict[str, Any] | None]:
    info = read_daemon_info()
    if not info:
        return False, None
    url = str(info.get("url") or f"http://{info.get('host', DEFAULT_DAEMON_HOST)}:{info['port']}")
    if _is_health_ok(url, timeout=timeout):
        return True, info
    return False, info


def daemon_request(
    method: str,
    path: str,
    json_body: dict[str, Any] | None = None,
    timeout: float = 30.0,
    auto_start: bool = False,
) -> dict[str, Any]:
    """Perform an authenticated localhost request against the running daemon."""
    alive, info = is_daemon_alive()
    if not alive:
        if not auto_start:
            return {"ok": False, "error": "Skydive daemon is not running. Run `skydive start`."}
        started = ensure_daemon_running()
        if not started["ok"]:
            return started
        info = started["info"]

    assert info is not None
    url = str(info.get("url") or f"http://{info.get('host', DEFAULT_DAEMON_HOST)}:{info['port']}")
    token = str(info["token"])
    headers = {"Authorization": f"Bearer {token}"}
    with httpx.Client(timeout=timeout, trust_env=False) as client:
        resp = client.request(method, f"{url.rstrip('/')}{path}", json=json_body, headers=headers)
    try:
        data = resp.json()
    except Exception:
        data = {"ok": False, "error": resp.text, "status_code": resp.status_code}
    if resp.status_code >= 400 and isinstance(data, dict) and "ok" not in data:
        data["ok"] = False
        data["status_code"] = resp.status_code
    return data if isinstance(data, dict) else {"ok": True, "result": data}


def call_daemon_tool(
    name: str,
    arguments: dict[str, Any] | None = None,
    timeout: float = 60.0,
    auto_start: bool = True,
) -> dict[str, Any]:
    return daemon_request(
        "POST",
        f"/api/tools/{name}",
        json_body=arguments or {},
        timeout=timeout,
        auto_start=auto_start,
    )


def _acquire_start_lock(wait_sec: float = 8.0) -> bool:
    deadline = time.monotonic() + wait_sec
    while time.monotonic() < deadline:
        try:
            fd = os.open(str(LOCK_FILE), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, str(os.getpid()).encode("ascii", "ignore"))
            os.close(fd)
            return True
        except FileExistsError:
            # Break stale lock older than 15s
            try:
                if time.time() - LOCK_FILE.stat().st_mtime > 15.0:
                    LOCK_FILE.unlink(missing_ok=True)
                    continue
            except OSError:
                pass
            time.sleep(0.1)
        except OSError:
            return False
    return False


def _release_start_lock() -> None:
    try:
        LOCK_FILE.unlink(missing_ok=True)
    except OSError:
        pass


def ensure_daemon_running(timeout: float = 20.0) -> dict[str, Any]:
    """Ensure the single shared Skydive daemon is running on localhost."""
    alive, info = is_daemon_alive()
    if alive and info:
        return {"ok": True, "already_running": True, "info": info}

    locked = _acquire_start_lock(wait_sec=timeout)
    try:
        # Re-check after lock in case another agent just started it
        alive, info = is_daemon_alive()
        if alive and info:
            return {"ok": True, "already_running": True, "info": info}

        py = resolve_python_exe()
        cmd = [str(py), str(Path(__file__).resolve()), "--serve"]
        base_flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(
            subprocess, "CREATE_NEW_PROCESS_GROUP", 0
        )
        creationflags = base_flags | getattr(subprocess, "CREATE_NO_WINDOW", 0)
        log_path = LOGS_DIR / "daemon.log"
        log_fh = open(log_path, "a", encoding="utf-8")
        try:
            try:
                subprocess.Popen(
                    cmd,
                    cwd=str(ROOT),
                    stdin=subprocess.DEVNULL,
                    stdout=log_fh,
                    stderr=log_fh,
                    creationflags=creationflags | 0x01000000,  # CREATE_BREAKAWAY_FROM_JOB
                    close_fds=True,
                )
            except OSError:
                subprocess.Popen(
                    cmd,
                    cwd=str(ROOT),
                    stdin=subprocess.DEVNULL,
                    stdout=log_fh,
                    stderr=log_fh,
                    creationflags=creationflags,
                    close_fds=True,
                )
        finally:
            log_fh.close()

        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            time.sleep(0.15)
            alive, info = is_daemon_alive(timeout=0.6)
            if alive and info:
                return {"ok": True, "started": True, "info": info}
        return {
            "ok": False,
            "error": f"Skydive daemon did not respond within {timeout}s (see {log_path}).",
        }
    finally:
        if locked:
            _release_start_lock()


def stop_daemon(timeout: float = 4.0) -> dict[str, Any]:
    alive, info = is_daemon_alive()
    if not alive or not info:
        return {"ok": True, "already_stopped": True}
    try:
        res = daemon_request("POST", "/api/shutdown", timeout=2.5, auto_start=False)
    except Exception as exc:
        res = {"ok": False, "error": str(exc)}
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        time.sleep(0.1)
        still, _ = is_daemon_alive(timeout=0.25)
        if not still:
            return {"ok": True, "stopped": True}
    return {"ok": False, "error": "Daemon did not stop in time", "detail": res}


def _find_bind_port(host: str, preferred_port: int) -> int:
    import socket

    for port in (preferred_port, 0):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                s.bind((host, port))
                return int(s.getsockname()[1])
            except OSError:
                continue
    raise RuntimeError("Could not bind a localhost port for Skydive daemon.")


def create_daemon_app(token: str, port: int, host: str = DEFAULT_DAEMON_HOST):
    """Build the Starlette ASGI app combining FastMCP `/mcp` + REST `/api/*`."""
    from src import mcp_server

    mcp = mcp_server.mcp
    mcp.settings.host = host
    mcp.settings.port = port
    mcp.settings.stateless_http = True
    mcp.settings.json_response = True
    mcp.settings.streamable_http_path = "/mcp"
    if mcp.settings.transport_security is not None:
        hosts = list(mcp.settings.transport_security.allowed_hosts or [])
        for h in (f"127.0.0.1:{port}", f"localhost:{port}", "127.0.0.1:*", "localhost:*"):
            if h not in hosts:
                hosts.append(h)
        mcp.settings.transport_security.allowed_hosts = hosts

    mcp_http_app = mcp.streamable_http_app()
    started_at = time.time()
    shutdown_hook: dict[str, Any] = {"server": None}

    class LocalAuthMiddleware(BaseHTTPMiddleware):
        async def dispatch(self, request: Request, call_next) -> Response:
            origin = request.headers.get("origin", "").strip()
            if origin:
                parsed = urlparse(origin)
                if (parsed.hostname or "").lower() not in ALLOWED_ORIGIN_HOSTS:
                    return JSONResponse(
                        {"ok": False, "error": "Cross-origin access blocked"}, status_code=403
                    )

            if request.url.path == "/health":
                return await call_next(request)

            auth = request.headers.get("authorization", "")
            expected = f"Bearer {token}"
            if not hmac.compare_digest(auth, expected):
                return JSONResponse(
                    {"ok": False, "error": "Unauthorized: invalid or missing bearer token"},
                    status_code=401,
                )
            return await call_next(request)

    async def health(_request: Request) -> JSONResponse:
        return JSONResponse({"ok": True, "service": "antigravity-skydive", "pid": os.getpid()})

    async def api_status(_request: Request) -> JSONResponse:
        data = await anyio.to_thread.run_sync(mcp_server.skydive_status)
        catalog = mcp_server.get_tool_catalog(profile="full")
        core_catalog = mcp_server.get_tool_catalog(profile="core")
        data["daemon"] = {
            "pid": os.getpid(),
            "host": host,
            "port": port,
            "url": f"http://{host}:{port}",
            "mcp_url": f"http://{host}:{port}/mcp",
            "started_at": started_at,
            "tools_total": len(catalog),
            "tools_core": len(core_catalog),
        }
        return JSONResponse(data)

    async def api_tools(request: Request) -> JSONResponse:
        profile = request.query_params.get("profile", "full").strip().lower()
        search = request.query_params.get("search", "").strip()
        if profile not in ("full", "core"):
            profile = "full"
        tools = mcp_server.get_tool_catalog(profile=profile, search=search)
        return JSONResponse({"ok": True, "profile": profile, "count": len(tools), "tools": tools})

    async def api_call_tool(request: Request) -> JSONResponse:
        tool_name = request.path_params["name"]
        try:
            body = await request.body()
            args = json.loads(body.decode("utf-8")) if body.strip() else {}
            if not isinstance(args, dict):
                return JSONResponse(
                    {"ok": False, "error": "Request body must be a JSON object."},
                    status_code=400,
                )
        except json.JSONDecodeError as exc:
            return JSONResponse(
                {"ok": False, "error": f"Invalid JSON body: {exc}"},
                status_code=400,
            )

        res = await mcp_server.invoke_registered_tool(tool_name, args)
        status_code = res.pop("_http_status", 200) if isinstance(res, dict) else 200
        return JSONResponse(res, status_code=status_code)

    async def api_shutdown(_request: Request) -> JSONResponse:
        srv = shutdown_hook.get("server")
        if srv is not None:
            def _exit_soon() -> None:
                time.sleep(0.12)
                srv.should_exit = True

            threading.Thread(target=_exit_soon, daemon=True).start()
        return JSONResponse({"ok": True, "stopping": True})

    @contextlib.asynccontextmanager
    async def lifespan(_app: Starlette):
        async with mcp.session_manager.run():
            yield

    routes = [
        Route("/health", health, methods=["GET"]),
        Route("/api/status", api_status, methods=["GET"]),
        Route("/api/tools", api_tools, methods=["GET"]),
        Route("/api/tools/{name}", api_call_tool, methods=["POST"]),
        Route("/api/shutdown", api_shutdown, methods=["POST"]),
        *mcp_http_app.routes,
    ]

    app = Starlette(routes=routes, lifespan=lifespan)
    app.add_middleware(LocalAuthMiddleware)
    return app, shutdown_hook


def serve(host: str = DEFAULT_DAEMON_HOST, preferred_port: int = DEFAULT_DAEMON_PORT) -> None:
    alive, info = is_daemon_alive()
    if alive and info:
        print(f"Skydive daemon already running at {info.get('url')} (pid {info.get('pid')})")
        return

    port = _find_bind_port(host, preferred_port)
    token = secrets.token_hex(24)
    pid = os.getpid()
    url = f"http://{host}:{port}"

    app, shutdown_hook = create_daemon_app(token=token, port=port, host=host)
    config = uvicorn.Config(
        app,
        host=host,
        port=port,
        log_level="warning",
        access_log=False,
        lifespan="on",
    )
    server = uvicorn.Server(config)
    shutdown_hook["server"] = server

    def _on_signal(_sig: int, _frame: Any) -> None:
        server.should_exit = True

    for sig_name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                signal.signal(sig, _on_signal)
            except ValueError:
                pass

    _write_json_atomic(
        DAEMON_FILE,
        {
            "host": host,
            "port": port,
            "url": url,
            "mcp_url": f"{url}/mcp",
            "token": token,
            "pid": pid,
            "started_at": time.time(),
        },
    )
    try:
        server.run()
    finally:
        clear_daemon_info(pid)


def main() -> None:
    parser = argparse.ArgumentParser(description="Antigravity Skydive Shared Local Daemon")
    parser.add_argument("--serve", action="store_true", help="Run daemon in foreground")
    parser.add_argument("--host", default=DEFAULT_DAEMON_HOST)
    parser.add_argument("--port", type=int, default=DEFAULT_DAEMON_PORT)
    parser.add_argument("--stop", action="store_true")
    parser.add_argument("--status", action="store_true")
    args = parser.parse_args()

    if args.stop:
        print(json.dumps(stop_daemon(), indent=2))
        return
    if args.status:
        alive, info = is_daemon_alive()
        out = {"alive": alive}
        if info:
            out.update({k: v for k, v in info.items() if k != "token"})
        print(json.dumps(out, indent=2))
        return
    if args.serve:
        serve(host=args.host, preferred_port=args.port)
        return

    res = ensure_daemon_running()
    if res.get("info"):
        res = {**res, "info": {k: v for k, v in res["info"].items() if k != "token"}}
    print(json.dumps(res, indent=2))


if __name__ == "__main__":
    main()

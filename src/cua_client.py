"""Persistent low-latency cua-driver client (keeps MCP stdio session warm).

Replaces cold-spawning `cua-driver.exe call ...` on every single action with a
persistent JSON-RPC 2.0 session connected to the running cua-driver daemon
(`\\\\.\\pipe\\cua-driver`), cutting per-action overhead dramatically.
"""

from __future__ import annotations

import itertools
import json
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

from src.paths import resolve_cua_driver_exe

CUA_DRIVER_EXE = resolve_cua_driver_exe()
DEFAULT_SOCKET = r"\\.\pipe\cua-driver"


class CuaClient:
    def __init__(self, exe: Path = CUA_DRIVER_EXE, socket_path: str = DEFAULT_SOCKET) -> None:
        self.exe = exe
        self.socket_path = socket_path
        self._proc: subprocess.Popen[str] | None = None
        self._write_lock = threading.Lock()
        self._start_lock = threading.Lock()
        self._pending_lock = threading.Lock()
        self._pending: dict[int, tuple[threading.Event, dict[str, Any]]] = {}
        self._ids = itertools.count(1)
        self._reader: threading.Thread | None = None
        self._ready = False
        self._use_direct = False
        self.session_started = False

    def is_available(self) -> bool:
        return self.exe.exists()

    def _pipe_exists(self) -> bool:
        try:
            return Path(self.socket_path).exists()
        except OSError:
            return False

    def ensure_started(self, timeout: float = 6.0) -> bool:
        if self._ready and self._proc is not None and self._proc.poll() is None:
            return True
        with self._start_lock:
            if self._ready and self._proc is not None and self._proc.poll() is None:
                return True
            self._close_locked()
            if not self.exe.exists():
                return False
            args = [str(self.exe), "mcp"]
            if self._pipe_exists() and not self._use_direct:
                args.extend(["--socket", self.socket_path])
            else:
                args.append("--direct")
            try:
                proc = subprocess.Popen(
                    args,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    bufsize=1,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            except OSError:
                return False
            self._proc = proc
            self._reader = threading.Thread(
                target=self._read_loop, args=(proc,), name="cua-mcp-reader", daemon=True
            )
            self._reader.start()

            init_res = self._rpc(
                "initialize",
                {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "antigravity-skydive", "version": "2.0.0"},
                },
                timeout=timeout,
            )
            if not init_res or "result" not in init_res:
                # Try direct fallback once if daemon pipe handshake failed
                if not self._use_direct and "--socket" in args:
                    self._use_direct = True
                    self._close_locked()
                    return self.ensure_started(timeout=timeout)
                self._close_locked()
                return False
            self._notify("notifications/initialized", {})
            self._ready = True
            return True

    def _close_locked(self) -> None:
        self._ready = False
        self.session_started = False
        proc = self._proc
        self._proc = None
        if proc is not None:
            try:
                if proc.stdin:
                    proc.stdin.close()
            except OSError:
                pass
            try:
                proc.terminate()
                proc.wait(timeout=1.0)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        with self._pending_lock:
            for _, (ev, holder) in list(self._pending.items()):
                holder["error"] = {"message": "cua-driver connection closed"}
                ev.set()
            self._pending.clear()

    def close(self) -> None:
        with self._start_lock:
            self._close_locked()

    def _read_loop(self, proc: subprocess.Popen[str]) -> None:
        assert proc.stdout is not None
        try:
            for line in proc.stdout:
                line = line.strip()
                if not line or not line.startswith("{"):
                    continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if "id" in msg:
                    rid = msg["id"]
                    with self._pending_lock:
                        entry = self._pending.pop(rid, None)
                    if entry:
                        ev, holder = entry
                        holder.update(msg)
                        ev.set()
        except Exception:
            pass
        finally:
            if self._proc is proc:
                self._ready = False
            with self._pending_lock:
                for _, (ev, holder) in list(self._pending.items()):
                    holder["error"] = {"message": "cua-driver EOF"}
                    ev.set()
                self._pending.clear()

    def _notify(self, method: str, params: dict[str, Any]) -> None:
        proc = self._proc
        if proc is None or proc.stdin is None:
            return
        line = json.dumps({"jsonrpc": "2.0", "method": method, "params": params}) + "\n"
        with self._write_lock:
            try:
                proc.stdin.write(line)
                proc.stdin.flush()
            except OSError:
                pass

    def _rpc(self, method: str, params: dict[str, Any], timeout: float = 20.0) -> dict[str, Any] | None:
        proc = self._proc
        if proc is None or proc.stdin is None or proc.poll() is not None:
            return None
        rid = next(self._ids)
        ev = threading.Event()
        holder: dict[str, Any] = {}
        with self._pending_lock:
            self._pending[rid] = (ev, holder)
        line = json.dumps({"jsonrpc": "2.0", "id": rid, "method": method, "params": params}) + "\n"
        with self._write_lock:
            try:
                proc.stdin.write(line)
                proc.stdin.flush()
            except OSError:
                with self._pending_lock:
                    self._pending.pop(rid, None)
                return None
        if not ev.wait(timeout=timeout):
            with self._pending_lock:
                self._pending.pop(rid, None)
            return {"error": {"message": f"cua-driver {method} timed out after {timeout}s"}}
        return holder

    def call(
        self,
        tool: str,
        arguments: dict[str, Any] | None = None,
        timeout: float = 25.0,
    ) -> dict[str, Any]:
        """Call a cua-driver tool over persistent MCP stdio (CLI fallback if unavailable)."""
        t0 = time.perf_counter()
        args = arguments or {}

        if self.ensure_started(timeout=min(6.0, timeout)):
            resp = self._rpc(
                "tools/call",
                {"name": tool, "arguments": args},
                timeout=timeout,
            )
            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)
            if resp and "result" in resp:
                result = resp["result"]
                is_err = bool(result.get("isError"))
                data: Any = result.get("structuredContent")
                if data is None:
                    content = result.get("content") or []
                    texts = [c.get("text", "") for c in content if isinstance(c, dict) and c.get("type") == "text"]
                    raw_text = "\n".join(texts).strip()
                    if raw_text:
                        try:
                            data = json.loads(raw_text)
                        except json.JSONDecodeError:
                            data = raw_text
                    else:
                        data = result
                if is_err:
                    return {"ok": False, "error": data, "latency_ms": elapsed_ms, "transport": "mcp"}
                return {"ok": True, "data": data, "latency_ms": elapsed_ms, "transport": "mcp"}
            if resp and "error" in resp:
                err_msg = str(resp["error"].get("message", resp["error"]))
                # Retry once on transient EOF
                if "EOF" in err_msg or "closed" in err_msg:
                    self._ready = False
                    if self.ensure_started(timeout=5.0):
                        resp2 = self._rpc("tools/call", {"name": tool, "arguments": args}, timeout=timeout)
                        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)
                        if resp2 and "result" in resp2:
                            r2 = resp2["result"]
                            return {
                                "ok": not bool(r2.get("isError")),
                                "data": r2.get("structuredContent", r2),
                                "latency_ms": elapsed_ms,
                                "transport": "mcp",
                            }
                return {"ok": False, "error": err_msg, "latency_ms": elapsed_ms, "transport": "mcp"}

        # Fallback: one-shot CLI call
        if not self.exe.exists():
            return {"ok": False, "error": f"cua-driver not found at {self.exe}", "latency_ms": 0.0}
        cmd = [str(self.exe), "call", tool]
        if args:
            cmd.append(json.dumps(args))
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=timeout,
                encoding="utf-8",
                errors="replace",
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except subprocess.TimeoutExpired:
            return {
                "ok": False,
                "error": f"cua-driver call {tool} timed out after {timeout}s",
                "latency_ms": round((time.perf_counter() - t0) * 1000.0, 1),
                "transport": "cli",
            }
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)
        out = (proc.stdout or "").strip()
        err = (proc.stderr or "").strip()
        if proc.returncode != 0:
            return {"ok": False, "returncode": proc.returncode, "error": err or out, "latency_ms": elapsed_ms, "transport": "cli"}
        try:
            return {"ok": True, "data": json.loads(out), "latency_ms": elapsed_ms, "transport": "cli"}
        except json.JSONDecodeError:
            return {"ok": True, "data": out, "latency_ms": elapsed_ms, "transport": "cli"}


_shared_client = CuaClient()


def get_cua_client() -> CuaClient:
    return _shared_client

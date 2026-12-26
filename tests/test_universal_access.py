"""End-to-end verification for Universal Skydive Access (v3.1):
- Portable path discovery (`src/paths.py`)
- Shared daemon startup, `/health`, bearer-token auth (401 without), origin guard (403)
- REST JSON API: `/api/status`, `/api/tools` (full=61, core=16), `/api/tools/{name}`
- Streamable HTTP MCP `/mcp`: `initialize` + `tools/list` + `tools/call`
- Stdio MCP proxy (`src/mcp_proxy.py`): `full` (61) and `core` (16) tool profiles
- Universal `skydive` CLI (`status`, `doctor`, `tools`, `call`, `guide`, `prompt`, `detect`)
- Safe connector round-trip in isolated temp HOME for ALL 8 targets (including JSONC OpenCode,
  TOML Codex, Pi SKILL.md, Freebuff mcp.json + SKILL.md, backup preservation, and clean uninstall)
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest import mock

import httpx

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src import connectors, daemon, mcp_server, paths


def test_paths_discovery() -> None:
    drv = paths.resolve_cua_driver_exe()
    py = paths.resolve_python_exe()
    assert py.exists(), py
    print(f"  [PASS] paths discovery (python={py.name}, cua-driver={'found' if drv.exists() else 'missing'})")


def test_daemon_security_and_rest_api() -> None:
    started = daemon.ensure_daemon_running(timeout=10.0)
    assert started.get("ok"), started
    info = started["info"]
    url = info["url"].rstrip("/")
    token = info["token"]

    with httpx.Client(timeout=10.0, trust_env=False) as client:
        # 1. Public /health returns minimal status only
        r_health = client.get(f"{url}/health")
        assert r_health.status_code == 200 and r_health.json().get("ok") is True
        assert "token" not in r_health.text

        # 2. Unauthorized /api/status and /mcp are blocked (401)
        assert client.get(f"{url}/api/status").status_code == 401
        assert client.post(f"{url}/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"}).status_code == 401

        # 3. Cross-origin browser request blocked (403)
        headers = {"Authorization": f"Bearer {token}", "Origin": "https://evil.example"}
        assert client.get(f"{url}/api/status", headers=headers).status_code == 403

        # 4. Authenticated /api/status works
        auth = {"Authorization": f"Bearer {token}"}
        r_st = client.get(f"{url}/api/status", headers=auth)
        assert r_st.status_code == 200
        st = r_st.json()
        assert st["daemon"]["tools_total"] == 61, st["daemon"]
        assert st["daemon"]["tools_core"] == len(mcp_server.CORE_TOOL_NAMES)

        # 5. Tool catalog full vs core vs search
        full = client.get(f"{url}/api/tools?profile=full", headers=auth).json()
        core = client.get(f"{url}/api/tools?profile=core", headers=auth).json()
        filtered = client.get(f"{url}/api/tools?search=window", headers=auth).json()
        assert full["count"] == 61
        assert core["count"] == len(mcp_server.CORE_TOOL_NAMES)
        assert filtered["count"] >= 2

        # 6. REST tool invocation (with shorthand name, without `skydive_`)
        r_call = client.post(f"{url}/api/tools/status", json={}, headers=auth)
        assert r_call.status_code == 200 and "state" in r_call.json()
        r_404 = client.post(f"{url}/api/tools/nonexistent_xyz", json={}, headers=auth)
        assert r_404.status_code == 404

        # 7. Streamable HTTP MCP `/mcp` initialize + tools/list + tools/call
        mcp_headers = {
            **auth,
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        r_init = client.post(
            f"{url}/mcp",
            headers=mcp_headers,
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "test-client", "version": "1.0"},
                },
            },
        )
        assert r_init.status_code == 200, r_init.text[:300]
        assert "serverInfo" in r_init.text

        r_list = client.post(
            f"{url}/mcp",
            headers=mcp_headers,
            json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        )
        assert r_list.status_code == 200
        tools_payload = r_list.json()
        assert len(tools_payload["result"]["tools"]) == 61

        r_tcall = client.post(
            f"{url}/mcp",
            headers=mcp_headers,
            json={
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "skydive_status", "arguments": {}},
            },
        )
        assert r_tcall.status_code == 200 and "cua_driver_found" in r_tcall.text

    print(f"  [PASS] Daemon auth, origin guard, REST API (61/16), and Streamable HTTP /mcp")


def test_stdio_proxy_profiles() -> None:
    py = str(paths.resolve_python_exe())
    proxy_script = str(ROOT / "src" / "mcp_proxy.py")
    requests = "\n".join(
        [
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2024-11-05",
                        "capabilities": {},
                        "clientInfo": {"name": "proxy-test", "version": "1.0"},
                    },
                }
            ),
            json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
            json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}),
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {"name": "skydive_status", "arguments": {}},
                }
            ),
        ]
    ) + "\n"

    for profile, expected_count in (("full", 61), ("core", len(mcp_server.CORE_TOOL_NAMES))):
        proc = subprocess.run(
            [py, proxy_script, "--profile", profile],
            input=requests,
            text=True,
            capture_output=True,
            timeout=20,
            cwd=str(ROOT),
        )
        assert proc.returncode == 0, proc.stderr
        lines = [json.loads(line) for line in proc.stdout.strip().splitlines() if line.strip()]
        by_id = {m.get("id"): m for m in lines}
        assert 1 in by_id and 2 in by_id and 3 in by_id, lines
        got = len(by_id[2]["result"]["tools"])
        assert got == expected_count, f"profile={profile}: expected {expected_count}, got {got}"
        assert "cua_driver_found" in json.dumps(by_id[3])

    print(f"  [PASS] Stdio MCP proxy (full=61, core={len(mcp_server.CORE_TOOL_NAMES)}) sharing live daemon")


def test_connectors_isolated_temp_home() -> None:
    with tempfile.TemporaryDirectory() as td:
        fake_home = Path(td)
        # Seed existing configs to ensure zero data loss on merge!
        (fake_home / ".agents").mkdir(parents=True)
        (fake_home / ".agents" / "mcp.json").write_text(
            json.dumps({"mcpServers": {"keep-me": {"command": "echo"}}}), encoding="utf-8"
        )
        (fake_home / ".cursor").mkdir(parents=True)
        (fake_home / ".cursor" / "mcp.json").write_text(
            json.dumps({"mcpServers": {"other": {"command": "other"}}}), encoding="utf-8"
        )
        (fake_home / ".config" / "opencode").mkdir(parents=True)
        (fake_home / ".config" / "opencode" / "opencode.jsonc").write_text(
            '{\n  // comment preserved? backed up\n  "provider": {"x": {}},\n}\n', encoding="utf-8"
        )
        (fake_home / ".codex").mkdir(parents=True)
        (fake_home / ".codex" / "config.toml").write_text(
            'model = "gpt-5"\n\n[mcp_servers.other]\ncommand = "other"\n', encoding="utf-8"
        )
        (fake_home / ".pi" / "agent" / "skills").mkdir(parents=True)

        with mock.patch.object(connectors, "_home", return_value=fake_home):
            for tid in connectors.TARGET_MAP:
                r = connectors.connect_agent(tid, profile="core" if tid == "freebuff" else "full")
                assert r.get("ok"), r

            # Check existing servers survived
            fb = json.loads((fake_home / ".agents" / "mcp.json").read_text(encoding="utf-8"))
            assert "keep-me" in fb["mcpServers"] and connectors.SERVER_NAME in fb["mcpServers"]
            assert "--profile" in fb["mcpServers"][connectors.SERVER_NAME]["args"]
            assert (fake_home / ".agents" / "skills" / "skydive" / "SKILL.md").exists()

            # Check Pi skill
            assert (fake_home / ".pi" / "agent" / "skills" / "skydive" / "SKILL.md").exists()

            # Check OpenCode merged cleanly + backup created
            oc = json.loads((fake_home / ".config" / "opencode" / "opencode.jsonc").read_text(encoding="utf-8"))
            assert "x" in oc["provider"] and connectors.SERVER_NAME in oc["mcp"]["servers"]
            assert list((fake_home / ".config" / "opencode").glob("*.bak"))

            # Check Codex TOML preserved existing lines + added block
            cx = (fake_home / ".codex" / "config.toml").read_text(encoding="utf-8")
            assert 'model = "gpt-5"' in cx and "[mcp_servers.other]" in cx and f"[mcp_servers.{connectors.SERVER_NAME}]" in cx

            # Clean uninstall removes only skydive entries
            for tid in connectors.TARGET_MAP:
                u = connectors.connect_agent(tid, uninstall=True)
                assert u.get("ok"), u
            fb2 = json.loads((fake_home / ".agents" / "mcp.json").read_text(encoding="utf-8"))
            assert "keep-me" in fb2["mcpServers"] and connectors.SERVER_NAME not in fb2["mcpServers"]
            cx2 = (fake_home / ".codex" / "config.toml").read_text(encoding="utf-8")
            assert "[mcp_servers.other]" in cx2 and connectors.SERVER_NAME not in cx2

    print("  [PASS] All 8 connectors safe merge, backup, skill generation, and clean uninstall")


def test_cli_end_to_end() -> None:
    for argv in (
        ["skydive", "status"],
        ["skydive", "doctor"],
        ["skydive", "tools", "--profile", "core"],
        ["skydive", "call", "status"],
        ["skydive", "call", "list_monitors"],
        ["skydive", "guide", "--compact"],
        ["skydive", "prompt"],
        ["skydive", "detect"],
    ):
        proc = subprocess.run(argv, text=True, capture_output=True, timeout=20, shell=(os.name == "nt"))
        assert proc.returncode == 0, f"{argv} failed:\n{proc.stdout}\n{proc.stderr}"
    print("  [PASS] Universal `skydive` CLI on PATH (status, doctor, tools, call, guide, prompt, detect)")


def main() -> None:
    print("=== UNIVERSAL SKYDIVE ACCESS (v3.1) TESTS ===")
    test_paths_discovery()
    test_daemon_security_and_rest_api()
    test_stdio_proxy_profiles()
    test_connectors_isolated_temp_home()
    test_cli_end_to_end()
    print("ALL UNIVERSAL ACCESS TESTS PASSED!")


if __name__ == "__main__":
    main()

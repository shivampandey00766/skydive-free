# Connecting Any Coding Agent or App to Skydive

Skydive exposes **three universal interfaces** from **one shared local daemon** (`127.0.0.1:47622`):

1. **MCP `stdio` proxy (`skydive mcp`)** — Best for almost every MCP-compatible app. Zero secrets in config files, auto-starts the daemon, and works with `--profile full` (61 tools) or `--profile core` (16 tools).
2. **Universal CLI (`skydive call` / `skydive guide`)** — Best for terminal agents without built-in MCP (like **Pi**), shell scripts, or ad-hoc automation.
3. **Streamable HTTP `/mcp` + REST JSON `/api/*`** — Best for custom HTTP agents or apps that prefer URL endpoints with bearer authentication.

> **No API keys are required by Skydive.** You only need whichever AI tool or free tier you already use.

---

## 1. Freebuff (CLI & Desktop — Free)

**Automatic:**
```powershell
skydive connect freebuff
```
This backs up and merges `%USERPROFILE%\.agents\mcp.json` and writes `%USERPROFILE%\.agents\skills\skydive\SKILL.md`.

**Manual (Freebuff Desktop):**
1. Open Freebuff Desktop.
2. Click the **Settings gear icon** on the far-left vertical icon rail (4th icon from the top, below the 4-squares grid).
3. Go to **MCP → Add server**, paste the snippet below (or use [freebuff_mcp_config.json](../freebuff_mcp_config.json)), and save:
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
4. For smaller free models, add `"--profile", "core"` to `"args"` for the compact 16-tool pack.
5. **Zero-config alternative:** In Freebuff's **Code** mode, paste:
   ```text
   Connect to my local Skydive desktop controller by running "skydive guide" in your terminal, then use "skydive call" to inspect and control the screen.
   ```

---

## 2. Pi Coding Agent (`pi` — Free / BYOK)

Pi intentionally omits built-in MCP from its core and excels with skills + `bash`.

**Automatic:**
```powershell
skydive connect pi
```
Writes `%USERPROFILE%\.pi\agent\skills\skydive\SKILL.md` so Pi invokes `skydive call` directly through its built-in `bash` tool—no external npm MCP extension required. Restart Pi (or start a new session) and ask it to use the `skydive` skill.

---

## 3. OpenCode (Free / BYOK)

**Automatic:**
```powershell
skydive connect opencode
```

**Manual (`%USERPROFILE%\.config\opencode\opencode.jsonc`):**
```json
{
  "mcp": {
    "servers": {
      "antigravity-skydive": {
        "type": "local",
        "command": ["skydive", "mcp"],
        "disabled": false
      }
    }
  }
}
```
*(Add `"--profile", "core"` inside `"command"` when running smaller free models such as fast Flash models.)*

---

## 4. Google Antigravity

**Automatic:**
```powershell
skydive connect antigravity
```
**Manual (`%USERPROFILE%\.gemini\antigravity\mcp_config.json`):** Use the standard `mcpServers` block from [antigravity_mcp_snippet.json](../antigravity_mcp_snippet.json).

---

## 5. Claude Code

**Automatic:**
```powershell
skydive connect claude
```
Safely backs up and merges `%USERPROFILE%\.claude.json` under `mcpServers`. Restart Claude Code after connecting.

---

## 6. Cursor

**Automatic:**
```powershell
skydive connect cursor
```
Safely backs up and merges `%USERPROFILE%\.cursor\mcp.json` under `mcpServers`. Reload Cursor or toggle the server in **Cursor Settings → MCP**.

---

## 7. OpenAI Codex

**Automatic:**
```powershell
skydive connect codex
```

**Manual (`%USERPROFILE%\.codex\config.toml`):**
```toml
# BEGIN antigravity-skydive
[mcp_servers.antigravity-skydive]
command = "skydive"
args = ["mcp"]
# END antigravity-skydive
```

---

## 8. Gemini CLI

**Automatic:**
```powershell
skydive connect gemini
```
Safely backs up and merges `%USERPROFILE%\.gemini\settings.json` under `mcpServers`.

---

## 9. Any Other Terminal Agent (No MCP Needed)

If your coding agent can run shell commands, you don't need any config file at all. Run:
```powershell
skydive prompt --copy
```
Paste that line into the agent:
```text
Connect to my local Skydive desktop controller by running "skydive guide" in your terminal, then use "skydive call" to inspect and control the screen.
```

---

## 10. Direct HTTP / Streamable MCP API (Custom Integrations)

The shared daemon publishes its port, URL, and dynamic session bearer token to `logs/daemon.json`.

**PowerShell example (REST JSON API):**
```powershell
$d = Get-Content .\logs\daemon.json | ConvertFrom-Json
$h = @{ Authorization = "Bearer $($d.token)" }
Invoke-RestMethod "$($d.url)/api/status" -Headers $h
Invoke-RestMethod -Method Post "$($d.url)/api/tools/list_windows" -Headers $h -Body '{}' -ContentType 'application/json'
```

**Python example (Streamable HTTP `/mcp`):**
```python
import json, httpx
from pathlib import Path

info = json.loads(Path("logs/daemon.json").read_text())
headers = {
    "Authorization": f"Bearer {info['token']}",
    "Content-Type": "application/json",
    "Accept": "application/json, text/event-stream",
}
resp = httpx.post(
    info["mcp_url"],
    headers=headers,
    json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
    trust_env=False,
)
print(resp.json())
```

---

## Disconnecting & Backups

Every connector creates a timestamped backup (`<filename>.skydive.YYYYMMDD_HHMMSS.bak`) before editing your config. To remove only Skydive cleanly:
```powershell
skydive connect freebuff --uninstall
skydive connect all --uninstall
```

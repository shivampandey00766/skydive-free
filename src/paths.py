"""Portable path & executable discovery for Antigravity Skydive.

Removes hardcoded machine/version paths so Skydive works cleanly across PCs
and can be invoked from any coding agent, terminal, or launcher script.
"""

from __future__ import annotations

import os
import re
import shutil
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
LOGS_DIR = PROJECT_ROOT / "logs"
LOGS_DIR.mkdir(parents=True, exist_ok=True)

DAEMON_FILE = LOGS_DIR / "daemon.json"
DEFAULT_DAEMON_HOST = "127.0.0.1"
DEFAULT_DAEMON_PORT = int(os.environ.get("SKYDIVE_PORT", "47622"))

FALLBACK_CUA_DRIVER = Path.home() / (
    r".cua-driver\packages\releases\0.16.0-x86_64-pc-windows-msvc\cua-driver.exe"
)


def _version_sort_key(path: Path) -> tuple[int, ...]:
    nums = re.findall(r"\d+", path.parent.name)
    return tuple(int(n) for n in nums) if nums else (0,)


def resolve_cua_driver_exe() -> Path:
    """Locate cua-driver executable via env var, PATH, or latest local release."""
    env_override = os.environ.get("SKYDIVE_CUA_DRIVER", "").strip()
    if env_override:
        p = Path(env_override).expanduser()
        if p.exists():
            return p

    on_path = shutil.which("cua-driver") or shutil.which("cua-driver.exe")
    if on_path:
        return Path(on_path)

    releases_dir = Path.home() / ".cua-driver" / "packages" / "releases"
    if releases_dir.is_dir():
        candidates = list(releases_dir.glob("*/cua-driver.exe")) + list(
            releases_dir.glob("*/cua-driver")
        )
        candidates = [c for c in candidates if c.is_file()]
        if candidates:
            candidates.sort(key=_version_sort_key, reverse=True)
            return candidates[0]

    return FALLBACK_CUA_DRIVER


def resolve_python_exe() -> Path:
    """Return the console Python executable running Skydive (avoids pythonw.exe)."""
    exe = Path(sys.executable)
    if exe.name.lower() == "pythonw.exe":
        console = exe.with_name("python.exe")
        if console.exists():
            return console
    return exe


def resolve_pythonw_exe() -> Path:
    """Return windowless pythonw.exe for GUI/daemon launches if available."""
    py = resolve_python_exe()
    pyw = py.with_name("pythonw.exe")
    return pyw if pyw.exists() else py


def resolve_scripts_dir() -> Path:
    """Return the Python Scripts dir (typically on PATH) for installing shims."""
    py = resolve_python_exe()
    scripts = py.parent / "Scripts"
    if scripts.is_dir():
        return scripts
    return Path.home() / ".local" / "bin"


def resolve_skydive_cmd() -> str:
    """Return the command name/path agents should invoke for Skydive CLI."""
    found = shutil.which("skydive")
    if found:
        return "skydive"
    shim = resolve_scripts_dir() / ("skydive.cmd" if os.name == "nt" else "skydive")
    if shim.exists():
        return str(shim)
    return f'"{resolve_python_exe()}" "{PROJECT_ROOT / "src" / "cli.py"}"'

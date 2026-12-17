"""Filesystem, package and runtime path resolution for the Mozaik MCP server."""

from __future__ import annotations

import os
import sys
import tempfile
from functools import lru_cache
from pathlib import Path

APP_VERSION = "1.0.0"
SERVER_NAME = "mozaik"


def _env_path(name: str) -> Path | None:
    value = os.environ.get(name)
    return Path(value).expanduser().resolve() if value else None


def is_frozen() -> bool:
    return bool(getattr(sys, "frozen", False))


def entry_dir() -> Path:
    if is_frozen():
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def package_root() -> Path | None:
    override = _env_path("MOZAIK_MCP_PACKAGE_DIR")
    if override:
        return override
    candidates: list[Path] = []
    if is_frozen():
        candidates.append(Path(sys.executable).resolve().parent.parent)
    else:
        here = Path(__file__).resolve()
        for parent in here.parents:
            candidates.append(parent / "dist" / "MozaikUnlock")
    for candidate in candidates:
        if (candidate / "Start-Mozaik-Unlocked.ps1").is_file():
            return candidate.resolve()
    return None


def app_dir() -> Path:
    override = _env_path("MOZAIK_MCP_APP_DIR")
    if override:
        return override
    root = package_root()
    if root and (root / "App" / "Mozaik.exe").is_file():
        return (root / "App").resolve()
    # Development fallback: the working Mozaik copy.
    repo = Path(__file__).resolve().parents[2]
    return (repo / "Mozaik-copy").resolve()


def runtime_root() -> Path | None:
    override = _env_path("MOZAIK_MCP_RUNTIME_ROOT")
    if override:
        return override
    root = package_root()
    if root and (root / "Runtime" / "dotnet.exe").is_file():
        return (root / "Runtime").resolve()
    return None


def launcher_script() -> Path:
    override = _env_path("MOZAIK_MCP_LAUNCHER_SCRIPT")
    if override:
        return override
    root = package_root()
    if root:
        return root / "Start-Mozaik-Unlocked.ps1"
    repo = Path(__file__).resolve().parents[2]
    return repo / "dist" / "MozaikUnlock" / "Start-Mozaik-Unlocked.ps1"


def jobs_root() -> Path:
    override = _env_path("MOZAIK_MCP_JOBS_DIR")
    if override:
        return override
    return app_dir() / "Jobs"


def local_app_data() -> Path:
    base = os.environ.get("LOCALAPPDATA") or os.environ.get("TEMP") or str(Path.home())
    return Path(base) / "MozaikMcp"


def data_root() -> Path:
    override = _env_path("MOZAIK_MCP_DATA_DIR")
    return override or local_app_data()


def log_dir() -> Path:
    override = _env_path("MOZAIK_MCP_LOG_DIR")
    return override or data_root() / "logs"


def backup_dir() -> Path:
    override = _env_path("MOZAIK_MCP_BACKUP_DIR")
    return override or data_root() / "backups"


def screen_dir() -> Path:
    override = _env_path("MOZAIK_MCP_SCREEN_DIR")
    if override:
        return override
    return Path(tempfile.gettempdir()) / "MozaikMcp" / "screens"


def audit_enabled() -> bool:
    return os.environ.get("MOZAIK_MCP_DISABLE_AUDIT", "").strip().lower() not in ("1", "true", "yes")


def audit_retention_days() -> int:
    try:
        return max(1, int(os.environ.get("MOZAIK_MCP_AUDIT_RETENTION_DAYS", "14")))
    except ValueError:
        return 14


def backup_retention_days() -> int:
    try:
        return max(1, int(os.environ.get("MOZAIK_MCP_BACKUP_RETENTION_DAYS", "30")))
    except ValueError:
        return 30


def backup_keep_count() -> int:
    try:
        return max(1, int(os.environ.get("MOZAIK_MCP_BACKUP_KEEP_COUNT", "20")))
    except ValueError:
        return 20


def desktop_name() -> str:
    return os.environ.get("MOZAIK_MCP_DESKTOP_NAME") or "MozaikAppMcpHidden"


def worker_command() -> list[str]:
    """Command prefix that starts this application in worker mode."""
    if is_frozen():
        return [str(Path(sys.executable).resolve()), "--worker"]
    return [sys.executable, str(Path(__file__).resolve().parent.parent / "server.py"), "--worker"]


def app_info() -> dict:
    root = package_root()
    return {
        "serverVersion": APP_VERSION,
        "serverName": SERVER_NAME,
        "packageRoot": str(root) if root else None,
        "appDir": str(app_dir()),
        "runtimeRoot": str(runtime_root()) if runtime_root() else None,
        "launcherScript": str(launcher_script()),
    }

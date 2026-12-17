"""Local JSONL audit logging and automatic backups."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import threading
import time
import uuid
from pathlib import Path

from . import paths

_MAX_AUDIT_STR = 600


def _safe_scalar(v):
    if v is None or isinstance(v, (bool, int, float)):
        return v
    if isinstance(v, str) and len(v) <= _MAX_AUDIT_STR:
        return v
    return None


_SAFE_ARG_KEYS = {
    "session_id", "task_id", "job_id", "run_id", "mode", "online", "window_hwnd", "window_title",
    "process_name", "image_path", "path", "dest_path", "output_path", "destination", "format",
    "unit", "action", "kind", "document", "startup_timeout_sec", "wait_sec", "timeout_sec",
    "count", "max_width", "subtype", "operation", "direction",
}


class AuditLogger:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.enabled = paths.audit_enabled()
        self.dir = paths.log_dir()
        try:
            self.dir.mkdir(parents=True, exist_ok=True)
        except Exception:
            pass
        if self.enabled:
            self._prune()

    def _prune(self) -> None:
        cutoff = time.time() - paths.audit_retention_days() * 86400
        try:
            for p in self.dir.glob("audit-*.jsonl"):
                try:
                    if p.stat().st_mtime < cutoff:
                        p.unlink()
                except OSError:
                    pass
        except Exception:
            pass

    def log(self, tool: str, session_id: str | None, task_id: str | None, arguments: dict,
            outcome: str, duration_ms: float, error: dict | None = None) -> None:
        if not self.enabled:
            return
        safe_args = {}
        if isinstance(arguments, dict):
            for k, v in arguments.items():
                if k in _SAFE_ARG_KEYS:
                    sv = _safe_scalar(v)
                    if sv is not None:
                        safe_args[k] = sv
                elif k in ("params", "options", "changes", "text", "notes", "prompt", "content"):
                    safe_args[f"{k}Keys"] = list(v.keys()) if isinstance(v, dict) else None
        rec = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime()),
            "tool": tool,
            "sessionId": session_id,
            "taskId": task_id,
            "outcome": outcome,
            "durationMs": round(float(duration_ms), 1),
            "args": safe_args,
        }
        if error:
            rec["error"] = {
                "code": error.get("code"),
                "message": str(error.get("message", ""))[:500],
            }
        line = json.dumps(rec, ensure_ascii=False, default=str) + "\n"
        filename = self.dir / ("audit-" + time.strftime("%Y%m%d") + ".jsonl")
        with self._lock:
            try:
                self.dir.mkdir(parents=True, exist_ok=True)
                with open(filename, "a", encoding="utf-8") as f:
                    f.write(line)
            except Exception:
                pass


def _slug(value: str) -> str:
    value = re.sub(r"[^A-Za-z0-9._-]+", "_", value).strip("_") or "item"
    digest = hashlib.sha1(value.encode("utf-8", "replace")).hexdigest()[:8]
    return (value[:60] + "-" + digest) if len(value) > 60 or value != re.sub(r"[^A-Za-z0-9._-]+", "_", value) else value


def _prune_object_dir(obj_dir: Path) -> None:
    cutoff = time.time() - paths.backup_retention_days() * 86400
    entries = sorted([p for p in obj_dir.iterdir() if p.is_dir()], key=lambda p: p.stat().st_mtime, reverse=True)
    keep = paths.backup_keep_count()
    for idx, entry in enumerate(entries):
        try:
            if idx >= keep or entry.stat().st_mtime < cutoff:
                shutil.rmtree(entry, ignore_errors=True)
        except OSError:
            pass


class BackupManager:
    def __init__(self) -> None:
        self.root = paths.backup_dir()
        self.root.mkdir(parents=True, exist_ok=True)
        self._prune_all()

    def _prune_all(self) -> None:
        try:
            cutoff = time.time() - paths.backup_retention_days() * 86400
            for kind_dir in self.root.iterdir():
                if not kind_dir.is_dir():
                    continue
                for obj_dir in kind_dir.iterdir():
                    if not obj_dir.is_dir():
                        continue
                    _prune_object_dir(obj_dir)
                # Remove empty kind directories.
                try:
                    if not any(kind_dir.iterdir()):
                        kind_dir.rmdir()
                except OSError:
                    pass
        except Exception:
            pass

    def backup_paths(self, kind: str, key: str, source_paths: list[str | Path], label: str | None = None) -> dict:
        existing = [Path(p) for p in source_paths if p and Path(p).exists()]
        if not existing:
            return {"created": False, "reason": "no source files exist", "backupPath": None}
        stamp = time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6]
        obj_dir = self.root / _slug(kind) / _slug(key)
        dest = obj_dir / (stamp + ("-" + _slug(label) if label else ""))
        dest.mkdir(parents=True, exist_ok=True)
        copied = []
        for idx, src in enumerate(existing):
            name = src.name or f"item{idx}"
            if src.is_dir():
                target = dest / name
                shutil.copytree(src, target, dirs_exist_ok=True)
                copied.append({"source": str(src), "kind": "directory"})
            else:
                target = dest / name
                # Avoid collision if two files share a name from different roots.
                if target.exists():
                    target = dest / f"{idx}-{name}"
                shutil.copy2(src, target)
                copied.append({"source": str(src), "kind": "file"})
        manifest = {
            "createdAt": time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime()),
            "kind": kind,
            "key": key,
            "sources": copied,
        }
        try:
            (dest / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass
        _prune_object_dir(obj_dir)
        return {"created": True, "backupPath": str(dest), "items": copied}

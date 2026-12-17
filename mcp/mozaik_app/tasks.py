"""Background task handles for long-running Mozaik operations."""

from __future__ import annotations

import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable


class TaskCancelled(Exception):
    pass


class TaskContext:
    def __init__(self, task: "TaskRecord"):
        self.task = task

    @property
    def cancel_event(self) -> threading.Event:
        return self.task.cancel_event

    def check_cancel(self) -> None:
        if self.task.cancel_event.is_set():
            raise TaskCancelled()

    def update(self, progress: float | None = None, message: str | None = None) -> None:
        if progress is not None:
            try:
                p = float(progress)
            except Exception:
                p = None
            if p is not None:
                self.task.progress = max(0.0, min(1.0, p))
        if message is not None:
            self.task.message = message


@dataclass
class TaskRecord:
    id: str
    session_id: str
    kind: str
    description: str
    status: str = "running"
    progress: float | None = 0.0
    message: str | None = None
    result: Any = None
    error: dict | None = None
    created_at: float = field(default_factory=time.time)
    started_at: float = field(default_factory=time.time)
    finished_at: float | None = None
    cancel_event: threading.Event = field(default_factory=threading.Event)
    cancel_requested: bool = False
    thread: threading.Thread | None = None

    def to_public(self) -> dict:
        return {
            "taskId": self.id,
            "sessionId": self.session_id,
            "kind": self.kind,
            "description": self.description,
            "status": self.status,
            "progress": self.progress,
            "message": self.message,
            "cancelRequested": self.cancel_requested,
            "result": self.result,
            "error": self.error,
            "createdAt": _iso(self.created_at),
            "startedAt": _iso(self.started_at),
            "finishedAt": _iso(self.finished_at),
        }


def _iso(ts: float | None) -> str | None:
    if ts is None:
        return None
    return time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(ts))


class TaskManager:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._tasks: dict[str, TaskRecord] = {}

    def start(self, session_id: str, kind: str, description: str,
              fn: Callable[..., Any], *args: Any, **kwargs: Any) -> TaskRecord:
        with self._lock:
            running = [t for t in self._tasks.values() if t.session_id == session_id and t.status == "running"]
            if running:
                raise RuntimeError(f"a long-running task is already active for this session: {running[0].id}")
            tid = "tsk_" + uuid.uuid4().hex[:16]
            task = TaskRecord(id=tid, session_id=session_id, kind=kind, description=description)
            self._tasks[tid] = task

        ctx = TaskContext(task)

        def run() -> None:
            try:
                task.started_at = time.time()
                ctx.check_cancel()
                result = fn(ctx, *args, **kwargs)
                with self._lock:
                    task.result = result
                    task.message = task.message or "completed"
                    task.progress = 1.0
                    task.status = "succeeded"
            except TaskCancelled:
                with self._lock:
                    task.status = "cancelled"
                    task.message = "cancelled"
                    task.error = {"code": "task_cancelled", "message": "task cancelled"}
            except Exception as ex:
                with self._lock:
                    task.status = "failed"
                    task.message = task.message or "failed"
                    task.error = {"code": getattr(ex, "code", "task_failed"), "message": str(ex), "details": getattr(ex, "details", {}) or {}}
            finally:
                with self._lock:
                    task.finished_at = time.time()

        thread = threading.Thread(target=run, name=f"mozaik-task-{tid}", daemon=True)
        task.thread = thread
        thread.start()
        return task

    def get(self, session_id: str, task_id: str) -> TaskRecord:
        with self._lock:
            task = self._tasks.get(str(task_id))
            if not task or task.session_id != session_id:
                raise KeyError(f"task not found in this session: {task_id}")
            return task

    def wait(self, session_id: str, task_id: str, timeout_sec: float = 30.0) -> TaskRecord:
        task = self.get(session_id, task_id)
        limit = min(max(0.0, float(timeout_sec)), 110.0)
        if task.thread is not None:
            task.thread.join(timeout=limit)
        return self.get(session_id, task_id)

    def cancel(self, session_id: str, task_id: str) -> TaskRecord:
        task = self.get(session_id, task_id)
        with self._lock:
            if task.status == "running":
                task.cancel_requested = True
                task.cancel_event.set()
                task.message = "cancellation requested"
        return self.get(session_id, task_id)

    def list(self, session_id: str) -> list[TaskRecord]:
        with self._lock:
            return [t for t in self._tasks.values() if t.session_id == session_id]

    def drop_session(self, session_id: str) -> None:
        with self._lock:
            for task in list(self._tasks.values()):
                if task.session_id == session_id:
                    task.cancel_event.set()
            for tid in [k for k, v in self._tasks.items() if v.session_id == session_id]:
                self._tasks.pop(tid, None)

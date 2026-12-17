"""Worker transport and session lifecycle for the Mozaik MCP server."""

from __future__ import annotations

import ctypes
import json
import os
import queue
import shutil
import subprocess
import sys
import threading
import time
import uuid
from ctypes import wintypes
from dataclasses import dataclass, field
from pathlib import Path

from . import paths


class RpcError(RuntimeError):
    def __init__(self, code: str, message: str, details: dict | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}

    def as_dict(self) -> dict:
        return {"code": self.code, "message": self.message, "details": self.details}


class _StartupInfo(ctypes.Structure):
    _fields_ = [
        ("cb", wintypes.DWORD), ("lpReserved", wintypes.LPWSTR), ("lpDesktop", wintypes.LPWSTR), ("lpTitle", wintypes.LPWSTR),
        ("dwX", wintypes.DWORD), ("dwY", wintypes.DWORD), ("dwXSize", wintypes.DWORD), ("dwYSize", wintypes.DWORD),
        ("dwXCountChars", wintypes.DWORD), ("dwYCountChars", wintypes.DWORD), ("dwFillAttribute", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD), ("wShowWindow", wintypes.WORD), ("cbReserved2", wintypes.WORD),
        ("lpReserved2", ctypes.c_void_p), ("hStdInput", wintypes.HANDLE), ("hStdOutput", wintypes.HANDLE), ("hStdError", wintypes.HANDLE),
    ]


class _ProcessInfo(ctypes.Structure):
    _fields_ = [("hProcess", wintypes.HANDLE), ("hThread", wintypes.HANDLE), ("dwProcessId", wintypes.DWORD), ("dwThreadId", wintypes.DWORD)]


user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
user32.CreateDesktopW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR, ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p]
user32.CreateDesktopW.restype = wintypes.HANDLE
user32.OpenDesktopW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
user32.OpenDesktopW.restype = wintypes.HANDLE
user32.CloseDesktop.argtypes = [wintypes.HANDLE]
user32.CloseDesktop.restype = wintypes.BOOL
kernel32.CreateProcessW.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR, ctypes.c_void_p, ctypes.c_void_p, wintypes.BOOL, wintypes.DWORD, ctypes.c_void_p, wintypes.LPCWSTR, ctypes.POINTER(_StartupInfo), ctypes.POINTER(_ProcessInfo)]
kernel32.CreateProcessW.restype = wintypes.BOOL
kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
kernel32.WaitForSingleObject.restype = wintypes.DWORD
kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
kernel32.GetExitCodeProcess.restype = wintypes.BOOL
kernel32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
kernel32.TerminateProcess.restype = wintypes.BOOL
kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
kernel32.CloseHandle.restype = wintypes.BOOL

DESKTOP_ALL_ACCESS = 0x000F01FF
CREATE_NO_WINDOW = 0x08000000


class WorkerClient:
    """JSON-line RPC client over an anonymous pipe pair to a worker process."""

    def __init__(self, mode: str, desktop_name: str | None, log_path: Path):
        self.mode = mode
        self.desktop_name = desktop_name
        self.log_path = Path(log_path)
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._queue: queue.Queue = queue.Queue()
        self._closed = False
        self._next_id = 0
        self._desktop_handle = None
        self._hprocess = None
        self._popen = None
        self._log_file = None
        self._stdin = None
        self._stdout = None
        self._stderr_file = None
        self._start_stdout_reader()
        self.pid = None
        self._spawn()
        self.pid = self._popen.pid if self._popen is not None else None

    # -- spawn ---------------------------------------------------------------
    def _spawn(self) -> None:
        command = paths.worker_command()
        cwd = str(paths.entry_dir())
        env = os.environ.copy()
        if self.mode == "hidden":
            self._spawn_hidden(command, cwd, env)
        else:
            self._spawn_visible(command, cwd, env)

    def _spawn_visible(self, command: list[str], cwd: str, env: dict) -> None:
        self._log_file = open(self.log_path, "ab", buffering=0)
        self._popen = subprocess.Popen(
            command,
            cwd=cwd,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=self._log_file,
            creationflags=CREATE_NO_WINDOW,
            bufsize=0,
        )
        self._stdin = self._popen.stdin
        self._stdout = self._popen.stdout
        threading.Thread(target=self._reader, name="mozaik-mcp-worker-reader", daemon=True).start()

    def _spawn_hidden(self, command: list[str], cwd: str, env: dict) -> None:
        name = self.desktop_name or paths.desktop_name()
        hdesk = user32.CreateDesktopW(name, None, None, 0, DESKTOP_ALL_ACCESS, None)
        if not hdesk:
            hdesk = user32.OpenDesktopW(name, 0, False, DESKTOP_ALL_ACCESS)
        if not hdesk:
            raise RpcError("hidden_desktop_unavailable", f"could not create or open hidden desktop {name!r} (winerr={ctypes.get_last_error()})")
        self._desktop_handle = hdesk
        stdin_r, stdin_w = os.pipe()
        stdout_r, stdout_w = os.pipe()
        import msvcrt

        for fd in (stdin_r, stdout_w):
            os.set_handle_inheritable(msvcrt.get_osfhandle(fd), True)
        err_fd = os.open(str(self.log_path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o666)
        os.set_handle_inheritable(msvcrt.get_osfhandle(err_fd), True)
        si = _StartupInfo()
        si.cb = ctypes.sizeof(_StartupInfo)
        si.lpDesktop = name
        si.dwFlags = 0x00000100 | 0x00000001  # STARTF_USESTDHANDLES | STARTF_USESHOWWINDOW
        si.wShowWindow = 0
        si.hStdInput = msvcrt.get_osfhandle(stdin_r)
        si.hStdOutput = msvcrt.get_osfhandle(stdout_w)
        si.hStdError = msvcrt.get_osfhandle(err_fd)
        pi = _ProcessInfo()
        cmdline = subprocess.list2cmdline(command + ["--desktop-name", name])
        ok = kernel32.CreateProcessW(
            None,
            ctypes.create_unicode_buffer(cmdline),
            None,
            None,
            True,
            CREATE_NO_WINDOW,
            None,
            cwd,
            ctypes.byref(si),
            ctypes.byref(pi),
        )
        last_error = ctypes.get_last_error()
        # Child-side handles are inherited; close our copies.
        for fd in (stdin_r, stdout_w, err_fd):
            try:
                os.close(fd)
            except OSError:
                pass
        if not ok:
            for fd in (stdin_w, stdout_r):
                try:
                    os.close(fd)
                except OSError:
                    pass
            user32.CloseDesktop(hdesk)
            self._desktop_handle = None
            raise RpcError("worker_start_failed", f"CreateProcessW failed for hidden worker (winerr={last_error})")
        kernel32.CloseHandle(pi.hThread)
        self._hprocess = pi.hProcess
        self.pid = int(pi.dwProcessId)
        self._stdin = os.fdopen(stdin_w, "wb", buffering=0)
        self._stdout = os.fdopen(stdout_r, "rb", buffering=0)
        threading.Thread(target=self._reader, name="mozaik-mcp-worker-reader", daemon=True).start()

    def _start_stdout_reader(self) -> None:
        pass

    def _reader(self) -> None:
        try:
            while True:
                line = self._stdout.readline()
                if not line:
                    break
                try:
                    self._queue.put(json.loads(line.decode("utf-8")))
                except Exception as ex:
                    self._queue.put({"id": None, "error": {"code": "bad_worker_response", "message": str(ex)}})
        finally:
            self._queue.put(None)

    # -- rpc -----------------------------------------------------------------
    def request(self, method: str, params: dict | None = None, timeout: float = 120.0) -> dict:
        with self._lock:
            if self._closed:
                raise RpcError("worker_closed", "worker process is not running")
            self._next_id += 1
            rid = self._next_id
            payload = {"id": rid, "method": method, "params": params or {}}
            try:
                self._stdin.write((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
                self._stdin.flush()
            except Exception as ex:
                self._closed = True
                raise RpcError("worker_write_failed", f"{type(ex).__name__}: {ex}") from ex
            deadline = time.time() + max(0.5, float(timeout))
            while True:
                remaining = deadline - time.time()
                if remaining <= 0:
                    raise RpcError("worker_timeout", f"worker method {method!r} timed out after {timeout}s")
                try:
                    msg = self._queue.get(timeout=min(0.5, remaining))
                except queue.Empty:
                    if not self.is_alive():
                        raise RpcError("worker_exited", f"worker exited while waiting for {method!r}")
                    continue
                if msg is None:
                    self._closed = True
                    raise RpcError("worker_exited", f"worker exited while waiting for {method!r}")
                if msg.get("id") != rid:
                    continue
                if "error" in msg:
                    err = msg["error"] or {}
                    raise RpcError(err.get("code", "worker_error"), err.get("message", "worker error"), err.get("details"))
                return msg.get("result", {})

    def is_alive(self) -> bool:
        if self._closed:
            return False
        if self._popen is not None:
            return self._popen.poll() is None
        if self._hprocess:
            return kernel32.WaitForSingleObject(self._hprocess, 0) == 0x102  # WAIT_TIMEOUT
        return False

    def close(self, timeout: float = 5.0) -> None:
        if self._closed:
            self._cleanup_handles()
            return
        try:
            if self._stdin is not None:
                self._stdin.close()
        except Exception:
            pass
        deadline = time.time() + max(0.5, float(timeout))
        while time.time() < deadline and self.is_alive():
            time.sleep(0.1)
        if self.is_alive():
            if self._popen is not None:
                try:
                    self._popen.terminate()
                    self._popen.wait(timeout=3)
                except Exception:
                    try:
                        self._popen.kill()
                    except Exception:
                        pass
            elif self._hprocess:
                kernel32.TerminateProcess(self._hprocess, 1)
                kernel32.WaitForSingleObject(self._hprocess, 3000)
        self._closed = True
        self._cleanup_handles()

    def _cleanup_handles(self) -> None:
        for attr in ("_stdout", "_stdin"):
            obj = getattr(self, attr, None)
            if obj is not None:
                try:
                    obj.close()
                except Exception:
                    pass
                setattr(self, attr, None)
        if self._log_file is not None:
            try:
                self._log_file.close()
            except Exception:
                pass
            self._log_file = None
        if self._hprocess:
            try:
                kernel32.CloseHandle(self._hprocess)
            except Exception:
                pass
            self._hprocess = None
        if self._desktop_handle:
            try:
                user32.CloseDesktop(self._desktop_handle)
            except Exception:
                pass
            self._desktop_handle = None

    def terminate(self) -> None:
        if self._popen is not None:
            try:
                self._popen.kill()
            except Exception:
                pass
        elif self._hprocess:
            kernel32.TerminateProcess(self._hprocess, 1)
        self._closed = True
        self._cleanup_handles()


@dataclass
class Session:
    id: str
    mode: str
    online: bool
    attached: bool
    worker: WorkerClient
    created_at: float
    screen_dir: Path
    launcher_log: str | None = None
    session_dir: Path | None = None
    job_title: str | None = None
    closed: bool = False
    last_job_name: str | None = None

    def to_public(self) -> dict:
        procs = getattr(self.worker, "pid", None)
        return {
            "sessionId": self.id,
            "mode": self.mode,
            "online": self.online,
            "attached": self.attached,
            "workerPid": procs,
            "createdAt": time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(self.created_at)),
            "currentJob": self.job_title,
            "launcherLog": self.launcher_log,
        }


class SessionManager:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._session: Session | None = None

    @property
    def current(self) -> Session | None:
        with self._lock:
            if self._session and not self._session.closed:
                return self._session
            return None

    def new_id(self) -> str:
        return "ses_" + uuid.uuid4().hex[:16]

    def _worker_log(self, tag: str) -> Path:
        logs = paths.log_dir()
        logs.mkdir(parents=True, exist_ok=True)
        return logs / f"worker-{tag}-{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}.log"

    def start(self, mode: str = "hidden", online: bool = False, attached: bool = False,
              startup_timeout: float = 180.0) -> Session:
        mode = (mode or "hidden").lower()
        if mode not in ("hidden", "visible", "attach"):
            raise RpcError("invalid_mode", "mode must be 'hidden', 'visible' or 'attach'")
        if mode == "attach":
            attached = True
            mode = "visible"
        with self._lock:
            if self._session and not self._session.closed:
                raise RpcError("session_exists", f"an active session already exists: {self._session.id}", {"sessionId": self._session.id})
            tag = "hidden" if mode == "hidden" else "visible"
            worker = None
            try:
                worker = WorkerClient(mode, paths.desktop_name() if mode == "hidden" else None, self._worker_log(tag))
                if attached:
                    # Attach requires an already-running visible Mozaik on the worker desktop.
                    status = worker.request("wait_main_window", {"timeout_sec": 4.0}, timeout=10)
                    if not status.get("ok"):
                        raise RpcError("no_app_window", "no running Mozaik window was found to attach", {"windows": status.get("windows", [])})
                    launcher_log = None
                else:
                    launch = worker.request(
                        "launch_app",
                        {
                            "launcher_script": str(paths.launcher_script()),
                            "app_dir": str(paths.app_dir()),
                            "runtime_root": str(paths.runtime_root()) if paths.runtime_root() else None,
                            "offline": not online,
                            "visible": mode == "visible",
                            "working_dir": str(paths.package_root() or paths.app_dir().parent),
                        },
                        timeout=30,
                    )
                    launcher_log = launch.get("launcherLog")
                    status = worker.request("wait_main_window", {"timeout_sec": float(startup_timeout)}, timeout=startup_timeout + 30)
                    if not status.get("ok"):
                        details = {
                            "windows": status.get("windows", []),
                            "launcher": status.get("launcher", {}),
                            "launcherLog": launcher_log,
                            "mode": mode,
                            "online": online,
                        }
                        try:
                            worker.request("close_app", {"wait_sec": 8}, timeout=25)
                        except Exception:
                            pass
                        worker.close()
                        code = "startup_timeout" if status.get("error") == "startup_timeout" else (status.get("error") or "startup_failed")
                        raise RpcError(code, f"Mozaik did not reach its main window ({code})", details)
                sid = self.new_id()
                screen_dir = paths.screen_dir() / sid
                screen_dir.mkdir(parents=True, exist_ok=True)
                session = Session(
                    id=sid, mode=mode, online=bool(online), attached=bool(attached), worker=worker,
                    created_at=time.time(), screen_dir=screen_dir, launcher_log=launcher_log,
                    session_dir=paths.screen_dir() / sid,
                    job_title=status.get("mainWindow", {}).get("title"),
                )
                self._session = session
                return session
            except Exception:
                if worker is not None:
                    try:
                        worker.close()
                    except Exception:
                        pass
                raise

    def require(self, session_id: str) -> Session:
        with self._lock:
            if not self._session or self._session.closed:
                raise RpcError("no_session", "no active Mozaik session; call start_session or attach_session first")
            if self._session.id != session_id:
                raise RpcError("wrong_session", f"session_id does not match the active session ({self._session.id})")
            return self._session

    def close(self, session_id: str, wait_sec: float = 30.0, save_hook=None) -> dict:
        with self._lock:
            sess = self.require(session_id)
            result = {"sessionId": sess.id, "closed": True, "attached": sess.attached}
            try:
                if not sess.attached:
                    if save_hook is not None:
                        save_hook(sess)
                    closed = sess.worker.request("close_app", {"wait_sec": float(wait_sec)}, timeout=max(30.0, wait_sec + 25))
                    result["appClose"] = closed
                    if not closed.get("ok") and closed.get("error") == "action_required":
                        # Keep the session alive so the model can resolve the dialog.
                        raise RpcError("action_required", closed.get("message", "unknown dialog requires action"), {"windows": closed.get("windows", [])})
                sess.closed = True
                try:
                    sess.worker.close()
                except Exception:
                    pass
                if sess.session_dir and sess.session_dir.exists():
                    shutil.rmtree(sess.session_dir, ignore_errors=True)
                self._session = None
                return result
            except RpcError:
                raise
            except Exception:
                try:
                    sess.worker.terminate()
                except Exception:
                    pass
                sess.closed = True
                self._session = None
                raise

    def shutdown(self, save_hook=None) -> None:
        with self._lock:
            sess = self._session
            if not sess or sess.closed:
                return
            try:
                if not sess.attached:
                    if save_hook is not None:
                        try:
                            save_hook(sess)
                        except Exception:
                            pass
                    try:
                        sess.worker.request("close_app", {"wait_sec": 15.0}, timeout=45)
                    except Exception:
                        try:
                            sess.worker.request("close_app", {"wait_sec": 5.0}, timeout=20)
                        except Exception:
                            pass
                try:
                    sess.worker.close()
                except Exception:
                    pass
                if sess.session_dir and sess.session_dir.exists():
                    shutil.rmtree(sess.session_dir, ignore_errors=True)
            finally:
                sess.closed = True
                self._session = None

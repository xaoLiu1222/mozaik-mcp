"""Internal UIA worker process for Mozaik MCP.

The worker runs on the desktop it will control (hidden or the interactive desktop),
reads JSON-line RPC requests on stdin and writes one JSON-line response per request.
It never speaks MCP itself.
"""

from __future__ import annotations

import ctypes
import json
import os
import subprocess
import sys
import time
import traceback
from ctypes import wintypes

from . import control as C
from . import paths


def _current_desktop_name() -> str:
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    user32.GetThreadDesktop.argtypes = [wintypes.DWORD]
    user32.GetThreadDesktop.restype = wintypes.HANDLE
    user32.GetUserObjectInformationW.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPWSTR, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
    user32.GetUserObjectInformationW.restype = wintypes.BOOL
    kernel32.GetCurrentThreadId.restype = wintypes.DWORD
    hdesk = user32.GetThreadDesktop(kernel32.GetCurrentThreadId())
    if not hdesk:
        return ""
    buf = ctypes.create_unicode_buffer(256)
    needed = wintypes.DWORD()
    if not user32.GetUserObjectInformationW(hdesk, 2, buf, 512, ctypes.byref(needed)):
        return ""
    return buf.value


def _powershell() -> str:
    return os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "WindowsPowerShell", "v1.0", "powershell.exe")


def _find_button(hwnd: int, aids: list[str], names: list[str]) -> bool:
    for aid in aids:
        try:
            found = C.find_elements_impl(window_hwnd=hwnd, control_type="Button", automation_id=aid, max_results=2)
            if found:
                C.invoke_op(node_id=found[0]["id"])
                return True
        except Exception:
            pass
    for name in names:
        try:
            found = C.find_elements_impl(window_hwnd=hwnd, control_type="Button", name=name, max_results=2)
            if found:
                C.invoke_op(node_id=found[0]["id"])
                return True
        except Exception:
            pass
    return False


def _tail(path: str | None, limit: int = 4000) -> str:
    if not path or not os.path.exists(path):
        return ""
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            text = f.read()
        return text[-limit:]
    except Exception:
        return ""


_KnownInfoTitles = {"Notice", "Done.", "Success", "Finished"}
_KnownDecisionTitles = {"Save", "Save?", "Save Changes", "Save Changes?"}
_UnknownTitles = set()


class WorkerState:
    def __init__(self) -> None:
        self.launcher_proc: subprocess.Popen | None = None
        self.launcher_log: str | None = None
        self.launcher_started: float | None = None
        self.mode: str = "visible"

    def launch_app(self, launcher_script: str, app_dir: str, runtime_root: str | None,
                   offline: bool, visible: bool, working_dir: str | None, extra_args: list[str] | None = None) -> dict:
        if self.launcher_proc is not None and self.launcher_proc.poll() is None:
            raise RuntimeError("a launcher process is already running in this worker")
        args = [_powershell(), "-NoLogo", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", launcher_script]
        if app_dir:
            args += ["-AppDir", app_dir]
        if runtime_root:
            args += ["-RuntimeRoot", runtime_root]
        if offline:
            args.append("-Offline")
        if visible:
            args.append("-Distribution")
        if extra_args:
            args += [str(x) for x in extra_args]
        log_dir = paths.log_dir()
        log_dir.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%d-%H%M%S")
        log_path = str(log_dir / f"mcp-launcher-{stamp}-{os.getpid()}.log")
        log_file = open(log_path, "w", encoding="utf-8")
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        proc = subprocess.Popen(
            args,
            cwd=working_dir or os.path.dirname(launcher_script),
            stdin=subprocess.DEVNULL,
            stdout=log_file,
            stderr=subprocess.STDOUT,
            creationflags=flags,
            close_fds=True,
        )
        log_file.close()
        self.launcher_proc = proc
        self.launcher_log = log_path
        self.launcher_started = time.time()
        self.mode = "hidden" if not visible else "visible"
        return {"launcherPid": proc.pid, "launcherLog": log_path, "args": args[1:]}

    def launch_status(self) -> dict:
        proc = self.launcher_proc
        if proc is None:
            return {"running": False, "exitCode": None, "logPath": self.launcher_log, "logTail": _tail(self.launcher_log)}
        code = proc.poll()
        return {"running": code is None, "exitCode": code, "logPath": self.launcher_log, "logTail": _tail(self.launcher_log)}

    def wait_main_window(self, timeout_sec: float = 120.0, allow_minimized: bool = True) -> dict:
        deadline = time.time() + max(1.0, float(timeout_sec))
        last_windows: list[dict] = []
        while time.time() < deadline:
            wins = C.visible_windows()
            last_windows = wins
            mains = [w for w in wins if (w.get("title") or "").startswith("Mozaik Enterprise")]
            if mains:
                return {"ok": True, "mainWindow": mains[0], "windows": wins, "launcher": self.launch_status()}
            # If the launcher failed, stop waiting unless an app window is visible.
            st = self.launch_status()
            if not st["running"] and not any(w.get("process", "").lower() == "mozaik.exe" for w in wins):
                return {"ok": False, "error": "launcher_exited", "windows": wins, "launcher": st}
            time.sleep(0.5)
        return {
            "ok": False,
            "error": "startup_timeout",
            "windows": last_windows,
            "launcher": self.launch_status(),
        }

    def close_app(self, wait_sec: float = 30.0) -> dict:
        deadline = time.time() + max(2.0, float(wait_sec))
        while time.time() < deadline:
            wins = [w for w in C.visible_windows() if w.get("process", "").lower() in ("mozaik.exe", "optimize.exe")]
            if not wins:
                break
            # Close main windows first, then dialogs on subsequent passes.
            for w in list(wins):
                title = w.get("title") or ""
                if title.startswith("Mozaik Enterprise") or title.startswith("Optimize!"):
                    try:
                        C.close_window_op(window_hwnd=w["hwnd"])
                    except Exception:
                        pass
            time.sleep(0.5)
            wins = [w for w in C.visible_windows() if w.get("process", "").lower() in ("mozaik.exe", "optimize.exe")]
            for w in list(wins):
                title = w.get("title") or ""
                if title.startswith("Mozaik Enterprise") or title.startswith("Optimize!"):
                    continue
                if title in _KnownInfoTitles:
                    _find_button(w["hwnd"], ["OK_Button"], ["OK"])
                elif title in _KnownDecisionTitles:
                    if not _find_button(w["hwnd"], ["Yes_Button"], ["Yes"]):
                        _find_button(w["hwnd"], ["OK_Button"], ["OK"])
                elif title == "Job Recovery":
                    _find_button(w["hwnd"], ["OK_Button"], ["OK"])
                elif title:
                    # Unknown dialog: leave it open for the model to resolve via ui_*.
                    return {
                        "ok": False,
                        "closed": False,
                        "error": "action_required",
                        "windows": wins,
                        "message": f"unknown dialog encountered while closing: {title!r}",
                    }
        wins = [w for w in C.visible_windows() if w.get("process", "").lower() in ("mozaik.exe", "optimize.exe")]
        terminated = False
        if wins:
            # Owned sessions must close; terminate only the target processes that remain.
            pids = sorted({int(w["pid"]) for w in wins})
            terminated = True
            for pid in pids:
                _terminate_pid(pid)
            time.sleep(1.0)
        launcher = self.launch_status()
        if self.launcher_proc is not None and self.launcher_proc.poll() is None:
            try:
                self.launcher_proc.wait(timeout=20)
            except Exception:
                pass
            launcher = self.launch_status()
        wins_after = [w for w in C.visible_windows() if w.get("process", "").lower() in ("mozaik.exe", "optimize.exe")]
        return {
            "ok": not wins_after,
            "closed": not wins_after,
            "windows": wins_after,
            "launcher": launcher,
            "terminated": terminated,
        }


def _terminate_pid(pid: int) -> None:
    try:
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        h = k.OpenProcess(0x0001, False, int(pid))
        if h:
            k.TerminateProcess(h, 1)
            k.CloseHandle(h)
    except Exception:
        pass


def _all_windows() -> list[dict]:
    class _Rect(ctypes.Structure):
        _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long), ("right", ctypes.c_long), ("bottom", ctypes.c_long)]

    u = ctypes.WinDLL("user32", use_last_error=True)
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    u.IsWindowVisible.argtypes = [wintypes.HWND]
    u.IsWindowVisible.restype = wintypes.BOOL
    u.IsWindowEnabled.argtypes = [wintypes.HWND]
    u.IsWindowEnabled.restype = wintypes.BOOL
    u.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    u.GetWindowThreadProcessId.restype = wintypes.DWORD
    u.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    u.GetWindowTextW.restype = ctypes.c_int
    u.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    u.GetClassNameW.restype = ctypes.c_int
    u.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(_Rect)]
    u.GetWindowRect.restype = wintypes.BOOL
    PROC_QUERY = 0x1000
    k.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k.OpenProcess.restype = wintypes.HANDLE
    k.CloseHandle.argtypes = [wintypes.HANDLE]
    k.CloseHandle.restype = wintypes.BOOL
    k.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
    k.QueryFullProcessImageNameW.restype = wintypes.BOOL
    out = []
    PROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def cb(hwnd, lparam):
        pid = wintypes.DWORD()
        u.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        pname = ""
        h = k.OpenProcess(PROC_QUERY, False, pid.value)
        if h:
            try:
                buf = ctypes.create_unicode_buffer(1024); size = wintypes.DWORD(len(buf))
                if k.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
                    import os as _os
                    pname = _os.path.basename(buf.value)
            finally:
                k.CloseHandle(h)
        if pname.lower() not in ("mozaik.exe", "optimize.exe"):
            return True
        title = ctypes.create_unicode_buffer(512); u.GetWindowTextW(hwnd, title, 512)
        cls = ctypes.create_unicode_buffer(256); u.GetClassNameW(hwnd, cls, 256)
        r = _Rect(); u.GetWindowRect(hwnd, ctypes.byref(r))
        out.append({"hwnd": int(hwnd), "pid": int(pid.value), "process": pname, "title": title.value, "class": cls.value,
                    "visible": bool(u.IsWindowVisible(hwnd)), "enabled": bool(u.IsWindowEnabled(hwnd)),
                    "rect": [r.left, r.top, r.right, r.bottom]})
        return True
    u.EnumWindows(PROC(cb), 0)
    return out


def _dispatch(state: WorkerState, method: str, params: dict) -> dict:
    p = params or {}
    if method == "list_all_windows":
        return {"ok": True, "windows": _all_windows()}
    if method == "foreground":
        u = ctypes.WinDLL("user32")
        u.GetForegroundWindow.restype = wintypes.HWND
        return {"ok": True, "foreground": int(u.GetForegroundWindow() or 0), "desktop": _current_desktop_name()}
    if method == "list_windows":
        return C.list_windows_op()
    if method == "get_tree":
        return C.get_tree_op(**p)
    if method == "find_elements":
        return C.find_elements_op(**p)
    if method == "find_descendants":
        found = C.find_descendants_impl(**p)
        return {"ok": True, "count": len(found), "elements": found}
    if method == "get_state":
        return C.get_state_op(**p)
    if method == "invoke":
        return C.invoke_op(**p)
    if method == "set_value":
        return C.set_value_op(**p)
    if method == "toggle":
        return C.toggle_op(**p)
    if method == "select":
        return C.select_op(**p)
    if method == "expand":
        return C.expand_op(**p)
    if method == "collapse":
        return C.collapse_op(**p)
    if method == "close_window":
        return C.close_window_op(**p)
    if method == "wait_for":
        return C.wait_for_op(**p)
    if method == "menu_command":
        return C.menu_command_op(**p)
    if method == "focus":
        return C.focus_op(**p)
    if method == "legacy_default":
        return C.legacy_default_op(**p)
    if method == "legacy_info":
        return C.legacy_info_op(**p)
    if method == "window_state":
        return C.window_state_op(**p)
    if method == "screenshot":
        return C.screenshot_op(**p)
    if method == "input":
        return C.input_op(**p)
    if method == "get_desktop":
        return {"ok": True, "desktop": _current_desktop_name()}
    if method == "launch_app":
        return state.launch_app(**p)
    if method == "wait_main_window":
        return state.wait_main_window(**p)
    if method == "close_app":
        return state.close_app(**p)
    if method == "launcher_status":
        return state.launch_status()
    if method == "ping":
        return {"ok": True, "pid": os.getpid(), "desktop": _current_desktop_name()}
    raise ValueError(f"unknown worker method: {method}")


def main(desktop_name: str | None = None) -> int:
    try:
        import comtypes

        comtypes.CoInitialize()
    except Exception:
        pass
    if desktop_name:
        actual = _current_desktop_name()
        if actual.lower() != desktop_name.lower():
            print(f"[mozaik-mcp worker] desktop mismatch: expected={desktop_name!r} actual={actual!r}", file=sys.stderr, flush=True)
            return 3
    state = WorkerState()
    inp = sys.stdin.buffer
    out = sys.stdout.buffer
    while True:
        line = inp.readline()
        if not line:
            break
        try:
            req = json.loads(line.decode("utf-8"))
        except Exception as ex:
            out.write((json.dumps({"id": None, "error": {"code": "bad_request", "message": str(ex)}}) + "\n").encode("utf-8"))
            out.flush()
            continue
        rid = req.get("id")
        method = req.get("method", "")
        params = req.get("params") or {}
        try:
            result = _dispatch(state, method, params)
            resp = {"id": rid, "result": result}
        except Exception as ex:
            code = "ui_error" if isinstance(ex, C.ControlError) else "worker_error"
            resp = {
                "id": rid,
                "error": {
                    "code": code,
                    "message": f"{type(ex).__name__}: {ex}",
                    "details": {"traceback": traceback.format_exc()[-4000:]},
                },
            }
        try:
            out.write((json.dumps(resp, ensure_ascii=False, default=str) + "\n").encode("utf-8"))
            out.flush()
        except Exception:
            break
    return 0

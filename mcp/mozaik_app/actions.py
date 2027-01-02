"""Semantic operations for the Mozaik application, driven through an isolated UIA worker."""

from __future__ import annotations

import json
import os
import re
import shutil
import time
import xml.etree.ElementTree as ET
from collections import deque
from pathlib import Path
from typing import Any

from . import paths
from .audit import BackupManager
from .contracts import ActionRequiredError, AppError
from .sessions import RpcError, Session
from .tasks import TaskCancelled, TaskContext

BACKUPS = BackupManager()

_MAIN_PREFIX = "Mozaik Enterprise"
_OPT_PREFIX = "Optimize!"
_IGNORE_TITLES = {"Text Input", "Tooltip", "Hidden Window", "MediaContextNotificationWindow"}
_IGNORE_CLASSES = {"UAC_InputIndicatorOverlayWnd", "UAC Input Indicator"}
_IGNORE_PROCESSES = {"ciceroUIWndFrame", "msctfime ui", "ime"}


# ---------------------------------------------------------------------------
# Low-level worker helpers
# ---------------------------------------------------------------------------

def wreq(session: Session, method: str, timeout: float = 120.0, **params: Any) -> Any:
    return session.worker.request(method, params, timeout=timeout)


def ui_result(session: Session, method: str, timeout: float = 120.0, **params: Any) -> dict:
    res = wreq(session, method, timeout=timeout, **params)
    if isinstance(res, dict) and "ok" in res:
        res = dict(res)
        res.pop("ok", None)
    return res


def windows(session: Session) -> list[dict]:
    return wreq(session, "list_windows", timeout=30).get("windows", [])


def main_window(session: Session) -> dict | None:
    for w in windows(session):
        if (w.get("title") or "").startswith(_MAIN_PREFIX) and w.get("process", "").lower() == "mozaik.exe":
            return w
    return None


def optimize_window(session: Session) -> dict | None:
    for w in windows(session):
        if w.get("process", "").lower() == "optimize.exe" and (w.get("title") or "").startswith(_OPT_PREFIX):
            return w
    return None


def parse_job_name(title: str | None) -> str | None:
    if not title:
        return None
    m = re.search(r"\(Job:(.*)\)\s*$", title)
    return m.group(1).strip() if m else None


def sync_job(session: Session) -> str | None:
    mw = main_window(session)
    if not mw:
        session.job_title = None
        return None
    name = parse_job_name(mw.get("title"))
    session.job_title = name
    if name:
        session.last_job_name = name
    return name


def is_hidden(session: Session) -> bool:
    return session.mode == "hidden" and not session.attached


def _excluded_window(w: dict, *, allow_untitled: bool = False) -> bool:
    title = (w.get("title") or "").strip()
    cls = (w.get("class") or "").strip().lower()
    proc = (w.get("process") or "").strip().lower()
    if not title and not allow_untitled:
        return True
    if w.get("class") in _IGNORE_CLASSES or cls in _IGNORE_CLASSES:
        return True
    if title in _IGNORE_TITLES:
        return True
    if proc not in ("mozaik.exe", "optimize.exe"):
        return True
    if title.startswith(_MAIN_PREFIX) or title.startswith(_OPT_PREFIX):
        return True
    return False


def _ignore_window(w: dict) -> bool:
    return _excluded_window(w)


def _dialog_candidates(session: Session) -> list[dict]:
    """Dialog-like target windows, including untitled/localized modal dialogs."""
    return [w for w in windows(session) if not _excluded_window(w, allow_untitled=True)]


def other_windows(session: Session, *, allow_titles: set[str] | None = None,
                  allow_prefixes: tuple[str, ...] = ()) -> list[dict]:
    allow_titles = allow_titles or set()
    out = []
    for w in windows(session):
        if _ignore_window(w):
            continue
        title = w.get("title") or ""
        if title in allow_titles:
            continue
        if any(title.startswith(p) for p in allow_prefixes):
            continue
        out.append(w)
    return out


def _dialog_payload(session: Session, win: dict, message: str | None = None) -> tuple[dict, str | None, list]:
    controls = []
    msg = message
    try:
        tree = wreq(session, "get_tree", timeout=20, window_hwnd=str(win["hwnd"]), max_depth=8, max_nodes=180)
        for n in tree.get("nodes", []):
            ct = n.get("control_type") or ""
            if ct in ("Button", "Edit", "CheckBox", "RadioButton", "ComboBox", "ListItem", "TabItem", "MenuItem", "Text"):
                controls.append({
                    "id": n.get("id"),
                    "controlType": ct,
                    "name": n.get("name") or "",
                    "automationId": n.get("automation_id") or "",
                    "enabled": n.get("enabled"),
                })
                if n.get("automation_id") in ("MessageTextBox", "Message_TextBox") and msg is None:
                    try:
                        msg = wreq(session, "get_state", timeout=10, node_id=n.get("id")).get("value")
                    except Exception:
                        pass
    except Exception:
        pass
    image_path = None
    try:
        image_path = str(session.screen_dir / f"dialog-{win.get('hwnd', 'window')}.png")
        shot = wreq(session, "screenshot", timeout=30, image_path=image_path, max_width=1600)
        if shot.get("blank"):
            image_path = None
    except Exception:
        image_path = None
    dialog = {
        "title": win.get("title") or "",
        "hwnd": str(win.get("hwnd")),
        "process": win.get("process") or "",
        "message": msg,
    }
    return dialog, image_path, controls


def action_required(session: Session, win: dict, message: str | None = None) -> ActionRequiredError:
    dialog, image_path, controls = _dialog_payload(session, win, message=message)
    return ActionRequiredError(
        dialog.get("message") or f"unexpected dialog requires action: {dialog.get('title')}",
        dialog,
        image_path=image_path,
        controls=controls,
    )


def dismiss_notices(session: Session, max_rounds: int = 8) -> list[str]:
    """Auto-dismiss informational Notice dialogs. Returns their message texts."""
    messages: list[str] = []
    for _ in range(max_rounds):
        found = False
        for w in windows(session):
            if (w.get("title") or "") != "Notice":
                continue
            msg = None
            try:
                tree = wreq(session, "get_tree", timeout=15, window_hwnd=str(w["hwnd"]), max_depth=5, max_nodes=60)
                edit = next((n for n in tree.get("nodes", []) if n.get("automation_id") == "MessageTextBox"), None)
                if edit:
                    msg = wreq(session, "get_state", timeout=10, node_id=edit["id"]).get("value")
                button = next((n for n in tree.get("nodes", []) if n.get("automation_id") == "OK_Button"), None)
                if button:
                    wreq(session, "invoke", timeout=15, node_id=button["id"])
            except Exception:
                pass
            if msg is not None:
                messages.append(str(msg))
            found = True
            time.sleep(0.25)
            break
        if not found:
            break
    return messages


def _first_button(session: Session, hwnd: str, aids: tuple[str, ...], names: tuple[str, ...]) -> str | None:
    for aid in aids:
        els = find_elements(session, window_hwnd=hwnd, control_type="Button", automation_id=aid, max_results=2)
        if els:
            return els[0].get("id")
    for name in names:
        els = find_elements(session, window_hwnd=hwnd, control_type="Button", name=name, max_results=2)
        if els:
            return els[0].get("id")
    return None


_INFO_PROMPT_TITLES = ("Notice", "Done.", "Success", "Finished")


def _dismiss_info_prompt(session: Session, win: dict) -> tuple[bool, str | None]:
    msg = None
    edit = find_elements(session, window_hwnd=str(win["hwnd"]), automation_id="MessageTextBox", max_results=1)
    if edit:
        try:
            msg = wreq(session, "get_state", timeout=10, node_id=edit[0]["id"]).get("value")
        except Exception:
            pass
    button = _first_button(session, str(win["hwnd"]), ("OK_Button",), ("OK",))
    if not button:
        return False, msg
    invoke(session, button)
    return True, msg


def _handle_info_prompts_once(session: Session) -> tuple[list[str], bool]:
    messages: list[str] = []
    for w in windows(session):
        if (w.get("title") or "").strip() not in _INFO_PROMPT_TITLES:
            continue
        ok, msg = _dismiss_info_prompt(session, w)
        if msg is not None:
            messages.append(str(msg))
        if ok:
            time.sleep(0.25)
            return messages, True
    return messages, False


def handle_info_prompts(session: Session, max_rounds: int = 12) -> list[str]:
    """Dismiss informational prompts only. Save/Warning/unknown dialogs stay untouched."""
    messages: list[str] = []
    for _ in range(max_rounds):
        batch, handled = _handle_info_prompts_once(session)
        messages.extend(batch)
        if not handled:
            break
    return messages


def handle_auto_prompts(session: Session, max_rounds: int = 12) -> list[str]:
    """Auto-handle informational notices and auto-save prompts (Yes), returning messages.

    Unknown dialogs are deliberately left untouched for the caller to surface as action_required.
    """
    messages: list[str] = []
    for _ in range(max_rounds):
        batch, handled_info = _handle_info_prompts_once(session)
        if handled_info:
            messages.extend(batch)
            continue
        found = False
        for w in windows(session):
            title = (w.get("title") or "").strip()
            if title in ("Save Changes?", "Save Changes", "Save?", "Save"):
                # Q14: auto-save when switching jobs or closing. Yes saves and lets the app continue/close.
                button = _first_button(session, str(w["hwnd"]), ("Yes_Button",), ("Yes",))
                if button:
                    invoke(session, button)
                    messages.append("auto-save: Save Changes? -> Yes")
                    found = True
                    time.sleep(0.35)
                    break
            if title == "Job Recovery":
                button = _first_button(session, str(w["hwnd"]), ("OK_Button",), ("OK",))
                if button:
                    invoke(session, button)
                    messages.append("job recovery acknowledged")
                    found = True
                    time.sleep(0.35)
                    break
        if not found:
            break
    return messages


def _drain_prompts(session: Session, quiet: float = 0.35, timeout: float = 4.0,
                   info_only: bool = False) -> list[str]:
    """Wait for the UI to settle with no newly appearing Notice/Done prompts.

    Mozaik may show 'Invalid Date Codes' asynchronously after Home loads. Clicking an
    action button while that modal is still open can leave the app with no visible
    window, so drain prompts immediately before invoking Home controls.

    info_only=True keeps the settle behaviour but never answers Save/Warning prompts;
    visible-only tools must use this so a leftover edit is not silently saved.
    """
    messages: list[str] = []
    started = time.time()
    quiet_since = time.time()
    while time.time() - started < timeout:
        if info_only:
            # Progress is tracked by the handled flag, not the message list: a
            # message-less Done./Success box is still a handled prompt.
            batch, handled = _handle_info_prompts_once(session)
            messages.extend(batch)
            if handled:
                quiet_since = time.time()
                continue
        else:
            got = handle_auto_prompts(session)
            if got:
                messages.extend(got)
                quiet_since = time.time()
                continue
        if time.time() - quiet_since >= quiet:
            break
        time.sleep(0.1)
    return messages


def wait_for_window(session: Session, predicate, timeout: float, *, handle_notices: bool = True) -> tuple[dict | None, list[str]]:
    messages: list[str] = []
    deadline = time.time() + float(timeout)
    while time.time() < deadline:
        # Resolve save/notice prompts before testing the predicate: Mozaik may show
        # "Save any Changes First?" alongside the Optimize material dialog, and the
        # dialog must not be interacted with until the save prompt is answered.
        if handle_notices:
            messages.extend(handle_auto_prompts(session))
        for w in windows(session):
            if predicate(w):
                return w, messages
        time.sleep(0.5)
    return None, messages


def wait_for_main(session: Session, timeout: float = 180.0) -> dict:
    w, _ = wait_for_window(session, lambda x: (x.get("title") or "").startswith(_MAIN_PREFIX) and x.get("process", "").lower() == "mozaik.exe", timeout)
    if not w:
        details = {"windows": windows(session)}
        try:
            details["launcher"] = wreq(session, "launcher_status", timeout=10)
        except Exception as ex:
            details["launcher_status_error"] = str(ex)
        raise AppError("startup_timeout", f"Mozaik main window did not appear within {timeout}s", details)
    dismiss_notices(session)
    sync_job(session)
    return w


def get_tree(session: Session, *, window_hwnd=None, window_title=None, process_name=None, max_depth: int = 14,
             max_nodes: int = 800, include_rect: bool = False) -> dict:
    return ui_result(session, "get_tree", timeout=60, window_hwnd=window_hwnd, window_title=window_title,
                     process_name=process_name, max_depth=int(max_depth), max_nodes=int(max_nodes), include_rect=bool(include_rect))


def find_elements(session: Session, **kwargs) -> list[dict]:
    kwargs.setdefault("max_results", 30)
    return ui_result(session, "find_elements", timeout=60, **kwargs).get("elements", [])


def invoke(session: Session, node_id: str) -> dict:
    return ui_result(session, "invoke", timeout=30, node_id=node_id)


def select(session: Session, node_id: str) -> dict:
    return ui_result(session, "select", timeout=30, node_id=node_id)


def set_value(session: Session, node_id: str, value: str) -> dict:
    return ui_result(session, "set_value", timeout=30, node_id=node_id, value=value)


def _require_main(session: Session, timeout: float = 15.0) -> dict:
    deadline = time.time() + float(timeout)
    while True:
        mw = main_window(session)
        if mw:
            return mw
        if time.time() >= deadline:
            break
        # Home may briefly recreate its main window after a category move.
        time.sleep(0.3)
    raise AppError("no_app_window", "Mozaik main window is not open in this session")


# ---------------------------------------------------------------------------
# App launch/close and dialogs
# ---------------------------------------------------------------------------

def launch_worker_app(session: Session, online: bool | None = None) -> dict:
    online = session.online if online is None else bool(online)
    visible = session.mode == "visible"
    launch = wreq(
        session, "launch_app", timeout=30,
        launcher_script=str(paths.launcher_script()),
        app_dir=str(paths.app_dir()),
        runtime_root=str(paths.runtime_root()) if paths.runtime_root() else None,
        offline=not online,
        visible=visible,
        working_dir=str(paths.package_root() or paths.app_dir().parent),
    )
    session.launcher_log = launch.get("launcherLog")
    return launch


def close_worker_app(session: Session, wait_sec: float = 30.0) -> dict:
    result = wreq(session, "close_app", timeout=max(35.0, wait_sec + 25), wait_sec=float(wait_sec))
    if not result.get("closed") and result.get("error") == "action_required":
        wins = other_windows(session)
        if wins:
            raise action_required(session, wins[0], result.get("message"))
        raise AppError("close_blocked", result.get("message") or "Mozaik did not close")
    if not result.get("closed"):
        raise AppError("close_failed", "Mozaik did not close", {"windows": result.get("windows", [])})
    return result


def ensure_stable_startup(session: Session, *, settle: float = 2.2) -> dict:
    """Handle first-run post-startup notices that make Mozaik close itself.

    On a fresh extraction the vendor app shows 'Invalid Date Codes' shortly after
    the main window appears. Clicking OK makes the app exit; a second launch is
    clean. This has to be absorbed during start_session before any tool uses the
    window.
    """
    if session.attached:
        return {"recovered": False, "notices": []}
    time.sleep(float(settle))
    notices = _drain_prompts(session, quiet=0.5, timeout=5.0)
    missing_since = None
    deadline = time.time() + 8.0
    while time.time() < deadline:
        if main_window(session):
            missing_since = None
        else:
            if missing_since is None:
                missing_since = time.time()
            elif time.time() - missing_since >= 1.0:
                break
        time.sleep(0.25)
    if main_window(session):
        notices.extend(_drain_prompts(session, quiet=0.35, timeout=2.0))
        time.sleep(0.5)
    if main_window(session):
        return {"recovered": False, "notices": notices}
    if not notices:
        raise AppError("startup_lost", "Mozaik main window disappeared during startup without a known notice",
                       {"windows": windows(session)})
    try:
        restart_owned_app(session)
    except Exception as ex:
        raise AppError("startup_recovery_failed", f"Mozaik closed after first-run notice and could not be relaunched: {ex}",
                       {"notices": notices})
    return {"recovered": True, "notices": notices}


def restart_owned_app(session: Session, *, online: bool | None = None, startup_retries: int = 1) -> dict:
    if session.attached:
        raise AppError("attached_session", "cannot restart an app instance owned by the user")
    last_error = None
    launch: dict = {}
    for attempt in range(startup_retries + 1):
        # attempt 0 closes the existing app; retries close the stuck startup process.
        close_worker_app(session, wait_sec=30 if attempt == 0 else 10)
        launch = launch_worker_app(session, online=online)
        if online is not None:
            session.online = bool(online)
        try:
            wait_for_main(session, timeout=180)
            if last_error is not None:
                launch["recovered"] = {"attempts": attempt + 1, "startupTimeout": last_error}
            return launch
        except AppError as ex:
            if ex.code != "startup_timeout" or attempt >= startup_retries:
                raise
            details = ex.details if isinstance(ex.details, dict) else {}
            wins = details.get("windows", [])
            launcher = details.get("launcher") or {}
            mozaik_windows = [w for w in wins if (w.get("process") or "").lower() == "mozaik.exe"]
            if not mozaik_windows and launcher.get("running"):
                raise
            last_error = {
                "windows": [
                    {"title": w.get("title"), "class": w.get("class"), "process": w.get("process"), "pid": w.get("pid")}
                    for w in wins
                ],
                "launcher": launcher,
            }
    return launch


def require_visible_for_menu(session: Session, operation: str) -> None:
    if session.mode == "hidden":
        raise AppError(
            "requires_visible_session",
            f"{operation} needs an active interactive window for native menus; start a visible session for this operation",
            {"operation": operation, "currentMode": session.mode},
        )


def menu_command(session: Session, path: list[str], *, process_name: str | None = None,
                 window_title: str | None = None, window_hwnd: str | None = None,
                 async_dispatch: bool = False) -> dict:
    if session.mode == "hidden":
        raise AppError(
            "requires_visible_session",
            "native WPF menus cannot be opened on a non-interactive desktop; use a visible session for this menu command",
            {"path": path},
        )
    if async_dispatch:
        # Worker posts the menu sequence to a helper thread so a modal ShowDialog()
        # inside a menu Click handler cannot block the worker's RPC loop.
        return ui_result(session, "menu_command", timeout=15, path=path, process_name=process_name,
                         window_title=window_title, window_hwnd=window_hwnd, async_dispatch=True)
    return ui_result(session, "menu_command", timeout=40, path=path, process_name=process_name,
                     window_title=window_title, window_hwnd=window_hwnd)


# ---------------------------------------------------------------------------
# Session state
# ---------------------------------------------------------------------------

def read_license_summary() -> dict | None:
    path = Path(os.environ.get("APPDATA", "")) / "Mozaik" / "License.json"
    try:
        if not path.exists():
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
        return {
            "product": data.get("product"),
            "addons": data.get("addons", []),
            "expirationDate": data.get("expirationDate"),
            "accountName": data.get("accountName"),
        }
    except Exception:
        return None


def session_info(session: Session, tasks: list | None = None) -> dict:
    job = sync_job(session)
    mw = main_window(session)
    ow = optimize_window(session)
    status = None
    try:
        status = wreq(session, "launcher_status", timeout=10)
    except Exception:
        pass
    return {
        "sessionId": session.id,
        "mode": session.mode,
        "online": session.online,
        "attached": session.attached,
        "createdAt": time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(session.created_at)),
        "mainWindow": mw,
        "optimizeWindow": ow,
        "currentJob": job,
        "windows": windows(session),
        "launcher": status or {},
        "license": read_license_summary(),
        "tasks": [t.to_public() for t in (tasks or [])],
        "paths": paths.app_info(),
    }


# ---------------------------------------------------------------------------
# Jobs
# ---------------------------------------------------------------------------

def _read_versioned_xml(path: Path) -> ET.Element | None:
    try:
        raw = path.read_text(encoding="utf-8", errors="replace")
    except Exception:
        return None
    lines = raw.splitlines()
    # Mozaik stores a small version number on the first line before the XML document.
    for idx, line in enumerate(lines[:3]):
        if line.lstrip().startswith("<?xml"):
            raw = "\n".join(lines[idx:])
            break
    raw = raw.lstrip("\ufeff")
    try:
        return ET.fromstring(raw)
    except Exception:
        return None


def _safe_job_dir(name: str) -> Path:
    root = paths.jobs_root().resolve()
    target = (root / name).resolve()
    if target.parent != root:
        raise AppError("invalid_job_name", "job name resolves outside the Jobs directory", {"job": name})
    return target


def job_list_from_files() -> list[dict]:
    root = paths.jobs_root()
    out = []
    if not root.exists():
        return out
    for p in sorted(root.iterdir(), key=lambda x: x.name.lower()):
        if not p.is_dir():
            continue
        if not (p / "JobDat.dat").exists() and not (p / "JobParms.dat").exists():
            continue
        xml = _read_versioned_xml(p / "JobDat.dat")
        summary = {}
        if xml is not None:
            summary = {child.tag: (child.text or "").strip() for child in list(xml)[:12]}
        cat_el = xml.find("Category") if xml is not None else None
        category = (cat_el.text or "").strip() if cat_el is not None else ""
        out.append({
            "jobId": p.name,
            "name": p.name,
            "path": str(p),
            "category": category,
            "modifiedDate": summary.get("ModifiedDate"),
            "customerName": summary.get("CustomerName") or "",
            "jobOptionsCount": len(list(p.glob("*.opt"))),
        })
    return out


def list_jobs(session: Session, category: str = "all", query: str | None = None) -> dict:
    # Pure filesystem read: Home may be repainting after a category change, so do not
    # require the main window to be enumerable at this exact moment.
    current = sync_job(session)
    jobs = job_list_from_files()
    cat = (category or "all").strip().lower()
    if cat and cat != "all":
        jobs = [j for j in jobs if (j.get("category") or "").lower() == cat]
    if query:
        q = query.lower()
        jobs = [j for j in jobs if q in j["jobId"].lower()]
    return {"currentJob": current, "category": cat, "jobs": jobs}


def get_job(session: Session, job_id: str | None = None) -> dict:
    _require_main(session)
    current = sync_job(session)
    name = job_id or current
    if not name:
        raise AppError("no_job_open", "no current job is open and no job_id was supplied")
    jd = _safe_job_dir(name)
    if not jd.exists():
        raise AppError("job_not_found", f"job directory not found: {name}", {"available": [j["name"] for j in job_list_from_files()]})
    xml = _read_versioned_xml(jd / "JobDat.dat")
    fields = {}
    if xml is not None:
        fields = {child.tag: (child.text or "").strip() for child in list(xml)}
    files = []
    for p in sorted(jd.iterdir(), key=lambda x: x.name.lower()):
        if p.is_file():
            try:
                files.append({"name": p.name, "size": p.stat().st_size, "modifiedTime": p.stat().st_mtime})
            except OSError:
                pass
    optimize_files = []
    for p in sorted(jd.glob("*.opt")):
        m = re.match(r"^(.*)_Run(\d+)\.opt$", p.name, re.IGNORECASE)
        optimize_files.append({"file": p.name, "material": m.group(1) if m else None, "run": int(m.group(2)) if m else None,
                               "size": p.stat().st_size, "modifiedTime": p.stat().st_mtime})
    return {
        "jobId": name,
        "isCurrent": name == current,
        "path": str(jd),
        "fields": fields,
        "files": files,
        "optimizeRuns": optimize_files,
    }


def _open_job_row(session: Session, name: str) -> None:
    mw = _require_main(session)
    # Make sure the Home tab and Jobs grid are visible.
    home_tabs = find_elements(session, window_hwnd=str(mw["hwnd"]), automation_id="Home_TabItem", max_results=2)
    if home_tabs:
        try:
            select(session, home_tabs[0]["id"])
            time.sleep(0.4)
        except Exception:
            pass
    _select_all_jobs_tab(session, _require_main(session))
    tree = get_tree(session, window_hwnd=str(mw["hwnd"]), max_depth=18, max_nodes=1000)["nodes"]
    by_id = {n["id"]: n for n in tree}
    matches = [n for n in tree if n.get("control_type") == "Custom" and (n.get("name") or "").strip() == name]
    if not matches:
        available = []
        for n in tree:
            nm = (n.get("name") or "").strip()
            if n.get("control_type") == "Custom" and nm and nm not in available and not nm.startswith("u"):
                available.append(nm)
        raise AppError("job_not_found", f"job {name!r} is not present on the Home jobs grid", {"available": available[:30]})
    row = matches[0]
    parent = by_id.get(row.get("parent_id"))
    if not parent:
        raise AppError("ui_unavailable", "job row parent DataItem was not exposed by UIA")
    select(session, parent["id"])
    time.sleep(0.8)
    _drain_prompts(session)
    open_buttons = find_elements(session, window_hwnd=str(mw["hwnd"]), automation_id="Open_Button", max_results=2)
    if not open_buttons:
        raise AppError("ui_unavailable", "Open button not available after selecting the job row")
    invoke(session, open_buttons[0]["id"])
    deadline = time.time() + 45
    while time.time() < deadline:
        dismiss_notices(session)
        cur = sync_job(session)
        if cur == name:
            return
        unknown = other_windows(session)
        if unknown:
            raise action_required(session, unknown[0])
        time.sleep(0.5)
    raise AppError("job_open_timeout", f"job {name!r} did not open within 45s", {"windows": windows(session)})


def open_job(session: Session, job_id: str) -> dict:
    _require_main(session)
    current = sync_job(session)
    if current == job_id:
        return {"jobId": job_id, "opened": True, "alreadyOpen": True, "savedPrevious": False}
    saved = False
    if current:
        if session.attached:
            raise AppError("requires_unattached_session", "switching jobs in an attached session needs native File > Close Job; use an MCP-owned session")
        restart_owned_app(session)
        saved = True
    _open_job_row(session, job_id)
    return {"jobId": job_id, "opened": True, "alreadyOpen": False, "savedPrevious": saved}


def _relaunch_and_reopen(session: Session, reopen_job: str | None) -> None:
    restart_owned_app(session)
    if reopen_job:
        _open_job_row(session, reopen_job)


def save_job(session: Session, job_id: str | None = None) -> dict:
    _require_main(session)
    if session.attached:
        # Visible attached instance: try the native menu, which requires the user's window context.
        require_visible_for_menu(session, "save_job")
        menu_command(session, ["File", "Save"], window_hwnd=str(_require_main(session)["hwnd"]))
        return {"saved": True, "via": "native-menu"}
    current = sync_job(session)
    if not current:
        raise AppError("no_job_open", "no job is open to save")
    if job_id and job_id != current:
        raise AppError("job_mismatch", "job_id does not match the currently open job", {"currentJob": current})
    # Mozaik's hidden window does not expose native File > Save. Closing the owned
    # instance triggers its auto-save prompt (Save Changes? -> Yes) and lets the
    # launcher restore state safely.
    _relaunch_and_reopen(session, current)
    return {"saved": True, "jobId": current, "via": "close-relaunch"}


def close_job(session: Session) -> dict:
    _require_main(session)
    if session.attached:
        raise AppError("requires_unattached_session", "closing a job in an attached session needs native File > Close Job; use an MCP-owned session")
    current = sync_job(session)
    if not current:
        return {"closedJob": None, "alreadyAtHome": True}
    restart_owned_app(session)
    if sync_job(session) is not None:
        raise AppError("close_job_failed", "job is still open after closing and relaunching")
    return {"closedJob": current, "atHome": True}


_JOB_CATEGORIES = ("Active", "Completed", "Lost", "Trash")


def _canonical_category(category: str) -> str:
    c = (category or "").strip().lower()
    for name in _JOB_CATEGORIES:
        if name.lower() == c:
            return name
    raise AppError("invalid_job_category", f"category must be one of {list(_JOB_CATEGORIES)}", {"category": category})


def _job_category(job_id: str) -> str:
    root = _read_versioned_xml(_safe_job_dir(job_id) / "JobDat.dat")
    if root is None:
        return ""
    el = root.find("Category")
    return (el.text or "").strip() if el is not None else ""


def _select_home_category_tab(session: Session, mw: dict, category: str) -> None:
    tabs = find_elements(session, window_hwnd=str(mw["hwnd"]), control_type="TabItem", name=category, max_results=3)
    # "All" is not a valid JobDat category; callers use _select_all_jobs_tab for that.
    if tabs:
        select(session, tabs[0]["id"]); time.sleep(0.4)


def _choose_job_category(session: Session, dialog_hwnd: str, category: str) -> None:
    combo = find_elements(session, window_hwnd=dialog_hwnd, automation_id="Choices_ComboBox", max_results=2)
    if not combo:
        raise AppError("ui_unavailable", "Job Category combo box not found")
    cid = combo[0]["id"]
    wreq(session, "expand", timeout=15, node_id=cid)
    time.sleep(0.5)
    items = wreq(session, "find_descendants", timeout=15, parent_node_id=cid, control_type="ListItem", max_results=30).get("elements", [])
    item = next((i for i in items if (i.get("name") or "").strip().lower() == category.lower()), None)
    if not item:
        try:
            wreq(session, "collapse", timeout=10, node_id=cid)
        except Exception:
            pass
        raise AppError("category_not_available", f"category {category!r} is not available in the dialog",
                       {"available": [i.get("name") for i in items]})
    def apply_selection(selected: bool) -> bool:
        # WPF ComboBox popup items often need SelectionItem and then Invoke to commit.
        for method in ("select", "invoke"):
            try:
                wreq(session, method, timeout=15, node_id=item["id"])
                selected = True
            except Exception:
                pass
        return selected

    selected = apply_selection(False)
    if not selected:
        raise AppError("ui_unavailable", f"could not select category {category!r}")
    time.sleep(0.6)
    try:
        wreq(session, "collapse", timeout=10, node_id=cid)
    except Exception:
        pass
    time.sleep(0.6)


def _move_job_category(session: Session, job_id: str, target: str) -> dict:
    target = _canonical_category(target)
    jobs = job_list_from_files()
    if not any(j["name"] == job_id for j in jobs):
        raise AppError("job_not_found", f"job {job_id!r} was not found", {"available": [j["name"] for j in jobs]})
    old = _job_category(job_id)
    if old == target:
        return {"jobId": job_id, "oldCategory": old, "category": target, "moved": False}
    mw = _ensure_home(session)
    if old == "Trash":
        mw = _require_main(session)
        _select_home_category_tab(session, mw, "Trash")
    mw = _home_job_row(session, job_id, ensure_all=(old != "Trash"))
    _drain_prompts(session)
    buttons = find_elements(session, window_hwnd=str(mw["hwnd"]), automation_id="MoveToCategory_Button", max_results=2)
    if not buttons or not buttons[0].get("enabled"):
        raise AppError("ui_unavailable", "Move To Category button is not available for the selected job")
    invoke(session, buttons[0]["id"])
    dlg, _ = wait_for_window(session, lambda w: (w.get("title") or "") == "Job Category", 20)
    if not dlg:
        raise AppError("category_dialog_missing", "Job Category dialog did not appear", {"windows": windows(session)})
    _choose_job_category(session, str(dlg["hwnd"]), target)
    ok = find_elements(session, window_hwnd=str(dlg["hwnd"]), automation_id="OK_Button", max_results=2)
    if not ok:
        raise AppError("ui_unavailable", "Job Category OK button not found")
    invoke(session, ok[0]["id"])
    deadline = time.time() + 30
    messages = []
    while time.time() < deadline:
        messages.extend(handle_auto_prompts(session))
        now = _job_category(job_id)
        if now == target:
            messages.extend(_settle_job_action(session, seconds=1.0))
            # Home may briefly replace/repaint its main window while applying a category change.
            main_deadline = time.time() + 15
            while time.time() < main_deadline and not main_window(session):
                messages.extend(handle_auto_prompts(session))
                time.sleep(0.3)
            if not main_window(session):
                raise AppError("main_window_missing_after_category_change",
                               "Mozaik main window did not return after changing the job category",
                               {"windows": windows(session), "category": now})
            return {"jobId": job_id, "oldCategory": old, "category": target, "moved": True, "messages": messages}
        # The Job Category dialog may take a moment to close after OK; that is expected.
        unknown = [w for w in other_windows(session) if (w.get("title") or "") != "Job Category"]
        if unknown:
            raise action_required(session, unknown[0])
        time.sleep(0.6)
    raise AppError("job_category_timeout", f"job {job_id!r} category did not change to {target!r} within 30s",
                   {"currentCategory": _job_category(job_id), "windows": windows(session)})


# Observed confirmation for Trash > Delete on 15.0.7.0: a "Notice" dialog whose
# message is MozaikData.MessageBoxText.resx PermanentlyDeleteSelectedJobs (the
# row-select form; the single-job "PermanentlyDelete0" text is not what this path
# shows). Captured by the action_required payload in regression-20261224-104502-15472.
_PERMANENT_DELETE_CONFIRM = "Permanently delete selected jobs?"


def _is_expected_confirmation(message: object, expected: str) -> bool:
    """True when a dialog message is exactly the modelled confirmation text.

    The comparison is whitespace-insensitive so a wrapped MessageTextBox still
    matches, but it is otherwise exact: a Warning is never confirmed because it
    merely *mentions* the expected words.
    """
    def norm(value: object) -> str:
        return " ".join(str(value or "").split()).casefold()

    return norm(message) == norm(expected)


def _permanent_delete_from_trash(session: Session, job_id: str) -> dict:
    mw = _ensure_home(session)
    mw = _require_main(session)
    _select_home_category_tab(session, mw, "Trash")
    mw = _home_job_row(session, job_id, ensure_all=False)
    _drain_prompts(session)
    buttons = find_elements(session, window_hwnd=str(mw["hwnd"]), automation_id="Delete_Button", max_results=2)
    if not buttons or not buttons[0].get("enabled"):
        raise AppError("ui_unavailable", "Delete button is not available for the selected Trash job")
    invoke(session, buttons[0]["id"])
    deadline = time.time() + 30
    while time.time() < deadline:
        target = _safe_job_dir(job_id)
        if not target.exists():
            return {"removed": True}
        for w in windows(session):
            title = (w.get("title") or "").strip()
            if title.startswith("Mozaik Enterprise") or title.startswith("Optimize!"):
                continue
            if title in ("Notice", "Warning", "Confirm"):
                tree = get_tree(session, window_hwnd=str(w["hwnd"]), max_depth=6, max_nodes=100).get("nodes", [])
                msg_edit = next((n for n in tree if n.get("automation_id") in ("MessageTextBox", "Message_TextBox")), None)
                msg = None
                if msg_edit:
                    try:
                        msg = wreq(session, "get_state", timeout=10, node_id=msg_edit["id"]).get("value")
                    except Exception:
                        pass
                yes = next((n for n in tree if n.get("automation_id") in ("Yes_Button", "OK_Button")), None)
                # This is an irreversible delete: a prompt is answered only when its
                # message is exactly this tool's own confirmation (observed text; see
                # _PERMANENT_DELETE_CONFIRM). The match is on the message, not the title.
                if yes and _is_expected_confirmation(msg, _PERMANENT_DELETE_CONFIRM):
                    invoke(session, yes["id"])
                    time.sleep(0.6)
                    break
                raise action_required(session, w, msg)
            elif title == "Done.":
                handle_auto_prompts(session)
                break
            elif title:
                raise action_required(session, w)
        else:
            time.sleep(0.5)
            continue
        time.sleep(0.4)
    raise AppError("permanent_delete_failed", f"job {job_id!r} was not permanently removed from Trash", {"windows": windows(session)})


def delete_job(session: Session, job_id: str, permanent: bool = False) -> dict:
    """Back up a job and move it to Trash (or permanently delete it from Trash when permanent=True)."""
    _require_main(session)
    if not any(j["name"] == job_id for j in job_list_from_files()):
        raise AppError("job_not_found", f"job {job_id!r} was not found")
    backup = BACKUPS.backup_paths("job", job_id, [_safe_job_dir(job_id)])
    category = _job_category(job_id)
    messages = []
    if category != "Trash":
        moved = _move_job_category(session, job_id, "Trash")
        messages.extend(moved.get("messages", []))
        category = _job_category(job_id)
    if category != "Trash":
        raise AppError("delete_job_failed", f"job {job_id!r} was not moved to Trash", {"category": category})
    if not permanent:
        return {"deleted": True, "trashed": True, "jobId": job_id, "backup": backup, "messages": messages}
    removed = _permanent_delete_from_trash(session, job_id)
    if not removed.get("removed"):
        raise AppError("permanent_delete_failed", f"job {job_id!r} was not permanently deleted")
    return {"deleted": True, "permanent": True, "jobId": job_id, "backup": backup, "messages": messages}


def restore_job(session: Session, job_id: str, category: str = "Active") -> dict:
    """Restore a job from Trash to Active (default), Completed, or Lost."""
    target = _canonical_category(category)
    if target == "Trash":
        raise AppError("invalid_job_category", "restore target cannot be Trash")
    current = _job_category(job_id)
    if current != "Trash":
        raise AppError("job_not_in_trash", f"job {job_id!r} is not in Trash", {"category": current})
    result = _move_job_category(session, job_id, target)
    return {"restored": True, "jobId": job_id, "oldCategory": "Trash", "category": target,
            "messages": result.get("messages", [])}


def move_job_to_category(session: Session, job_id: str, category: str) -> dict:
    """Move a job to Active/Completed/Lost/Trash via Home > Move To Category; backs up when moving to Trash."""
    target = _canonical_category(category)
    if not any(j["name"] == job_id for j in job_list_from_files()):
        raise AppError("job_not_found", f"job {job_id!r} was not found")
    backup = None
    if target == "Trash" and _job_category(job_id) != "Trash":
        backup = BACKUPS.backup_paths("job", job_id, [_safe_job_dir(job_id)])
    result = _move_job_category(session, job_id, target)
    result["backup"] = backup
    return result


def _validate_new_job_name(name: str, *, allow_existing: bool = False) -> str:
    if not isinstance(name, str):
        raise AppError("invalid_job_name", "job name must be a string")
    n = name.strip()
    if not n:
        raise AppError("invalid_job_name", "job name cannot be empty")
    if len(n) > 100:
        raise AppError("invalid_job_name", "job name must be 100 characters or fewer")
    if any(ch in '<>:"/\\|?*' or ord(ch) < 32 for ch in n):
        raise AppError("invalid_job_name", "job name contains characters not allowed in a Windows folder name")
    if n.endswith("."):
        raise AppError("invalid_job_name", "job name cannot end with a period")
    if n.upper() in {"CON", "PRN", "AUX", "NUL", "COM1", "COM2", "COM3", "COM4", "COM5", "COM6", "COM7", "COM8", "COM9",
                     "LPT1", "LPT2", "LPT3", "LPT4", "LPT5", "LPT6", "LPT7", "LPT8", "LPT9"}:
        raise AppError("invalid_job_name", "job name is a reserved Windows device name")
    if not allow_existing:
        for j in job_list_from_files():
            if j["name"].casefold() == n.casefold():
                raise AppError("job_exists", f"a job named {n!r} already exists", {"jobId": j["jobId"]})
    return n


def _select_all_jobs_tab(session: Session, mw: dict) -> None:
    """Home can reopen on a filtered category (e.g. Active); switch to All for name lookups."""
    tabs = find_elements(session, window_hwnd=str(mw["hwnd"]), control_type="TabItem", name="All", max_results=3)
    if tabs:
        try:
            select(session, tabs[0]["id"]); time.sleep(0.4)
        except Exception:
            pass


def _ensure_home(session: Session) -> dict:
    if sync_job(session):
        close_job(session)
    mw = _require_main(session)
    home = find_elements(session, window_hwnd=str(mw["hwnd"]), automation_id="Home_TabItem", max_results=2)
    if home:
        select(session, home[0]["id"]); time.sleep(0.4)
    mw = _require_main(session)
    _select_all_jobs_tab(session, mw)
    _drain_prompts(session)
    return _require_main(session)


def _home_job_row(session: Session, job_id: str, timeout: float = 20.0, ensure_all: bool = True) -> dict:
    """Select a Home job row, waiting for the asynchronously populated grid."""
    deadline = time.time() + timeout
    last_tree: list[dict] = []
    mw = _require_main(session)
    if ensure_all:
        _select_all_jobs_tab(session, mw)
    while time.time() < deadline:
        mw = _require_main(session)
        last_tree = get_tree(session, window_hwnd=str(mw["hwnd"]), max_depth=18, max_nodes=1000)["nodes"]
        by_id = {n["id"]: n for n in last_tree}
        row = next((n for n in last_tree if n.get("control_type") == "Custom" and (n.get("name") or "").strip() == job_id), None)
        if row:
            parent = by_id.get(row.get("parent_id"))
            if parent:
                select(session, parent["id"]); time.sleep(0.6)
                return _require_main(session)
        handle_auto_prompts(session)
        time.sleep(0.5)
    raise AppError("job_not_found", f"job {job_id!r} is not present on the Home jobs grid", {"timeout": timeout})


def _fill_name_dialog(session: Session, name: str) -> None:
    dlg, msgs = wait_for_window(session, lambda w: (w.get("title") or "") == "Enter Name", 20)
    if not dlg:
        raise AppError("name_dialog_missing", "Enter Name dialog did not appear", {"windows": windows(session)})
    hwnd = str(dlg["hwnd"])
    inp = find_elements(session, window_hwnd=hwnd, automation_id="InputTextBox", max_results=2)
    if not inp:
        raise AppError("ui_unavailable", "Enter Name input field not found")
    wreq(session, "set_value", timeout=15, node_id=inp[0]["id"], value=name)
    time.sleep(0.2)
    ok = find_elements(session, window_hwnd=hwnd, automation_id="OK_Button", max_results=2)
    if not ok:
        raise AppError("ui_unavailable", "Enter Name OK button not found")
    invoke(session, ok[0]["id"])
    time.sleep(0.4)


def _wait_job_created(session: Session, job_id: str, timeout: float = 45) -> None:
    expected = _safe_job_dir(job_id)
    deadline = time.time() + timeout
    while time.time() < deadline:
        if expected.exists() and any(j["name"] == job_id for j in job_list_from_files()):
            return
        handle_auto_prompts(session)
        unknown = other_windows(session)
        if unknown:
            raise action_required(session, unknown[0])
        time.sleep(0.5)
    raise AppError("job_create_timeout", f"job {job_id!r} was not created within {timeout}s", {"windows": windows(session)})


def _settle_job_action(session: Session, seconds: float = 2.0) -> list[str]:
    """Dismiss completion/info prompts shown after create/copy/rename and return their messages."""
    messages: list[str] = []
    end = time.time() + seconds
    while time.time() < end:
        got = handle_auto_prompts(session)
        if got:
            messages.extend(got)
            time.sleep(0.3)
        else:
            time.sleep(0.2)
    messages.extend(handle_auto_prompts(session))
    return messages


def create_job(session: Session, name: str) -> dict:
    name = _validate_new_job_name(name)
    mw = _ensure_home(session)
    buttons: list[dict] = []
    deadline = time.time() + 15
    while time.time() < deadline:
        buttons = find_elements(session, window_hwnd=str(mw["hwnd"]), automation_id="NewJob_Button", max_results=2)
        if buttons and buttons[0].get("enabled"):
            break
        handle_auto_prompts(session)
        time.sleep(0.4)
    if not buttons:
        raise AppError("ui_unavailable", "New Job button not found on Home")
    _drain_prompts(session)
    invoke(session, buttons[0]["id"])
    _fill_name_dialog(session, name)
    _wait_job_created(session, name)
    # Mozaik opens the new job after creation.
    deadline = time.time() + 20
    opened = False
    while time.time() < deadline:
        if sync_job(session) == name:
            opened = True
            break
        handle_auto_prompts(session)
        unknown = other_windows(session)
        if unknown:
            raise action_required(session, unknown[0])
        time.sleep(0.4)
    return {"jobId": name, "name": name, "created": True, "opened": opened}


def copy_job(session: Session, job_id: str, new_name: str) -> dict:
    new_name = _validate_new_job_name(new_name)
    jobs = job_list_from_files()
    if not any(j["name"] == job_id for j in jobs):
        raise AppError("job_not_found", f"job {job_id!r} was not found", {"available": [j["name"] for j in jobs]})
    if job_id.casefold() == new_name.casefold():
        raise AppError("invalid_job_name", "new job name must differ from the source job")
    mw = _ensure_home(session)
    try:
        mw = _home_job_row(session, job_id)
    except AppError as ex:
        if ex.code != "job_not_found":
            raise
        # A copied/renamed job may exist on disk before the Home grid repaints.
        restart_owned_app(session)
        mw = _home_job_row(session, job_id)
    buttons = find_elements(session, window_hwnd=str(mw["hwnd"]), automation_id="Copy_Button", max_results=2)
    _drain_prompts(session)
    if not buttons or not buttons[0].get("enabled"):
        raise AppError("ui_unavailable", "Copy button is not available for the selected job")
    invoke(session, buttons[0]["id"])
    _fill_name_dialog(session, new_name)
    _wait_job_created(session, new_name, timeout=60)
    settled = _settle_job_action(session)
    # Some versions open the copy; tolerate either staying on Home or opening the new job.
    time.sleep(0.8)
    opened = sync_job(session) == new_name
    return {"sourceJobId": job_id, "jobId": new_name, "name": new_name, "copied": True, "opened": opened,
            "messages": settled}


def rename_job(session: Session, job_id: str, new_name: str) -> dict:
    new_name = _validate_new_job_name(new_name)
    jobs = job_list_from_files()
    if not any(j["name"] == job_id for j in jobs):
        raise AppError("job_not_found", f"job {job_id!r} was not found", {"available": [j["name"] for j in jobs]})
    if job_id == new_name:
        return {"jobId": new_name, "oldJobId": job_id, "renamed": False, "unchanged": True}
    if job_id.casefold() == new_name.casefold():
        raise AppError("invalid_job_name", "case-only rename is not supported by the app dialog")
    mw = _ensure_home(session)
    try:
        mw = _home_job_row(session, job_id)
    except AppError as ex:
        if ex.code != "job_not_found":
            raise
        # Newly copied jobs can exist on disk before the Home grid contains them.
        restart_owned_app(session)
        mw = _home_job_row(session, job_id)
    buttons = find_elements(session, window_hwnd=str(mw["hwnd"]), automation_id="Rename_Button", max_results=2)
    _drain_prompts(session)
    if not buttons or not buttons[0].get("enabled"):
        raise AppError("ui_unavailable", "Rename button is not available for the selected job")
    invoke(session, buttons[0]["id"])
    _fill_name_dialog(session, new_name)
    old_dir = _safe_job_dir(job_id)
    new_dir = _safe_job_dir(new_name)
    deadline = time.time() + 60
    messages = []
    while time.time() < deadline:
        messages.extend(handle_auto_prompts(session))
        if new_dir.exists() and not old_dir.exists():
            time.sleep(0.3)
            messages.extend(_settle_job_action(session))
            return {"oldJobId": job_id, "jobId": new_name, "renamed": True, "messages": messages}
        if any((w.get("title") or "") in ("Done.", "Notice") for w in windows(session)):
            time.sleep(0.2)
            continue
        unknown = other_windows(session)
        if unknown:
            raise action_required(session, unknown[0])
        time.sleep(0.5)
    raise AppError("job_rename_timeout", f"job {job_id!r} was not renamed to {new_name!r} within 60s", {"windows": windows(session)})


def _validate_user_dir(path_str: str, *, role: str, create: bool = False) -> Path:
    if not isinstance(path_str, str) or not path_str.strip():
        raise AppError("invalid_path", f"{role} must be a non-empty absolute directory path")
    raw = path_str.strip()
    if "\x00" in raw or any(ord(ch) < 32 for ch in raw):
        raise AppError("invalid_path", f"{role} contains control characters")
    if raw.startswith(("\\\\", "//")):
        raise AppError("invalid_path", f"{role} must be a local drive path (UNC/device paths are not allowed)")
    p = Path(raw)
    if not p.is_absolute():
        raise AppError("invalid_path", f"{role} must be an absolute path", {"path": path_str})
    try:
        resolved = p.resolve()
    except Exception as ex:
        raise AppError("invalid_path", f"{role} could not be resolved: {ex}", {"path": path_str})
    if resolved.parent == resolved or len(resolved.parts) <= 1:
        raise AppError("unsafe_path", f"{role} cannot be a drive root", {"path": str(resolved)})
    forbidden_roots = []
    for candidate in (paths.app_dir(), paths.jobs_root(), Path("C:/Mozaik"), Path(os.environ.get("SystemRoot", "C:/Windows"))):
        try:
            forbidden_roots.append(candidate.resolve())
        except Exception:
            pass
    for root in forbidden_roots:
        try:
            resolved.relative_to(root)
            raise AppError("unsafe_path", f"{role} cannot be inside {root}", {"path": str(resolved), "forbiddenRoot": str(root)})
        except ValueError:
            pass
    if resolved.exists():
        if not resolved.is_dir():
            raise AppError("invalid_path", f"{role} is not a directory", {"path": str(resolved)})
        return resolved
    if not create:
        raise AppError("invalid_path", f"{role} does not exist", {"path": str(resolved)})
    if not resolved.parent.exists():
        raise AppError("invalid_path", f"{role} parent directory does not exist", {"path": str(resolved)})
    try:
        resolved.mkdir()
    except Exception as ex:
        raise AppError("path_create_failed", f"could not create {role}: {ex}", {"path": str(resolved)})
    return resolved


def _wait_folder_picker(session: Session, timeout: float = 20.0) -> dict:
    w, msgs = wait_for_window(
        session,
        lambda x: (x.get("class") or "") == "#32770" and (x.get("process") or "").lower() == "mozaik.exe",
        timeout,
    )
    if not w:
        raise AppError("folder_picker_missing", "folder picker did not appear", {"windows": windows(session)})
    return w


def _folder_picker_select(session: Session, picker: dict, directory: Path) -> None:
    hwnd = str(picker["hwnd"])
    edit = find_elements(session, window_hwnd=hwnd, automation_id="1152", max_results=2)
    if not edit:
        raise AppError("ui_unavailable", "folder picker path field (1152) not found")
    wreq(session, "set_value", timeout=15, node_id=edit[0]["id"], value=str(directory))
    time.sleep(0.4)
    select_btn = find_elements(session, window_hwnd=hwnd, automation_id="1", max_results=2)
    if not select_btn:
        select_btn = find_elements(session, window_hwnd=hwnd, control_type="Button", name="选择文件夹", max_results=2)
    if not select_btn:
        raise AppError("ui_unavailable", "folder picker select button (1) not found")
    _drain_prompts(session)
    invoke(session, select_btn[0]["id"])


def _describe_dir(path: Path, *, max_files: int = 500) -> dict:
    files = []
    total = 0
    try:
        for f in sorted(path.rglob("*")):
            if f.is_file():
                st = f.stat()
                total += st.st_size
                if len(files) < max_files:
                    files.append({"relativePath": str(f.relative_to(path)), "size": st.st_size})
    except Exception:
        pass
    return {"fileCount": len(files), "totalBytes": total, "files": files, "truncated": len(files) >= max_files}


def _wait_tree_ready(session: Session, target: Path, *, timeout: float = 120.0, what: str = "folder",
                     handle_warning: bool = False) -> list[str]:
    deadline = time.time() + timeout
    messages = []
    while time.time() < deadline:
        messages.extend(handle_auto_prompts(session))
        cur = windows(session)
        if handle_warning:
            warning = next((w for w in cur if (w.get("title") or "") == "Warning"), None)
            if warning:
                msg = None
                try:
                    tree = get_tree(session, window_hwnd=str(warning["hwnd"]), max_depth=6, max_nodes=100).get("nodes", [])
                    edit = next((n for n in tree if n.get("automation_id") in ("MessageTextBox", "Message_TextBox")), None)
                    if edit:
                        msg = wreq(session, "get_state", timeout=10, node_id=edit["id"]).get("value")
                except Exception:
                    pass
                messages.append(f"warning: {msg}" if msg else "warning dialog acknowledged")
                yes = _first_button(session, str(warning["hwnd"]), ("Yes_Button", "OK_Button"), ("Yes", "OK"))
                if not yes:
                    raise action_required(session, warning, msg)
                invoke(session, yes)
                time.sleep(0.6)
                continue
        picker_open = any((w.get("class") or "") == "#32770" for w in cur)
        ready = target.is_dir() and (target / "JobDat.dat").is_file()
        if ready and not picker_open:
            # Give the copy a short moment to settle, then require no unknown prompt.
            time.sleep(0.8)
            messages.extend(handle_auto_prompts(session))
            unknown = [w for w in other_windows(session) if (w.get("title") or "") not in ({"Complete", "Done.", "Warning"} if handle_warning else {"Complete", "Done."})]
            if not unknown:
                return messages
        time.sleep(0.5)
    raise AppError("job_transfer_timeout", f"{what} did not complete within {timeout}s", {"windows": windows(session), "target": str(target)})


def import_job(session: Session, source_path: str, overwrite: bool = False) -> dict:
    """Import a job folder through Home > Import Job's folder picker."""
    _require_main(session)
    src = _validate_user_dir(source_path, role="source_path", create=False)
    if not (src / "JobDat.dat").is_file():
        raise AppError("invalid_job_source", "source_path must be a Mozaik job folder containing JobDat.dat", {"path": str(src)})
    job_name = _validate_new_job_name(src.name, allow_existing=True)
    target = _safe_job_dir(job_name)
    existing = target.exists()
    backup = None
    if existing:
        if not overwrite:
            raise AppError("job_exists", f"a job named {job_name!r} already exists", {"jobId": job_name})
        backup = BACKUPS.backup_paths("job_import", job_name, [target])
        try:
            shutil.rmtree(target)
        except Exception as ex:
            raise AppError("job_import_prepare_failed", f"could not replace existing job after backup: {ex}", {"backup": backup})
    mw = _ensure_home(session)
    _drain_prompts(session)
    btn = find_elements(session, window_hwnd=str(mw["hwnd"]), automation_id="ImportJob_Button", max_results=2)
    if not btn or not btn[0].get("enabled"):
        raise AppError("ui_unavailable", "Import Job button is not available on Home")
    invoke(session, btn[0]["id"])
    picker = _wait_folder_picker(session)
    _folder_picker_select(session, picker, src)
    messages = _wait_tree_ready(session, target, what="job import")
    opened = sync_job(session) == job_name
    return {"jobId": job_name, "name": job_name, "imported": True, "opened": opened,
            "replacedExisting": existing, "backup": backup, "messages": messages}


def export_job(session: Session, job_id: str, dest_dir: str, overwrite: bool = False) -> dict:
    """Export a Home job through Export Job's folder picker into <dest_dir>\\<job_id>."""
    _require_main(session)
    if not any(j["name"] == job_id for j in job_list_from_files()):
        raise AppError("job_not_found", f"job {job_id!r} was not found")
    dest = _validate_user_dir(dest_dir, role="dest_dir", create=True)
    target = dest / job_id
    backup = None
    if target.exists():
        if not overwrite:
            raise AppError("destination_exists", "export destination already exists; pass overwrite=true to back it up and replace/merge",
                           {"path": str(target)})
        backup = BACKUPS.backup_paths("job_export", job_id, [target])
    mw = _ensure_home(session)
    mw = _home_job_row(session, job_id)
    _drain_prompts(session)
    btn = find_elements(session, window_hwnd=str(mw["hwnd"]), automation_id="ExportJob_Button", max_results=2)
    if not btn or not btn[0].get("enabled"):
        raise AppError("ui_unavailable", "Export Job button is not available for the selected job")
    invoke(session, btn[0]["id"])
    picker = _wait_folder_picker(session)
    _folder_picker_select(session, picker, dest)
    messages = _wait_tree_ready(session, target, what="job export", handle_warning=True)
    return {"jobId": job_id, "destination": str(target), "exported": True,
            "backup": backup, "contents": _describe_dir(target), "messages": messages}


# ---------------------------------------------------------------------------
# Cutlist / Pricing (read-only state)
# ---------------------------------------------------------------------------

def _grid_rows_from_tree(tree_nodes: list[dict]) -> tuple[list[str], list[list[str]]]:
    by_id = {n["id"]: n for n in tree_nodes}
    headers = []
    rows = []
    for n in tree_nodes:
        if n.get("control_type") == "DataGrid":
            break
    # Walk in order and capture HeaderItem and DataGrid row descendants.
    for n in tree_nodes:
        ct = n.get("control_type")
        if ct == "HeaderItem":
            headers.append((n.get("name") or "").strip())
    for n in tree_nodes:
        if n.get("control_type") == "DataItem" and n.get("class_name") == "DataGridRow":
            cells = []
            for other in tree_nodes:
                if other.get("class_name") == "DataGridCell":
                    cur = other
                    ok = False
                    depth = 0
                    while cur and depth < 12:
                        pid = cur.get("parent_id")
                        if pid == n["id"]:
                            ok = True
                            break
                        cur = by_id.get(pid) if pid else None
                        depth += 1
                    if ok:
                        cells.append((other.get("name") or "").strip())
            if cells:
                rows.append(cells)
    return headers, rows


def get_cutlist(session: Session, max_rows: int = 500) -> dict:
    _require_main(session)
    job = sync_job(session)
    if not job:
        raise AppError("no_job_open", "open a job before reading its cutlist")
    mw = _require_main(session)
    tabs = find_elements(session, window_hwnd=str(mw["hwnd"]), automation_id="Cutlist_TabItem", max_results=2)
    if not tabs:
        raise AppError("ui_unavailable", "Cutlist tab is not present")
    select(session, tabs[0]["id"]); time.sleep(0.8)
    tree = get_tree(session, window_hwnd=str(mw["hwnd"]), max_depth=20, max_nodes=6000)["nodes"]
    grid = next((n for n in tree if n.get("automation_id") == "Cutlist_DataGrid"), None)
    if not grid:
        raise AppError("ui_unavailable", "Cutlist grid not found")
    headers, rows = _grid_rows_from_tree(tree)
    rows = rows[:max(1, int(max_rows))]
    # Rename headers with stable machine-friendly keys while retaining raw values.
    keys = ["quantity", "width", "unitSeparator", "length", "part", "edgeBanding", "roomCabinet", "comment"]
    records = []
    for cells in rows:
        rec = {keys[i] if i < len(keys) else f"column{i}": cells[i] for i in range(len(cells))}
        records.append({"cells": cells, "fields": rec})
    return {"jobId": job, "columns": headers, "rowCount": len(records), "rows": records}


def parse_pricing_file(job_id: str) -> dict:
    path = _safe_job_dir(job_id) / "Pricing.dat"
    root = _read_versioned_xml(path)
    if root is None:
        raise AppError("pricing_data_missing", "Pricing.dat could not be read", {"path": str(path)})
    runs = []
    for run in root.findall(".//PricingTemplateRun"):
        runs.append({
            "name": run.get("Name"),
            "creationDate": run.get("CreationDate"),
            "status": run.get("Status"),
            "baseTemplateName": run.get("BaseTemplateName"),
            "rowCount": len(run.findall(".//PricingTemplateRow")),
            "subRowCount": len(run.findall(".//PricingTemplateSubRow")),
        })
    latest = runs[-1] if runs else None
    latest_rows = []
    if latest:
        run_el = root.findall(".//PricingTemplateRun")[-1]
        for row in run_el.findall(".//PricingTemplateRow"):
            sub = [{"itemName": s.get("ItemName"), "qty": s.get("QTY"), "amount": s.get("Amount"), "total": s.get("Total"), "units": s.get("Units")} for s in row.findall("PricingTemplateSubRow")]
            if not sub or any(float(s.get("QTY") or 0) or float(s.get("Total") or 0) for s in sub):
                latest_rows.append({"description": row.get("Description"), "amount": row.get("Amount"), "qty": row.get("QTY"), "total": row.get("Total"), "items": sub})
    return {"jobId": job_id, "path": str(path), "runs": runs, "latestRun": latest, "latestRows": latest_rows}


def get_pricing(session: Session) -> dict:
    _require_main(session)
    job = sync_job(session)
    if not job:
        raise AppError("no_job_open", "open a job before reading pricing")
    return parse_pricing_file(job)


# ---------------------------------------------------------------------------
# Optimize
# ---------------------------------------------------------------------------

def _click_automation(session: Session, window_hwnd: str, automation_id: str, timeout: float = 15.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        els = find_elements(session, window_hwnd=window_hwnd, automation_id=automation_id, max_results=2)
        if els:
            return invoke(session, els[0]["id"])
        time.sleep(0.25)
    raise AppError("ui_timeout", f"control {automation_id!r} did not appear", {"windowHwnd": window_hwnd})


def optimize_task(ctx: TaskContext, session: Session, max_wait: float = 240.0) -> dict:
    _require_main(session)
    job = sync_job(session)
    if not job:
        raise AppError("no_job_open", "open a job before starting Optimize")
    # Mozaik asks "Save any Changes First?" when the job has unsaved changes and
    # the material-selection dialog is already open; answering Yes in that state
    # tears down the main window instead of launching Optimize. Persist the job
    # up-front through the normal close/save/relaunch path (Q14 auto-save).
    ctx.update(0.01, "auto-saving job before Optimize")
    save_job(session, job)
    if session.attached:
        ctx.update(0.05, "opening Cutlist/Optimize")
    job = sync_job(session)
    if not job:
        raise AppError("no_job_open", "job did not reopen after auto-save")
    dismiss_notices(session)
    mw = _require_main(session)
    ctx.update(0.05, "opening Cutlist/Optimize")
    tabs = find_elements(session, window_hwnd=str(mw["hwnd"]), automation_id="Cutlist_TabItem", max_results=2)
    if not tabs:
        raise AppError("ui_unavailable", "Cutlist tab not found")
    select(session, tabs[0]["id"]); time.sleep(0.7)
    ctx.check_cancel()
    buttons = find_elements(session, window_hwnd=str(mw["hwnd"]), automation_id="Optimize_Button", max_results=2)
    if not buttons:
        raise AppError("ui_unavailable", "Optimize button not found on Cutlist")
    invoke(session, buttons[0]["id"])
    ctx.update(0.08, "waiting for material selection")
    dlg, msgs = wait_for_window(session, lambda w: (w.get("title") or "") == "Select Materials to Optimize", 25)
    notices = list(msgs)
    if not dlg:
        raise AppError("optimize_material_dialog_missing", "Select Materials to Optimize dialog did not appear", {"windows": windows(session), "notices": notices})
    sel_all = find_elements(session, window_hwnd=str(dlg["hwnd"]), automation_id="SelAll_Button", max_results=2)
    if sel_all:
        invoke(session, sel_all[0]["id"]); time.sleep(0.2)
    ok_btn = find_elements(session, window_hwnd=str(dlg["hwnd"]), automation_id="OK_Button", max_results=2)
    if not ok_btn:
        raise AppError("ui_unavailable", "Optimize confirmation button not found in material dialog")
    invoke(session, ok_btn[0]["id"])
    ctx.update(0.15, "waiting for Optimize window")
    ow = None
    deadline = time.time() + 180
    while time.time() < deadline:
        ctx.check_cancel()
        notices.extend(handle_auto_prompts(session))
        ow = optimize_window(session)
        if ow:
            break
        time.sleep(0.5)
    if not ow:
        raise AppError("optimize_window_timeout", "Optimize window did not appear", {"notices": notices, "windows": windows(session)})
    ctx.update(0.25, "Optimize window loaded")
    # Wait for the Optimize tab to be available and the window title to identify a run.
    end = time.time() + 90
    ready = False
    while time.time() < end:
        ctx.check_cancel()
        notices.extend(handle_auto_prompts(session))
        if find_elements(session, window_hwnd=str(ow["hwnd"]), automation_id="OptimizeTab", max_results=1):
            ready = True
            break
        time.sleep(0.5)
    if not ready:
        raise AppError("optimize_ui_timeout", "Optimize window controls did not become ready", {"title": ow.get("title"), "notices": notices})
    tab = find_elements(session, window_hwnd=str(ow["hwnd"]), automation_id="OptimizeTab", max_results=2)
    if tab:
        select(session, tab[0]["id"]); time.sleep(0.5)
    # Prevent screen sleep/UI messages from blocking; check whether a run is already complete.
    patterns = find_elements(session, process_name="Optimize", name_contains="Pattern #", max_results=10)
    if not patterns:
        run_btns = find_elements(session, window_hwnd=str(ow["hwnd"]), automation_id="Optimize_Button", max_results=3)
        if run_btns and run_btns[0].get("enabled"):
            ctx.update(0.35, "running optimization")
            invoke(session, run_btns[0]["id"])
        else:
            ctx.update(0.35, "optimization already running or UI busy")
    start = time.time()
    seen = 0
    while time.time() - start < float(max_wait):
        ctx.check_cancel()
        notices.extend(handle_auto_prompts(session))
        ow = optimize_window(session) or ow
        patterns = find_elements(session, process_name="Optimize", name_contains="Pattern #", max_results=20)
        if patterns:
            pnames = sorted({p.get("name") for p in patterns if p.get("name")})
            return {
                "jobId": job,
                "runTitle": ow.get("title") if ow else None,
                "patterns": pnames,
                "notices": notices,
                "optimizeWindowHwnd": str(ow["hwnd"]) if ow else None,
            }
        elapsed = time.time() - start
        ctx.update(min(0.9, 0.4 + 0.5 * elapsed / max(1.0, float(max_wait))), f"optimizing ({int(elapsed)}s)")
        time.sleep(2)
    raise AppError("optimize_timeout", f"Optimize did not produce patterns within {max_wait}s", {"notices": notices, "windows": windows(session)})


def optimize_list_runs(session: Session, job_id: str | None = None) -> dict:
    _require_main(session)
    name = job_id or sync_job(session)
    if not name:
        raise AppError("no_job_open", "no job is open and no job_id supplied")
    jd = _safe_job_dir(name)
    runs = []
    for p in sorted(jd.glob("*.opt")):
        m = re.match(r"^(.*)_Run(\d+)\.opt$", p.name, re.IGNORECASE)
        runs.append({
            "runId": p.stem,
            "file": str(p),
            "material": m.group(1) if m else None,
            "runNumber": int(m.group(2)) if m else None,
            "size": p.stat().st_size,
            "modifiedTime": p.stat().st_mtime,
        })
    xml = _read_versioned_xml(jd / "OptimizeRuns.xml")
    xml_runs = []
    if xml is not None:
        for el in xml:
            if el.tag.lower().endswith("run"):
                xml_runs.append({"tag": el.tag, "attributes": dict(el.attrib)})
    return {"jobId": name, "runs": runs, "optimizeRunsXml": xml_runs[:50]}


def optimize_get_run(session: Session, run_id: str, job_id: str | None = None) -> dict:
    data = optimize_list_runs(session, job_id)
    rid = str(run_id).lower()
    for run in data["runs"]:
        if run["runId"].lower() == rid or str(run["runNumber"]) == str(run_id) and run["runId"].lower().endswith("_run" + str(rid)):
            return {"jobId": data["jobId"], "run": run}
    # Accept "Run #N" and material + run number.
    m = re.match(r"run\s*#?(\d+)", rid)
    if m:
        n = int(m.group(1))
        matches = [r for r in data["runs"] if r["runNumber"] == n]
        if matches:
            return {"jobId": data["jobId"], "run": matches[-1]}
    raise AppError("run_not_found", f"Optimize run {run_id!r} not found", {"runs": [r["runId"] for r in data["runs"]]})


def render_options(session: Session) -> dict:
    _require_main(session)
    job = sync_job(session)
    if not job:
        raise AppError("no_job_open", "open a job before opening Room Viewer")
    mw = _require_main(session)
    room_tab = find_elements(session, window_hwnd=str(mw["hwnd"]), automation_id="Room_TabItem", max_results=2)
    if not room_tab:
        raise AppError("ui_unavailable", "Room tab not found")
    select(session, room_tab[0]["id"]); time.sleep(0.7)
    rv = next((w for w in windows(session) if (w.get("title") or "").startswith("Room Viewer")), None)
    if not rv:
        btns = find_elements(session, window_hwnd=str(mw["hwnd"]), automation_id="ThreeD_Button", max_results=2)
        if not btns:
            raise AppError("ui_unavailable", "3D/Room Viewer button not found")
        invoke(session, btns[0]["id"])
        rv, _ = wait_for_window(session, lambda w: (w.get("title") or "").startswith("Room Viewer"), 25)
    if not rv:
        raise AppError("room_viewer_timeout", "Room Viewer window did not appear", {"windows": windows(session)})
    opened_by_tool = True
    try:
        tree = get_tree(session, window_hwnd=str(rv["hwnd"]), max_depth=14, max_nodes=600)["nodes"]
        by_id = {n["id"]: n for n in tree}
        rend = next((n for n in tree if (n.get("name") or "").strip() == "Render"), None)
        selected = False
        if rend:
            par = by_id.get(rend.get("parent_id"))
            if par and par.get("control_type") == "TabItem":
                select(session, par["id"]); selected = True
            elif rend.get("control_type") == "TabItem":
                select(session, rend["id"]); selected = True
            else:
                try:
                    select(session, rend["id"]); selected = True
                except Exception:
                    pass
        time.sleep(1.8)
        nodes = get_tree(session, window_hwnd=str(rv["hwnd"]), max_depth=18, max_nodes=1200)["nodes"]
        interesting = []
        toggles = []
        for n in nodes:
            nm = (n.get("name") or "")
            aid = n.get("automation_id") or ""
            ct = n.get("control_type") or ""
            text = (nm + " " + aid).lower()
            if any(k in text for k in ("remaining", "render", "cloud", "quota", "backend", "ai ")):
                item = {"controlType": ct, "name": nm, "automationId": aid, "enabled": n.get("enabled"),
                        "visible": n.get("visible")}
                interesting.append(item)
                if ct == "ToggleButton":
                    try:
                        state = wreq(session, "get_state", timeout=10, node_id=n["id"])
                        item["toggleState"] = state.get("toggle_state")
                    except Exception:
                        pass
                    toggles.append(dict(item))
        render_buttons = []
        for n in find_elements(session, window_hwnd=str(rv["hwnd"]), automation_id="BtnRender", max_results=5):
            render_buttons.append({"id": n.get("id"), "name": n.get("name"), "enabled": n.get("enabled")})
        return {
            "jobId": job,
            "roomViewerTitle": rv.get("title"),
            "renderTabSelected": selected,
            "renderButtons": render_buttons,
            "toggles": toggles,
            "interestingControls": interesting[:80],
        }
    finally:
        if opened_by_tool:
            try:
                wreq(session, "close_window", timeout=15, window_hwnd=str(rv["hwnd"])); time.sleep(0.4)
            except Exception:
                pass


def render_history(session: Session, job_id: str | None = None) -> dict:
    _require_main(session)
    name = job_id or sync_job(session)
    if not name:
        raise AppError("no_job_open", "no job open and no job_id supplied")
    jd = _safe_job_dir(name)
    path = jd / "RenderHistory.xml"
    root = _read_versioned_xml(path)
    if root is None:
        return {"jobId": name, "path": str(path), "exists": path.exists(), "batches": []}
    batches = []
    state_names = {"1": "queued", "2": "succeeded", "3": "failed", "4": "cancelled",
                   "5": "processing", "6": "downloading", "7": "finalizing"}
    for b in root.findall(".//batch"):
        renders = []
        for r in b.findall("render"):
            st = r.get("state")
            fn = r.get("imageFileName")
            image_dir = b.get("imageDir") or ""
            candidate = jd / Path(image_dir.replace("\\", "/")) / fn if fn else None
            renders.append({
                "savedViewId": r.get("savedViewId"),
                "state": st,
                "stateName": state_names.get(st or "", "unknown"),
                "failureReason": r.get("failureReason") or "",
                "imageFileName": fn,
                "imagePath": str(candidate) if candidate else None,
                "imageExists": bool(candidate and candidate.exists()),
            })
        batches.append({
            "timestamp": b.get("timestamp"),
            "roomUniqueId": b.get("roomUniqueId"),
            "imageDir": b.get("imageDir"),
            "renders": renders,
        })
    return {"jobId": name, "path": str(path), "exists": True, "batches": batches}


def _optimize_loaded_window(session: Session) -> dict | None:
    for w in windows(session):
        if w.get("process", "").lower() == "optimize.exe" and (w.get("title") or "").startswith(_OPT_PREFIX):
            if "Job:" in (w.get("title") or "") or "Run #" in (w.get("title") or ""):
                return w
    return None


def _set_checkbox(session: Session, window_hwnd: str, automation_id: str, desired: bool) -> bool | None:
    els = find_elements(session, window_hwnd=window_hwnd, automation_id=automation_id, max_results=2)
    if not els:
        return None
    try:
        st = wreq(session, "get_state", timeout=10, node_id=els[0]["id"])
        cur_bool = _toggle_is_on(st)
        # Indeterminate is not "already set": issue the toggle so the caller's
        # follow-up read decides whether the value landed.
        if cur_bool is None or cur_bool != bool(desired):
            wreq(session, "toggle", timeout=15, node_id=els[0]["id"])
            time.sleep(0.25)
        return bool(desired)
    except Exception:
        return None


def _capture_gcode_dialog_message(session: Session, hwnd: str) -> str | None:
    try:
        tree = wreq(session, "get_tree", timeout=15, window_hwnd=hwnd, max_depth=6, max_nodes=100)
        for aid in ("MessageTextBox", "Message_TextBox"):
            edit = next((n for n in tree.get("nodes", []) if n.get("automation_id") == aid), None)
            if edit:
                return wreq(session, "get_state", timeout=10, node_id=edit["id"]).get("value")
    except Exception:
        pass
    return None


def _click_dialog_button(session: Session, hwnd: str, aids=("OK_Button", "Yes_Button"), names=("OK", "Yes")) -> bool:
    for aid in aids:
        els = find_elements(session, window_hwnd=hwnd, automation_id=aid, max_results=2)
        if els:
            invoke(session, els[0]["id"])
            return True
    for name in names:
        els = find_elements(session, window_hwnd=hwnd, control_type="Button", name=name, max_results=2)
        if els:
            invoke(session, els[0]["id"])
            return True
    return False


def gcode_task(ctx: TaskContext, session: Session, material: str | None = None,
               create_labels: bool = False, flipped_sheets: bool = False,
               individual_flipped: bool = False, max_wait: float = 180.0) -> dict:
    job = sync_job(session)
    if not job:
        raise AppError("no_job_open", "open a job and run Optimize before generating GCode")
    ow = _optimize_loaded_window(session)
    if not ow:
        raise AppError("optimize_window_missing", "no loaded Optimize run window is open; call optimize_start and wait for completion first")
    hwnd = str(ow["hwnd"])
    ctx.update(0.05, "selecting material")
    if material:
        mat_tab = find_elements(session, window_hwnd=hwnd, automation_id="MaterialTab", max_results=2)
        if mat_tab:
            select(session, mat_tab[0]["id"]); time.sleep(0.6)
        items = find_elements(session, window_hwnd=hwnd, control_type="ListItem", name_contains=material, max_results=20)
        chosen = next((i for i in items if (i.get("name") or "").strip() == material), None) or (items[0] if items else None)
        if not chosen:
            raise AppError("material_not_found", f"material {material!r} was not found in Optimize", {"windowTitle": ow.get("title")})
        select(session, chosen["id"]); time.sleep(1.2)
        ow = _optimize_loaded_window(session) or ow
        hwnd = str(ow["hwnd"])
    # Wait for Patterns tab and the generate button.
    deadline = time.time() + 60
    gen_btn = None
    while time.time() < deadline:
        ctx.check_cancel()
        pat_tab = find_elements(session, window_hwnd=hwnd, automation_id="PatternsTab", max_results=2)
        if pat_tab:
            select(session, pat_tab[0]["id"]); time.sleep(0.5)
            gen_btn = find_elements(session, window_hwnd=hwnd, automation_id="PatternGenerateGCode_Button", max_results=2)
            if gen_btn:
                break
        time.sleep(0.5)
    if not gen_btn:
        raise AppError("gcode_button_missing", "Patterns / Generate GCode control did not become available", {"title": ow.get("title")})
    start_ts = time.time()
    invoke(session, gen_btn[0]["id"])
    ctx.update(0.2, "waiting for GCode Options")
    opts, _msgs = wait_for_window(session, lambda w: (w.get("title") or "") == "GCode Options", 25)
    if not opts:
        raise AppError("gcode_options_missing", "GCode Options dialog did not appear", {"windows": windows(session)})
    ohwnd = str(opts["hwnd"])
    _set_checkbox(session, ohwnd, "CreateLabels_CheckBox", bool(create_labels))
    _set_checkbox(session, ohwnd, "CreateFlippedSheetPrograms_CheckBox", bool(flipped_sheets))
    _set_checkbox(session, ohwnd, "CreateIndividualFlippedPartPrograms_CheckBox", bool(individual_flipped))
    ok = _click_dialog_button(session, ohwnd, aids=("OK_Button",), names=("OK",))
    if not ok:
        raise AppError("ui_unavailable", "GCode Options OK button not found")
    notices: list[str] = []
    completed = False
    start = time.time()
    squaring_rounds = 0
    while time.time() - start < float(max_wait):
        ctx.check_cancel()
        wins = windows(session)
        for w in wins:
            title = (w.get("title") or "").strip()
            if w.get("process", "").lower() not in ("optimize.exe", "mozaik.exe"):
                continue
            if title == "Squaring Cut Options":
                if squaring_rounds < 4:
                    _click_dialog_button(session, str(w["hwnd"]), aids=("OK_Button",), names=("OK",))
                    squaring_rounds += 1
                    time.sleep(0.8)
                    break
            elif title in ("Notice", "Warning"):
                msg = _capture_gcode_dialog_message(session, str(w["hwnd"]))
                if msg:
                    notices.append(msg)
                _click_dialog_button(session, str(w["hwnd"]), aids=("OK_Button",), names=("OK",))
                time.sleep(0.5)
                if msg and "post file missing" in msg.lower():
                    raise AppError("post_file_missing", msg, {"notices": notices, "windows": windows(session)})
                break
            elif "complete" in title.lower():
                _click_dialog_button(session, str(w["hwnd"]), aids=("OK_Button",), names=("OK",))
                completed = True
                break
        if completed:
            break
        # The GCode generating progress window may be a busy/disabled optimize window; keep polling.
        ctx.update(min(0.9, 0.25 + 0.65 * (time.time() - start) / max(1.0, float(max_wait))), f"generating GCode ({int(time.time() - start)}s)")
        time.sleep(1.5)
    if not completed:
        # Maybe completion produced files without a visible Complete dialog.
        outputs = _recent_gcode_outputs(session, job, start_ts)
        if outputs:
            completed = True
        else:
            unknown = other_windows(session)
            if unknown:
                raise action_required(session, unknown[0])
            raise AppError("gcode_timeout", f"GCode generation did not complete within {max_wait}s", {"notices": notices, "windows": windows(session)})
    time.sleep(2.0)
    outputs = _recent_gcode_outputs(session, job, start_ts)
    return {
        "jobId": job,
        "runTitle": ow.get("title"),
        "material": material or (ow.get("title") or ""),
        "options": {"createLabels": bool(create_labels), "flippedSheets": bool(flipped_sheets), "individualFlipped": bool(individual_flipped)},
        "notices": notices,
        "completed": completed,
        "outputs": outputs,
    }


def _recent_gcode_outputs(session: Session, job: str, start_ts: float) -> list[dict]:
    jd = _safe_job_dir(job)
    exts = {".tap", ".nc", ".ngc", ".gcode", ".jpg", ".jpeg", ".png", ".xml", ".cyc", ".csv"}
    out = []
    try:
        for p in jd.rglob("*"):
            if not p.is_file():
                continue
            if p.suffix.lower() not in exts:
                continue
            try:
                st = p.stat()
            except OSError:
                continue
            if st.st_mtime >= start_ts - 2.0:
                out.append({"path": str(p), "size": st.st_size, "modifiedTime": st.st_mtime})
        out.sort(key=lambda x: x["modifiedTime"])
    except Exception:
        pass
    return out[:300]


def cnc_list_posts(session: Session) -> dict:
    _require_main(session)
    posts_root = paths.app_dir() / "Data" / "CNC" / "Posts"
    posts = []
    if posts_root.exists():
        for p in sorted(posts_root.rglob("*.pop")):
            al = p.with_suffix(".AL")
            posts.append({
                "name": p.stem,
                "popPath": str(p),
                "size": p.stat().st_size,
                "alPath": str(al) if al.exists() else None,
                "hasAutoLabelConfig": al.exists(),
            })
    return {"postsDirectory": str(posts_root), "count": len(posts), "posts": posts}


def cnc_request_post(session: Session) -> dict:
    _require_main(session)
    require_visible_for_menu(session, "cnc_request_post")
    return menu_command(session, ["Tools", "Request CNC Post Processor..."], window_hwnd=str(_require_main(session)["hwnd"]))


def _xml_element_to_obj(el, depth: int = 0):
    if depth > 4:
        return {"tag": el.tag, "truncated": True}
    obj = {"tag": el.tag}
    if el.attrib:
        obj["attributes"] = dict(el.attrib)
    text = (el.text or "").strip()
    if text:
        obj["text"] = text[:1000]
    children = list(el)
    if children:
        obj["children"] = [_xml_element_to_obj(c, depth + 1) for c in children[:100]]
        if len(children) > 100:
            obj["childrenTruncated"] = True
    return obj


def get_settings(session: Session) -> dict:
    _require_main(session)
    settings_dir = paths.app_dir() / "Settings"
    files = []
    if settings_dir.exists():
        for p in sorted(settings_dir.iterdir()):
            if not p.is_file():
                continue
            entry = {"name": p.name, "path": str(p), "size": p.stat().st_size}
            if p.suffix.lower() in (".dat", ".xml", ".json") and p.stat().st_size <= 2_000_000:
                root = _read_versioned_xml(p) if p.suffix.lower() == ".dat" else None
                if root is not None:
                    entry["xml"] = _xml_element_to_obj(root)
                else:
                    try:
                        text = p.read_text(encoding="utf-8", errors="replace")
                        if text.lstrip().startswith("<?xml"):
                            entry["xml"] = _xml_element_to_obj(ET.fromstring(text.lstrip("\ufeff")))
                        else:
                            entry["text"] = text[:2000]
                    except Exception:
                        entry["readable"] = False
            files.append(entry)
    job_settings = []
    job = sync_job(session)
    if job:
        jd = _safe_job_dir(job)
        for name in ("Preferences.dat", "PrintJobSettings.xml", "PrintSettings.dat", "SavedViews.xml"):
            p = jd / name
            if p.is_file() and p.stat().st_size <= 5_000_000:
                entry = {"name": name, "path": str(p), "size": p.stat().st_size}
                try:
                    root = _read_versioned_xml(p) if p.suffix.lower() == ".dat" else ET.fromstring(p.read_text(encoding="utf-8").lstrip("\ufeff"))
                    if root is not None:
                        entry["xml"] = _xml_element_to_obj(root)
                except Exception:
                    entry["readable"] = False
                job_settings.append(entry)
    return {"settingsDirectory": str(settings_dir), "files": files, "jobSettings": job_settings,
            "license": read_license_summary()}


# ---------------------------------------------------------------------------
# UI escape helpers and screenshots
# ---------------------------------------------------------------------------

def screenshot(session: Session, *, window_hwnd=None, window_title=None, process_name=None, max_width: int = 1600) -> dict:
    path = session.screen_dir / f"shot-{int(time.time() * 1000)}.png"
    res = wreq(session, "screenshot", timeout=45, window_hwnd=window_hwnd, window_title=window_title,
               process_name=process_name, image_path=str(path), max_width=int(max_width))
    res = dict(res)
    res.pop("ok", None)
    res["label"] = window_title or process_name or "main"
    if res.get("blank"):
        res["imagePath"] = None
        try:
            path.unlink()
        except OSError:
            pass
    else:
        res["imagePath"] = str(path)
    return res


def close_remote_session(session: Session) -> None:
    pass


# ---------------------------------------------------------------------------
# Room / Room Viewer tools
# ---------------------------------------------------------------------------

def _select_combo_item(session: Session, combo_id: str, wanted: str, *, allow_indexed: bool = False) -> tuple[dict | None, list[str]]:
    """Expand a WPF ComboBox, select a ListItem by name, collapse; return (item, available_names)."""
    wreq(session, "expand", timeout=15, node_id=combo_id)
    time.sleep(0.5)
    items = wreq(session, "find_descendants", timeout=15, parent_node_id=combo_id,
                 control_type="ListItem", max_results=200).get("elements", [])
    available = [(i.get("name") or "").strip() for i in items]

    def normalize(value: str) -> str:
        s = (value or "").strip()
        if allow_indexed:
            s = re.sub(r"^\d+\.\s*", "", s)
        return s.casefold()

    target = normalize(wanted)
    item = next((i for i in items if normalize(i.get("name") or "") == target), None)
    if not item:
        try:
            wreq(session, "collapse", timeout=10, node_id=combo_id)
        except Exception:
            pass
        return None, available
    for method in ("select", "invoke"):
        try:
            wreq(session, method, timeout=15, node_id=item["id"])
        except Exception:
            pass
    time.sleep(0.4)
    try:
        wreq(session, "collapse", timeout=10, node_id=combo_id)
    except Exception:
        pass
    time.sleep(0.3)
    return item, available


def _ensure_room_tab(session: Session) -> dict:
    mw = _require_main(session)
    tabs = find_elements(session, window_hwnd=str(mw["hwnd"]), automation_id="Room_TabItem", max_results=6)
    if not tabs:
        raise AppError("ui_unavailable", "Room tab not found")
    outer = min(tabs, key=lambda n: n.get("depth", 999))
    select(session, outer["id"])
    time.sleep(0.7)
    return _require_main(session)


def _open_room_viewer(session: Session, mw: dict) -> dict:
    rv = next((w for w in windows(session) if (w.get("title") or "").startswith("Room Viewer")), None)
    if rv:
        return rv
    btns = find_elements(session, window_hwnd=str(mw["hwnd"]), automation_id="ThreeD_Button", max_results=2)
    if not btns:
        raise AppError("ui_unavailable", "3D/Room Viewer button not found")
    _drain_prompts(session)
    invoke(session, btns[0]["id"])
    rv, _ = wait_for_window(session, lambda w: (w.get("title") or "").startswith("Room Viewer"), 30)
    if not rv:
        raise AppError("room_viewer_timeout", "Room Viewer window did not appear", {"windows": windows(session)})
    return rv


def _room_name_from_viewer_title(title: str | None) -> str | None:
    m = re.match(r"^\s*Room Viewer\s*\((.*)\)\s*$", title or "")
    return m.group(1).strip() if m else None


def _room_viewer_room_name(session: Session, mw: dict) -> tuple[str | None, str | None]:
    """Open Room Viewer, read the selected room from its title, close it; return (room, title)."""
    rv = _open_room_viewer(session, mw)
    title = rv.get("title")
    try:
        name = _room_name_from_viewer_title(title)
        return name, title
    finally:
        try:
            wreq(session, "close_window", timeout=15, window_hwnd=str(rv["hwnd"]))
            time.sleep(0.4)
        except Exception:
            pass


def _room_combo_select(session: Session, mw: dict, room: str) -> dict:
    combo = find_elements(session, window_hwnd=str(mw["hwnd"]), automation_id="Room_ComboBox", max_results=2)
    if not combo:
        raise AppError("ui_unavailable", "Room selector was not found on the Room tab")
    item, available = _select_combo_item(session, combo[0]["id"], room, allow_indexed=True)
    if not item:
        raise AppError("room_not_found", f"room {room!r} was not found", {"available": available})
    return item


def select_room(session: Session, room: str) -> dict:
    if not (room or "").strip():
        raise AppError("invalid_room_name", "room name cannot be empty")
    mw = _ensure_room_tab(session)
    _room_combo_select(session, mw, room)
    old, title = _room_viewer_room_name(session, mw)
    if old is None:
        raise AppError("room_select_unverified", "Room Viewer title did not expose the selected room")
    if old.casefold() != room.strip().casefold():
        raise AppError("room_select_failed", "Room selector did not activate the requested room",
                       {"requested": room, "active": old, "viewerTitle": title})
    return {"room": old, "selected": True, "viewerTitle": title}


def room_viewer(session: Session, tab: str = "render", view: str | None = None,
                room: str | None = None, close: bool = True) -> dict:
    _require_main(session)
    job = sync_job(session)
    if not job:
        raise AppError("no_job_open", "open a job before opening Room Viewer")
    tab_map = {"3d": "3D View", "3dview": "3D View", "3d view": "3D View", "render": "Render", "gallery": "Gallery"}
    label = tab_map.get((tab or "").strip().lower())
    if not label:
        raise AppError("invalid_room_viewer_tab", "tab must be '3d', 'render' or 'gallery'")
    if room:
        select_room(session, room)
    mw = _ensure_room_tab(session)
    rv = _open_room_viewer(session, mw)
    hwnd = str(rv["hwnd"])
    selected = False
    view_selected = None
    try:
        tree = get_tree(session, window_hwnd=hwnd, max_depth=18, max_nodes=1200)["nodes"]
        by_id = {n["id"]: n for n in tree}
        node = next((n for n in tree if (n.get("name") or "").strip() == label), None)
        if node:
            par = by_id.get(node.get("parent_id"))
            target = par if par and par.get("control_type") == "TabItem" else node
            try:
                select(session, target["id"]); selected = True
            except Exception:
                try:
                    select(session, node["id"]); selected = True
                except Exception:
                    pass
        time.sleep(0.8)
        if view:
            combo_aid = "ViewComboSavedViews" if label == "3D View" else ("RenderComboSavedViews" if label == "Render" else None)
            if not combo_aid:
                raise AppError("view_not_available", "saved views are not available on the Gallery tab")
            combos = find_elements(session, window_hwnd=hwnd, automation_id=combo_aid, max_results=2)
            if not combos:
                raise AppError("view_not_available", f"saved-view selector was not found for tab {label!r}")
            item, available = _select_combo_item(session, combos[0]["id"], view)
            if not item:
                raise AppError("view_not_found", f"saved view {view!r} was not found", {"available": available})
            view_selected = item.get("name")
            time.sleep(0.5)
        tree = get_tree(session, window_hwnd=hwnd, max_depth=18, max_nodes=1200)["nodes"]
        interesting = []
        for n in tree:
            aid = n.get("automation_id") or ""
            if n.get("control_type") in ("Button", "ComboBox", "CheckBox", "RadioButton") and aid:
                if any(k in aid.lower() for k in ("render", "view", "backend", "gallery", "print", "export", "save")):
                    interesting.append({"controlType": n.get("control_type"), "name": n.get("name") or "",
                                        "automationId": aid, "enabled": n.get("enabled")})
        return {
            "jobId": job,
            "viewerTitle": rv.get("title"),
            "room": _room_name_from_viewer_title(rv.get("title")),
            "tabRequested": label,
            "tabSelected": selected,
            "viewSelected": view_selected,
            "controls": interesting[:80],
        }
    finally:
        if close:
            try:
                wreq(session, "close_window", timeout=15, window_hwnd=hwnd); time.sleep(0.4)
            except Exception:
                pass


def _validate_room_name(name: str) -> str:
    if not isinstance(name, str):
        raise AppError("invalid_room_name", "room name must be a string")
    n = name.strip()
    if not n:
        raise AppError("invalid_room_name", "room name cannot be empty")
    if len(n) > 100:
        raise AppError("invalid_room_name", "room name must be 100 characters or fewer")
    if any(ord(ch) < 32 for ch in n):
        raise AppError("invalid_room_name", "room name contains control characters")
    return n


def product_viewer(session: Session, product: str | None = None, tab: str = "3d",
                   close: bool = True) -> dict:
    """Open Order > Products product row in Product Viewer, select a view tab, return controls."""
    _require_main(session)
    job = sync_job(session)
    if not job:
        raise AppError("no_job_open", "open a job before opening Product Viewer")
    mw = _require_main(session)
    order_tabs = find_elements(session, window_hwnd=str(mw["hwnd"]), automation_id="Order_TabItem", max_results=6)
    if not order_tabs:
        raise AppError("ui_unavailable", "Order tab not found")
    select(session, min(order_tabs, key=lambda n: n.get("depth", 999))["id"])
    time.sleep(0.8)
    sub = find_elements(session, window_hwnd=str(mw["hwnd"]), automation_id="ProductsOrder_TabItem", max_results=3)
    if not sub:
        raise AppError("ui_unavailable", "Order Products subtab not found")
    select(session, sub[0]["id"])
    time.sleep(0.8)
    # Wait for the order grid to populate.
    rows: list[dict] = []
    tree: list[dict] = []
    deadline = time.time() + 15
    while time.time() < deadline:
        tree = get_tree(session, window_hwnd=str(mw["hwnd"]), max_depth=20, max_nodes=2500)["nodes"]
        rows = [n for n in tree if n.get("control_type") == "DataItem" and (n.get("class_name") or "") == "DataGridRow"]
        if rows:
            break
        handle_auto_prompts(session)
        time.sleep(0.5)
    if not rows:
        raise AppError("product_rows_missing", "no product rows were found on Order > Products", {"windows": windows(session)})
    by_id = {n["id"]: n for n in tree}
    chosen_row = None
    if product:
        target = product.strip().casefold()
        for row in rows:
            found = False
            for n in tree:
                if (n.get("name") or "").strip().casefold() != target:
                    continue
                cur = n
                depth = 0
                while cur and depth < 10:
                    if cur.get("id") == row["id"]:
                        found = True
                        break
                    cur = by_id.get(cur.get("parent_id"))
                    depth += 1
                if found:
                    break
            if found:
                chosen_row = row
                break
        if not chosen_row:
            avail = []
            for row in rows:
                texts = [n.get("name") for n in tree if n.get("control_type") == "Custom" and (n.get("name") or "")]
                # Conservative list of likely product names from row cell strings.
                avail.append(texts[:12])
            raise AppError("product_not_found", f"product {product!r} was not found in the Order grid", {"rowCount": len(rows)})
    else:
        chosen_row = rows[0]
    select(session, chosen_row["id"])
    time.sleep(0.5)
    _drain_prompts(session)
    three = find_elements(session, window_hwnd=str(mw["hwnd"]), automation_id="ProductsThreeD_Button", max_results=2)
    if not three or not three[0].get("enabled"):
        raise AppError("ui_unavailable", "Product Viewer button is not available")
    invoke(session, three[0]["id"])
    pv, _ = wait_for_window(session, lambda w: (w.get("title") or "").startswith("Product Viewer"), 25)
    if not pv:
        raise AppError("product_viewer_timeout", "Product Viewer window did not appear", {"windows": windows(session)})
    hwnd = str(pv["hwnd"])
    tab_map = {"3d": "Tab3D", "top": "TabTop", "front": "TabFront", "left": "TabLeft", "right": "TabRight", "back": "TabBack"}
    aid = tab_map.get((tab or "").strip().lower())
    if not aid:
        raise AppError("invalid_product_tab", "tab must be one of 3d/top/front/left/right/back")
    selected_tab = False
    try:
        controls = []
        for _ in range(30):
            els = find_elements(session, window_hwnd=hwnd, automation_id=aid, max_results=2)
            if els:
                select(session, els[0]["id"]); selected_tab = True
                break
            time.sleep(0.4)
        time.sleep(0.5)
        nodes = get_tree(session, window_hwnd=hwnd, max_depth=14, max_nodes=600)["nodes"]
        for n in nodes:
            ctl = n.get("automation_id") or ""
            if ctl and n.get("control_type") in ("Button", "RadioButton", "TabItem"):
                controls.append({"controlType": n.get("control_type"), "name": n.get("name") or "",
                                 "automationId": ctl, "enabled": n.get("enabled")})
        return {"jobId": job, "viewerTitle": pv.get("title"), "product": product,
                "tabRequested": tab, "tabSelected": selected_tab, "controls": controls[:80]}
    finally:
        if close:
            try:
                wreq(session, "close_window", timeout=15, window_hwnd=hwnd); time.sleep(0.4)
            except Exception:
                pass


def run_pricing(session: Session, *, run_name: str | None = None, template: str | None = None,
                room: str | None = None, max_wait_sec: int = 180) -> dict:
    """Create a pricing run from the Pricing tab using New Pricing Template Run."""
    _require_main(session)
    job = sync_job(session)
    if not job:
        raise AppError("no_job_open", "open a job before creating a pricing run")
    mw = _require_main(session)
    tabs = find_elements(session, window_hwnd=str(mw["hwnd"]), automation_id="Pricing_TabItem", max_results=5)
    if not tabs:
        raise AppError("ui_unavailable", "Pricing tab not found")
    select(session, min(tabs, key=lambda n: n.get("depth", 999))["id"])
    time.sleep(0.8)
    mw = _require_main(session)
    btn = find_elements(session, window_hwnd=str(mw["hwnd"]), automation_id="CreatePricingRun_Button", max_results=2)
    if not btn or not btn[0].get("enabled"):
        raise AppError("ui_unavailable", "Create Pricing Run button is not available")
    jd = _safe_job_dir(job)
    pdat = jd / "Pricing.dat"
    try:
        before_count = len(parse_pricing_file(job).get("runs", []))
    except Exception:
        before_count = 0
    backup = BACKUPS.backup_paths("pricing", job, [pdat] if pdat.exists() else [], label=run_name) if pdat.exists() else None
    _drain_prompts(session)
    invoke(session, btn[0]["id"])
    dlg, _ = wait_for_window(session, lambda w: (w.get("title") or "") == "New Pricing Template Run", 20)
    if not dlg:
        raise AppError("pricing_dialog_missing", "New Pricing Template Run dialog did not appear", {"windows": windows(session)})
    hwnd = str(dlg["hwnd"])
    actual_run_name = None
    if run_name:
        inp = find_elements(session, window_hwnd=hwnd, automation_id="RunNameTextBox", max_results=2)
        if not inp:
            raise AppError("ui_unavailable", "pricing run name field not found")
        wreq(session, "set_value", timeout=15, node_id=inp[0]["id"], value=run_name)
        time.sleep(0.2)
    # Capture the default run name when supplied by the dialog.
    inp = find_elements(session, window_hwnd=hwnd, automation_id="RunNameTextBox", max_results=2)
    if inp:
        try:
            actual_run_name = wreq(session, "get_state", timeout=10, node_id=inp[0]["id"]).get("value")
        except Exception:
            pass
    for value, aid in ((template, "TemplateComboBox"), (room, "RoomComboBox")):
        if not value:
            continue
        combo = find_elements(session, window_hwnd=hwnd, automation_id=aid, max_results=2)
        if not combo:
            raise AppError("ui_unavailable", f"{aid} not found in New Pricing Run dialog")
        item, available = _select_combo_item(session, combo[0]["id"], value, allow_indexed=True)
        if not item:
            raise AppError("pricing_option_not_found", f"{value!r} was not found in {aid}", {"available": available})
        time.sleep(0.3)
    ok = find_elements(session, window_hwnd=hwnd, automation_id="OK_Button", max_results=2)
    if not ok:
        raise AppError("ui_unavailable", "New Pricing Run OK button not found")
    invoke(session, ok[0]["id"])
    messages = []
    deadline = time.time() + float(max(15, min(300, int(max_wait_sec))))
    completed = False
    while time.time() < deadline:
        messages.extend(handle_auto_prompts(session))
        cur = windows(session)
        busy = any((w.get("title") or "") in ("Please Wait", "Pricing", "Estimating") for w in cur)
        dialog_open = any((w.get("title") or "") == "New Pricing Template Run" for w in cur)
        if not dialog_open and not busy and main_window(session):
            completed = True
            break
        if not dialog_open and not busy:
            unknown = other_windows(session)
            if unknown:
                raise action_required(session, unknown[0])
        time.sleep(0.5)
    if not completed:
        if any((w.get("title") or "") == "New Pricing Template Run" for w in windows(session)):
            raise AppError("pricing_dialog_stuck", "New Pricing Run dialog remains open after OK", {"windows": windows(session)})
        raise AppError("pricing_run_timeout", f"pricing run did not finish within {max_wait_sec}s", {"windows": windows(session)})
    # Pricing results live in memory until the job is saved. Persist via the
    # deterministic close/save/relaunch path, then verify the run count on disk.
    save_job(session, job)
    try:
        data = parse_pricing_file(job)
    except Exception:
        data = {}
    after_count = len(data.get("runs", []))
    if after_count <= before_count:
        raise AppError("pricing_run_not_created", "Pricing.dat did not gain a new run after save",
                       {"before": before_count, "after": after_count, "messages": messages})
    return {"jobId": job, "runName": run_name or actual_run_name, "created": True,
            "pricingRunCount": after_count, "latestRun": data.get("latestRun"),
            "backup": backup, "messages": messages}


def get_account_status(session: Session) -> dict:
    """Read-only local account/license status; never performs OIDC login or reveals raw tokens."""
    lic_path = Path(os.environ.get("APPDATA", "")) / "Mozaik" / "License.json"
    lic = read_license_summary()
    summary = None
    if lic:
        summary = {
            "product": lic.get("product"),
            "addonCount": len(lic.get("addons") or []),
            "addons": lic.get("addons") or [],
            "expirationDate": lic.get("expirationDate"),
            "accountNameAvailable": bool(lic.get("accountName")),
        }
    return {
        "sessionId": session.id,
        "mode": session.mode,
        "onlineMode": session.online,
        "attached": session.attached,
        "licenseFilePresent": lic_path.exists(),
        "license": summary,
        "authState": "not_checked" if session.online else "offline",
        "onlineOperations": {
            "login": "requires_interactive_browser",
            "manageLicenses": "visible_session_only",
            "cloudRender": "server_authoritative",
        },
        "notes": ["No network authentication check was performed by this tool."],
    }


def _read_exe_file_version(path: Path) -> str | None:
    try:
        import ctypes
        from ctypes import wintypes

        class VS_FIXEDFILEINFO(ctypes.Structure):
            _fields_ = [
                ("dwSignature", wintypes.DWORD),
                ("dwStrucVersion", wintypes.DWORD),
                ("dwFileVersionMS", wintypes.DWORD),
                ("dwFileVersionLS", wintypes.DWORD),
            ]

        ver = ctypes.WinDLL("version", use_last_error=True)
        ver.GetFileVersionInfoSizeW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(wintypes.DWORD)]
        ver.GetFileVersionInfoSizeW.restype = wintypes.DWORD
        ver.GetFileVersionInfoW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p]
        ver.GetFileVersionInfoW.restype = wintypes.BOOL
        ver.VerQueryValueW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR,
                                       ctypes.POINTER(ctypes.POINTER(VS_FIXEDFILEINFO)), ctypes.POINTER(wintypes.UINT)]
        ver.VerQueryValueW.restype = wintypes.BOOL
        size = int(ver.GetFileVersionInfoSizeW(str(path), None))
        if not size:
            return None
        buf = ctypes.create_string_buffer(size)
        if not ver.GetFileVersionInfoW(str(path), 0, size, buf):
            return None
        ptr = ctypes.POINTER(VS_FIXEDFILEINFO)()
        length = wintypes.UINT()
        if not ver.VerQueryValueW(buf, "\\", ctypes.byref(ptr), ctypes.byref(length)):
            return None
        ms, ls = int(ptr.contents.dwFileVersionMS), int(ptr.contents.dwFileVersionLS)
        return f"{ms >> 16}.{ms & 0xFFFF}.{ls >> 16}.{ls & 0xFFFF}"
    except Exception:
        return None


def get_update_status(session: Session) -> dict:
    """Read-only local app/update status; does not contact update servers."""
    exe = paths.app_dir() / "Mozaik.exe"
    return {
        "sessionId": session.id,
        "mode": session.mode,
        "onlineMode": session.online,
        "attached": session.attached,
        "appDir": str(paths.app_dir()),
        "appVersion": _read_exe_file_version(exe) if exe.exists() else None,
        "updateCheckPerformed": False,
        "updateAvailable": None,
        "latestVersion": None,
        "checkedAt": None,
        "notes": [
            "Mozaik update checks are online and server-authoritative; this tool only reports local state.",
            "Installing updates requires the external updater and is outside read-only status.",
        ],
    }


_ORDER_ROW_KEYS = ["quan", "name", "width", "height", "depth", "description", "fin", "id"]


def _order_rows_from_tree(tree: list[dict]) -> tuple[list[dict], list[str]]:
    by_id = {n["id"]: n for n in tree}
    row_nodes = [n for n in tree if n.get("control_type") == "DataItem" and (n.get("class_name") or "") == "DataGridRow"]

    def descendants(node_id: str) -> list[dict]:
        out = []
        for n in tree:
            cur = n
            depth = 0
            while cur and depth < 12:
                if cur.get("id") == node_id:
                    out.append(n)
                    break
                cur = by_id.get(cur.get("parent_id"))
                depth += 1
        return out

    rows = []
    for row in row_nodes:
        cells = []
        for n in descendants(row["id"]):
            if n.get("id") == row["id"]:
                continue
            nm = (n.get("name") or "").strip()
            if n.get("control_type") in ("Custom", "Text") and nm and not nm.startswith("Item: Mozaik.OrderRow"):
                cells.append(nm)
        # Some templates include an extra blank/image cell; keep the last eight display values.
        if len(cells) > len(_ORDER_ROW_KEYS):
            cells = cells[-len(_ORDER_ROW_KEYS):]
        item = {k: (cells[i] if i < len(cells) else None) for i, k in enumerate(_ORDER_ROW_KEYS)}
        item["rawCells"] = cells
        rows.append(item)
    return rows, _ORDER_ROW_KEYS


def get_order(session: Session) -> dict:
    """Read the Order > Products grid rows from the UI (read-only)."""
    _require_main(session)
    job = sync_job(session)
    if not job:
        raise AppError("no_job_open", "open a job before reading Order")
    mw = _require_main(session)
    tabs = find_elements(session, window_hwnd=str(mw["hwnd"]), automation_id="Order_TabItem", max_results=6)
    if not tabs:
        raise AppError("ui_unavailable", "Order tab not found")
    select(session, min(tabs, key=lambda n: n.get("depth", 999))["id"])
    time.sleep(0.8)
    mw = _require_main(session)
    sub = find_elements(session, window_hwnd=str(mw["hwnd"]), automation_id="ProductsOrder_TabItem", max_results=3)
    if not sub:
        raise AppError("ui_unavailable", "Order Products subtab not found")
    select(session, sub[0]["id"])
    rows = []
    keys = _ORDER_ROW_KEYS
    deadline = time.time() + 15
    while time.time() < deadline:
        tree = get_tree(session, window_hwnd=str(mw["hwnd"]), max_depth=20, max_nodes=2500)["nodes"]
        rows, keys = _order_rows_from_tree(tree)
        if rows:
            break
        handle_auto_prompts(session)
        time.sleep(0.5)
    if not rows:
        # An empty Order grid is a valid state once the DataGrid exists.
        has_grid = any(n.get("automation_id") == "ProductsOrder_DataGrid" for n in tree) if 'tree' in locals() else False
        if not has_grid:
            raise AppError("ui_unavailable", "Order Products grid was not found")
    return {"jobId": job, "tab": "Order > Products", "rowCount": len(rows), "columns": keys, "rows": rows}


def get_room_tab_state(session: Session) -> dict:
    """Read the visible Room tab state (current room, Heights fields, buttons)."""
    _require_main(session)
    job = sync_job(session)
    if not job:
        raise AppError("no_job_open", "open a job before reading Room tab state")
    mw = _ensure_room_tab(session)
    room, title = _room_viewer_room_name(session, mw)
    mw = _require_main(session)
    fields = {}
    ids = {
        "wallHeight": "WallHeights_TextBox", "soffitHeight": "SoffitHeight_TextBox",
        "baseCabinetHeight": "BaseCabHeight_TextBox", "wallCabinetHeight": "WallCabHeight_TextBox",
        "fridgeCabinetHeight": "FridgeCabHeight_TextBox", "rangeHoodHeight": "HoodCabHeight_TextBox",
        "vanityCabinetHeight": "VanityCabHeight_TextBox", "wallThickness": "WallThicknesses_TextBox",
    }
    for key, aid in ids.items():
        els = find_elements(session, window_hwnd=str(mw["hwnd"]), automation_id=aid, max_results=2)
        if els:
            try:
                fields[key] = wreq(session, "get_state", timeout=10, node_id=els[0]["id"]).get("value")
            except Exception:
                fields[key] = None
    buttons = {}
    for aid in ("Save_Button", "ThreeD_Button"):
        els = find_elements(session, window_hwnd=str(mw["hwnd"]), automation_id=aid, max_results=2)
        if els:
            buttons[aid] = bool(els[0].get("enabled"))
    return {"jobId": job, "room": room, "viewerTitle": title, "fields": fields, "buttons": buttons}


def _select_pricing_run(session: Session, mw: dict, run_name: str) -> dict:
    combo = find_elements(session, window_hwnd=str(mw["hwnd"]), automation_id="PricingTemplate_ComboBox", max_results=2)
    if not combo:
        raise AppError("ui_unavailable", "Pricing run/template selector not found")
    wreq(session, "expand", timeout=15, node_id=combo[0]["id"])
    time.sleep(0.5)
    items = wreq(session, "find_descendants", timeout=15, parent_node_id=combo[0]["id"],
                 control_type="ListItem", max_results=300).get("elements", [])
    available = [(i.get("name") or "").strip() for i in items]
    matches = [i for i in items if (i.get("name") or "").strip().casefold() == run_name.strip().casefold()]
    if not matches:
        try:
            wreq(session, "collapse", timeout=10, node_id=combo[0]["id"])
        except Exception:
            pass
        raise AppError("pricing_run_not_found", f"pricing run {run_name!r} was not found in the Pricing selector", {"available": available})
    item = matches[-1]
    for method in ("select", "invoke"):
        try:
            wreq(session, method, timeout=15, node_id=item["id"])
        except Exception:
            pass
    time.sleep(0.4)
    try:
        wreq(session, "collapse", timeout=10, node_id=combo[0]["id"])
    except Exception:
        pass
    time.sleep(0.5)
    return {"selected": item.get("name"), "available": available}


def render_start(session: Session, view: str | None = None, backend: str = "ai",
                 wait_sec: float = 60.0) -> dict:
    """Start a render for a saved view in an online session; offline sessions return requires_online_session."""
    _require_main(session)
    if not session.online:
        raise AppError("requires_online_session", "rendering requires an online session with sign-in",
                       {"online": False, "onlineMode": session.online})
    job = sync_job(session)
    if not job:
        raise AppError("no_job_open", "open a job before starting a render")
    backend = (backend or "ai").strip().lower()
    if backend not in ("ai", "cloud"):
        raise AppError("invalid_argument", "backend must be 'ai' or 'cloud'")
    before = render_history(session, job_id=job)
    start_batches = len(before.get("batches", []))
    data = room_viewer(session, tab="render", view=view, close=False)
    rv = next((w for w in windows(session) if (w.get("title") or "").startswith("Room Viewer")), None)
    if not rv:
        raise AppError("room_viewer_timeout", "Room Viewer window is not open")
    hwnd = str(rv["hwnd"])
    messages = []
    try:
        if backend == "cloud":
            toggle = find_elements(session, window_hwnd=hwnd, automation_id="BackendToggle", max_results=2)
            if toggle:
                st = wreq(session, "get_state", timeout=10, node_id=toggle[0]["id"])
                if _toggle_is_on(st) is not True:
                    wreq(session, "toggle", timeout=15, node_id=toggle[0]["id"])
                    time.sleep(0.4)
            else:
                raise AppError("ui_unavailable", "render backend toggle was not found")
        deadline = time.time() + 15
        btn = None
        while time.time() < deadline:
            btn = find_elements(session, window_hwnd=hwnd, automation_id="BtnRender", max_results=2)
            if btn and btn[0].get("enabled"):
                break
            time.sleep(0.5)
        if not btn or not btn[0].get("enabled"):
            raise AppError("render_unavailable", "Render button is not enabled (network/quota/sign-in may be required)",
                           {"backend": backend, "view": view})
        _drain_prompts(session)
        invoke(session, btn[0]["id"])
        deadline = time.time() + max(5.0, wait_sec)
        while time.time() < deadline:
            messages.extend(handle_auto_prompts(session))
            hist = render_history(session, job_id=job)
            if len(hist.get("batches", [])) > start_batches:
                return {"jobId": job, "backend": backend, "view": view, "started": True,
                        "batch": hist["batches"][-1], "batchesBefore": start_batches,
                        "batchesAfter": len(hist["batches"]), "messages": messages}
            unknown = [w for w in windows(session)
                       if not (w.get("title") or "").startswith(_MAIN_PREFIX)
                       and not (w.get("title") or "").startswith(_OPT_PREFIX)
                       and not (w.get("title") or "").startswith("Room Viewer")
                       and (w.get("title") or "") not in ("Render", "Please Wait", "Notice", "Done.", "Finished", "Success")]
            if unknown:
                raise action_required(session, unknown[0])
            time.sleep(1.0)
        raise AppError("render_start_timeout", "no render history batch appeared after Render", {"waitSec": wait_sec})
    finally:
        try:
            wreq(session, "close_window", timeout=15, window_hwnd=hwnd); time.sleep(0.4)
        except Exception:
            pass


def _paperless_shopdata() -> Path:
    return paths.app_dir() / "Paperless Shop" / "ShopData.xml"


def _paperless_location() -> str | None:
    root = _read_versioned_xml(_paperless_shopdata())
    if root is None:
        return None
    return root.get("FileLocation") or (root.findtext(".//FileLocation") if root.find(".//FileLocation") is not None else None)


def _paperless_backup() -> dict:
    sources = []
    for p in (_paperless_shopdata(), paths.app_dir() / "Data" / "AppDeviceConfigurations.xml"):
        if p.is_file():
            sources.append(p)
    return BACKUPS.backup_paths("paperless", "config", sources, label="before-paperless") if sources else None


def _paperless_open_dialog(session: Session) -> dict:
    menu_command(session, ["File", "Export", "Export to Apps..."])
    deadline = time.time() + 15
    while time.time() < deadline:
        for w in other_windows(session):
            if find_elements(session, window_hwnd=str(w["hwnd"]), automation_id="ExportAll_Button", max_results=1):
                return w
        time.sleep(0.4)
    raise AppError("paperless_dialog_missing", "Export App Data dialog did not appear", {"windows": windows(session)})


def _paperless_configure_in_dialog(session: Session, dlg: dict, dest: Path) -> None:
    hwnd = str(dlg["hwnd"])
    btn = find_elements(session, window_hwnd=hwnd, automation_id="ConfigureDevices_Button", max_results=2)
    if not btn:
        raise AppError("ui_unavailable", "Configure Devices button not found in Export App Data")
    invoke(session, btn[0]["id"])
    cfg = None
    deadline = time.time() + 15
    while time.time() < deadline:
        for w in other_windows(session):
            if find_elements(session, window_hwnd=str(w["hwnd"]), automation_id="ExportDir_TextBox", max_results=1):
                cfg = w
                break
        if cfg:
            break
        time.sleep(0.4)
    if not cfg:
        raise AppError("paperless_config_dialog_missing", "Device Configuration dialog did not appear", {"windows": windows(session)})
    chwnd = str(cfg["hwnd"])
    edit_box = find_elements(session, window_hwnd=chwnd, automation_id="ExportDir_TextBox", max_results=2)
    if not edit_box:
        raise AppError("ui_unavailable", "ExportDir_TextBox not found")
    wreq(session, "set_value", timeout=15, node_id=edit_box[0]["id"], value=str(dest))
    time.sleep(0.3)
    ok = find_elements(session, window_hwnd=chwnd, automation_id="OK_Button", max_results=2)
    if not ok:
        raise AppError("ui_unavailable", "Device Configuration OK button not found")
    invoke(session, ok[0]["id"])
    deadline = time.time() + 15
    while time.time() < deadline and any((w.get("hwnd") == cfg["hwnd"]) for w in windows(session)):
        handle_info_prompts(session); time.sleep(0.35)
    if any((w.get("hwnd") == cfg["hwnd"]) for w in windows(session)):
        raise AppError("paperless_config_stuck", "Device Configuration dialog did not close after OK", {"windows": windows(session)})


def paperless_configure(session: Session, dest_dir: str) -> dict:
    """Visible-only: configure the Paperless/Export App Data directory through Device Configuration (session-scoped under launcher guard)."""
    require_visible_for_menu(session, "paperless_configure")
    _require_main(session)
    job = sync_job(session)
    if not job:
        raise AppError("no_job_open", "open a job before configuring Paperless export")
    dest = _validate_user_dir(dest_dir, role="dest_dir", create=True)
    backup = _paperless_backup()
    dlg = _paperless_open_dialog(session)
    try:
        _paperless_configure_in_dialog(session, dlg, dest)
        messages = handle_info_prompts(session)
        location = _paperless_location()
        return {"destDir": str(dest), "fileLocation": location, "backup": backup, "messages": messages}
    finally:
        try:
            wreq(session, "close_window", timeout=15, window_hwnd=str(dlg["hwnd"])); time.sleep(0.4)
        except Exception:
            pass


def paperless_export(session: Session, dest_dir: str | None = None, run_name: str | None = None,
                     timeout: float = 120.0) -> dict:
    """Visible-only: Export App Data > ExportAll, selecting Use Current Display Settings, collecting .mzkasy/.mzkcut files."""
    require_visible_for_menu(session, "paperless_export")
    _require_main(session)
    job = sync_job(session)
    if not job:
        raise AppError("no_job_open", "open a job before exporting Paperless data")
    backup = None
    dest = None
    if dest_dir:
        dest = _validate_user_dir(dest_dir, role="dest_dir", create=True)
        backup = _paperless_backup()
    dlg = _paperless_open_dialog(session)
    hwnd = str(dlg["hwnd"])
    try:
        if dest is not None:
            _paperless_configure_in_dialog(session, dlg, dest)
        if run_name:
            edit = find_elements(session, window_hwnd=hwnd, automation_id="RunName_TextBox", max_results=2)
            if not edit:
                raise AppError("ui_unavailable", "RunName_TextBox not found in Export App Data")
            wreq(session, "set_value", timeout=15, node_id=edit[0]["id"], value=run_name)
            time.sleep(0.3)
        location = _paperless_location()
        if not location:
            raise AppError("paperless_location_missing", "Paperless export location is not configured (ShopData.xml FileLocation)")
        export_dir = Path(location)
        started = time.time()
        before = {}
        if export_dir.exists():
            for p in export_dir.rglob("*"):
                if p.is_file() and p.suffix.lower() in (".mzkasy", ".mzkcut"):
                    try:
                        before[str(p)] = p.stat().st_mtime_ns
                    except Exception:
                        pass
        _drain_prompts(session, info_only=True)
        export_btn = find_elements(session, window_hwnd=hwnd, automation_id="ExportAll_Button", max_results=2)
        if not export_btn or not export_btn[0].get("enabled"):
            raise AppError("ui_unavailable", "ExportAll button is not available")
        invoke(session, export_btn[0]["id"])
        tpl = None
        deadline = time.time() + 30
        while time.time() < deadline:
            for w in other_windows(session):
                if find_elements(session, window_hwnd=str(w["hwnd"]), automation_id="UseCurrentDisplaySettings_RadioButton", max_results=1):
                    tpl = w
                    break
            if tpl:
                break
            handle_info_prompts(session)
            time.sleep(0.4)
        messages = []
        if tpl:
            thwnd = str(tpl["hwnd"])
            radio = find_elements(session, window_hwnd=thwnd, automation_id="UseCurrentDisplaySettings_RadioButton", max_results=2)
            if radio:
                try:
                    select(session, radio[0]["id"])
                except Exception:
                    pass
            ok = find_elements(session, window_hwnd=thwnd, automation_id="OK_Button", max_results=2)
            if ok:
                invoke(session, ok[0]["id"])
        deadline = time.time() + max(15.0, timeout)
        new_files = []
        while time.time() < deadline:
            messages.extend(handle_info_prompts(session))
            new_files = []
            if export_dir.exists():
                for p in export_dir.rglob("*"):
                    if p.is_file() and p.suffix.lower() in (".mzkasy", ".mzkcut"):
                        try:
                            if p.stat().st_size > 0 and p.stat().st_mtime_ns != before.get(str(p)):
                                new_files.append({"name": p.name, "path": str(p), "size": p.stat().st_size})
                        except Exception:
                            pass
            cur = [w for w in other_windows(session) if w.get("hwnd") != dlg["hwnd"]]
            if new_files and not cur:
                break
            time.sleep(0.5)
        if not new_files:
            raise AppError("paperless_export_not_found", "no new Paperless .mzkasy/.mzkcut files were produced",
                           {"exportDir": str(export_dir), "windows": windows(session)})
        return {"jobId": job, "exportDir": str(export_dir), "runName": run_name, "files": new_files,
                "fileCount": len(new_files), "backup": backup, "messages": messages}
    finally:
        try:
            wreq(session, "close_window", timeout=15, window_hwnd=hwnd); time.sleep(0.4)
        except Exception:
            pass


_LIBRARY_MENU_ITEMS = {
    "products": "Products...",
    "materials": "Materials...",
    "material_templates": "Material Templates...",
    "texture_groups": "Texture Groups...",
    "parts": "Parts...",
    "doors": "Doors...",
    "drawers": "Drawer Boxes...",
    "hardware": "Hardware...",
    "part_templates": "Part Templates...",
    "inserts": "Inserts...",
    "shapes": "Shapes...",
    "notes": "Notes...",
    "replacement_rules": "Replacement Rules...",
    "door_column_pricing": "Door Column Pricing...",
    "edge_assignments": "Edge Assignments...",
}

# Root AutomationIds of the 15 library editor windows: each editor's BAML root x:Name
# (none of the 15 BAMLs sets AutomationProperties.AutomationId explicitly - verified in
# the embedded BAML bytes of Mozaik.dll / MozaikData.dll, so UIA reports Name as AutomationId).
# open_library_editor identifies the editor POSITIVELY by this root AutomationId: any
# other window (Notice, Save? prompt, ChoiceDialog, progress dialog, tool window) has a
# different root AutomationId and is NEVER adopted or closed by this tool.
_LIBRARY_EDITOR_ROOT_IDS = {
    "products": "MyProdEditorDialog",
    "materials": "MyMaterialsLibraryDialog",
    "material_templates": "MyMaterialTemplateLibraryDialog",
    "texture_groups": "MyTextureGroupEditorDialog",
    "parts": "MyPartLibraryDialog",
    "doors": "MyDoorLibraryDialog",
    "drawers": "MyDrawersDialog",
    "hardware": "MyHardwareDialog",
    "part_templates": "MyPartFastenerDialog",
    "inserts": "MyInsertsDialog",
    "shapes": "MyShapeLibraryDialog",
    "notes": "MyNoteFormatDialog",
    "replacement_rules": "MyReplacementRulesDialog",
    "door_column_pricing": "MyDoorColumnPricingDialog",
    "edge_assignments": "MyEdgeAssignmentDialog",
}

# Used only to label blocking prompts when an editor fails to open. Message boxes
# (`av` / MyMessageBoxDialog) also carry MessageTextBox, which is used structurally.
_MESSAGE_BOX_TITLES = frozenset({
    "Notice", "Warning", "Confirm", "Error", "Finished", "Success", "Save?", "Save",
    "Save Changes?", "Save Changes", "Validation Failed", "Are You Sure?", "Invalid License",
    "Save Job", "Delete Rows", "Login Failed", "Sorry...", "No Room", "Delete?",
    "Continue Print", "Device Configuration Invalid", "Device Configuration Missing",
    "Export File Location Missing", "Close Job Required", "License Required",
})

_MESSAGE_BOX_ROOT_ID = "MyMessageBoxDialog"  # messageboxdialog.baml root x:Name
_SNAPSHOT_ATTEMPTS = 3  # retries for the fail-closed pre-menu window snapshot


def _is_message_box_title(title: object) -> bool:
    """True when a window caption matches a known message-box caption (English-only)."""
    return (title or "").strip() in _MESSAGE_BOX_TITLES


def _window_root_id(session: Session, hwnd: object, timeout: float = 4.0) -> str | None:
    """Read ONLY the root node's AutomationId (max_depth=0, max_nodes=1) with a short timeout.

    Raises on RPC/UIA failure so callers can treat failure as "unverified", never as
    "safe to adopt".
    """
    res = wreq(session, "get_tree", timeout=timeout, window_hwnd=hwnd, max_depth=0, max_nodes=1)
    nodes = res.get("nodes", []) if isinstance(res, dict) else []
    return (nodes[0].get("automation_id") or "") if nodes else ""


def _list_windows_short(session: Session, timeout: float = 5.0) -> list[dict]:
    return wreq(session, "list_windows", timeout=timeout).get("windows", [])


def open_library_editor(session: Session, kind: str, close: bool = True) -> dict:
    """Visible-only: open a Libraries menu editor and return a redacted control snapshot.

    Positive identification: only a NEW top-level window (hwnd present in a successful
    pre-menu snapshot of windows; never fails open on empty set) whose root AutomationId
    equals the expected editor's BAML root x:Name is adopted, read, and (for close=True)
    closed via non-blocking WM_CLOSE. Every other window is left untouched.
    """
    require_visible_for_menu(session, "open_library_editor")
    mw = _require_main(session)
    k = (kind or "").strip().lower()
    label = _LIBRARY_MENU_ITEMS.get(k)
    if not label:
        raise AppError("invalid_argument", f"unknown library kind {kind!r}", {"kinds": sorted(_LIBRARY_MENU_ITEMS)})
    expected_root_id = _LIBRARY_EDITOR_ROOT_IDS[k]

    # Pre-menu snapshot must SUCCEED (fail-closed): an empty set on failure would let a
    # pre-existing editor of the same kind pass the "new window" test and be closed.
    before_hwnds: set | None = None
    last_snap_err: Exception | None = None
    for _ in range(_SNAPSHOT_ATTEMPTS):
        try:
            before_hwnds = {w.get("hwnd") for w in _list_windows_short(session, timeout=5.0)}
            break
        except Exception as ex:
            last_snap_err = ex
    if before_hwnds is None:
        raise AppError("window_snapshot_failed",
                       f"could not snapshot windows before opening Libraries > {label}",
                       {"error": str(last_snap_err)})
    if mw.get("hwnd") is not None:
        before_hwnds.add(mw.get("hwnd"))

    menu_error = None
    try:
        # async_dispatch runs menu Invoke() on a worker helper thread: if the menu item's
        # Click handler blocks in ShowDialog(), the worker's main RPC loop stays responsive.
        menu_command(session, ["Libraries", label], window_hwnd=str(mw["hwnd"]), async_dispatch=True)
    except Exception as ex:
        menu_error = f"{type(ex).__name__}: {ex}"

    save_titles = ("Save?", "Save Changes?", "Save", "Save Changes")
    dlg = None
    others: list[dict] = []
    blocking_prompt: dict | None = None
    deadline = time.time() + 15
    while time.time() < deadline and not dlg:
        others = []
        # Only prompts visible RIGHT NOW count; a prompt that closed mid-wait must not
        # be reported later by a stale hwnd.
        blocking_prompt = None
        remaining = deadline - time.time()
        try:
            raw_wins = _list_windows_short(session, timeout=min(5.0, max(0.5, remaining)))
            candidates = [w for w in raw_wins if not _ignore_window(w)]
        except Exception:
            candidates = []
        for w in candidates:
            remaining = deadline - time.time()
            if remaining <= 0:
                break
            if w.get("hwnd") in before_hwnds:
                others.append(w)
                continue
            try:
                root_aid = _window_root_id(session, w.get("hwnd"), timeout=min(3.0, max(0.5, remaining)))
            except Exception:
                # Probe failure is unknown, never safe: do not adopt this window.
                others.append(w)
                continue
            if root_aid == expected_root_id:
                dlg = w
                break
            others.append(w)
            if blocking_prompt is None and (
                root_aid == _MESSAGE_BOX_ROOT_ID or _is_message_box_title(w.get("title"))
            ):
                blocking_prompt = w
        if not dlg:
            time.sleep(0.4)

    if not dlg:
        if blocking_prompt is not None:
            try:
                # message=None lets _dialog_payload read the actual MessageTextBox text
                # (e.g. which lock owner holds Materials.dat), not a generic caption.
                raise action_required(session, blocking_prompt, None)
            except Exception as ex:
                if isinstance(ex, AppError) and getattr(ex, "code", None) == "action_required":
                    if menu_error:
                        ex.details.setdefault("menuError", menu_error)
                    raise
                raise AppError(
                    "action_required",
                    f"Libraries > {label} did not open: a prompt dialog is blocking ({blocking_prompt.get('title')})",
                    {"windowHwnd": blocking_prompt.get("hwnd"), "windowTitle": blocking_prompt.get("title"),
                     "menuError": menu_error, "otherWindows": [x.get("title") for x in others]},
                )
        details: dict = {
            "windows": [w.get("title") for w in others],
            "otherWindows": [w.get("title") for w in others],
        }
        if menu_error:
            details["menuError"] = menu_error
        raise AppError("library_dialog_missing", f"Libraries > {label} did not open an editor window", details)

    hwnd = str(dlg["hwnd"])
    controls: list[dict] = []
    result: dict = {"library": kind, "windowTitle": dlg.get("title"), "controls": controls, "closed": False,
                    "editorStillOpen": True}
    try:
        try:
            tree = get_tree(session, window_hwnd=hwnd, max_depth=12, max_nodes=600).get("nodes", [])
        except Exception as ex:
            result["readError"] = f"{type(ex).__name__}: {ex}"
            tree = []
        for n in tree:
            aid = n.get("automation_id") or ""
            ct = n.get("control_type")
            if ct in ("Button", "Edit", "ComboBox", "CheckBox", "ListItem") or aid:
                controls.append({"controlType": ct, "name": n.get("name") or "", "automationId": aid,
                                 "enabled": n.get("enabled")})
            if len(controls) >= 80:
                break
        return result
    finally:
        if close:
            try:
                wreq(session, "close_window", timeout=8, window_hwnd=hwnd, non_blocking=True)
            except Exception as ex:
                result["closeError"] = f"{type(ex).__name__}: {ex}"
            poll_deadline = time.time() + 4.0
            last_known: list[dict] | None = None
            close_check_error = None
            while True:
                try:
                    last_known = _list_windows_short(session, timeout=min(5.0, max(0.5, poll_deadline - time.time())))
                    close_check_error = None
                except Exception as ex:
                    # RPC failure is NOT "window closed": keep the last successful snapshot
                    # (or assume still open if we never got one) and never report closed=True.
                    close_check_error = f"{type(ex).__name__}: {ex}"
                now = last_known if last_known is not None else [dlg]
                still_open = any(w.get("hwnd") == dlg.get("hwnd") for w in now)
                save_prompt = next(
                    (w for w in now
                     if w.get("hwnd") not in before_hwnds
                     and (w.get("title") or "").strip() in save_titles),
                    None,
                )
                verified_gone = (last_known is not None and close_check_error is None
                                 and not still_open and save_prompt is None)
                if verified_gone or time.time() >= poll_deadline:
                    break
                time.sleep(0.3)
            now = last_known if last_known is not None else [dlg]
            still_open = any(w.get("hwnd") == dlg.get("hwnd") for w in now)
            save_prompt = next(
                (w for w in now
                 if w.get("hwnd") not in before_hwnds
                 and (w.get("title") or "").strip() in save_titles),
                None,
            )
            result["editorStillOpen"] = still_open or close_check_error is not None
            result["closed"] = (last_known is not None and close_check_error is None
                                and not still_open and save_prompt is None)
            if close_check_error is not None:
                result["closeCheckError"] = close_check_error
            if save_prompt is not None:
                result["savePromptLeft"] = True
                result["note"] = ("the editor may have unsaved changes; a Save? prompt was left on screen and nothing "
                                  "was answered - resolve it in the UI before continuing")
            elif result["closed"] is False:
                if close_check_error is not None:
                    result["note"] = "could not confirm editor closure (window-list query failed); editor is assumed still open"
                else:
                    result["note"] = "the editor window is still open after a non-blocking close request"

def account_session(session: Session, action: str = "login") -> dict:
    """Visible-only: invoke Help > Log in to Cyncly Account / Logout of Cyncly Account."""
    require_visible_for_menu(session, "account_session")
    _require_main(session)
    act = (action or "login").strip().lower()
    label = {"login": "Log in to Cyncly Account", "logout": "Logout of Cyncly Account"}.get(act)
    if not label:
        raise AppError("invalid_argument", "action must be 'login' or 'logout'")
    menu_command(session, ["Help", label])
    return {"action": act, "menuInvoked": True,
            "note": "Interactive OIDC/browser login or logout is external and is not awaited by MCP."}


def check_for_updates(session: Session) -> dict:
    """Visible+online only: Home > Updates > Check for Updates; returns the observed info prompt if any."""
    require_visible_for_menu(session, "check_for_updates")
    _require_main(session)
    if not session.online:
        raise AppError("requires_online_session", "update checks require an online session", {"online": False})
    _ensure_home(session)
    mw = _require_main(session)
    tab = find_elements(session, window_hwnd=str(mw["hwnd"]), automation_id="UpdatesTab", max_results=2)
    if not tab:
        raise AppError("ui_unavailable", "Home Updates tab not found")
    select(session, tab[0]["id"])
    time.sleep(2.0)
    btn = find_elements(session, window_hwnd=str(mw["hwnd"]), automation_id="CheckForUpdates", max_results=2)
    if not btn:
        btn = find_elements(session, window_hwnd=str(mw["hwnd"]), control_type="Button", name_contains="Check", max_results=5)
    if not btn or not btn[0].get("enabled"):
        raise AppError("ui_unavailable", "Check for Updates button is not available")
    invoke(session, btn[0]["id"])
    deadline = time.time() + 15
    messages = []
    while time.time() < deadline:
        messages.extend(handle_info_prompts(session))
        if messages:
            break
        time.sleep(0.5)
    return {"checkRequested": True, "messages": messages, "onlineMode": session.online}


def install_update(session: Session) -> dict:
    """Updates are installed by the external, elevated updater; MCP never runs it unattended."""
    raise AppError("external_boundary",
                   "Installing updates requires the external updater, elevation (UAC) and an interactive desktop; MCP does not run it",
                   {"requires": ["visible_session", "elevation", "external_updater"],
                    "suggested": "Use the app's Updates page or run Utilities\\Updater.exe interactively."})


def export_dxf_sheets(session: Session, timeout: float = 120.0) -> dict:
    """Visible-only: File > Export > Export DXFs for the current job; collects new DXFs under the job DXFs folder."""
    require_visible_for_menu(session, "export_dxf_sheets")
    _require_main(session)
    job = sync_job(session)
    if not job:
        raise AppError("no_job_open", "open a job before exporting DXFs")
    job_dir = _safe_job_dir(job)
    dxf_dir = job_dir / "DXFs"
    before = {}
    if dxf_dir.exists():
        for p in dxf_dir.rglob("*.dxf"):
            try:
                before[str(p)] = p.stat().st_mtime_ns
            except Exception:
                pass
    menu_command(session, ["File", "Export", "Export DXFs..."])
    deadline = time.time() + max(10.0, timeout)
    messages = []
    new_files = []
    while time.time() < deadline:
        messages.extend(handle_info_prompts(session))
        new_files = []
        if dxf_dir.exists():
            for p in dxf_dir.rglob("*.dxf"):
                try:
                    if p.is_file() and p.stat().st_size > 0 and p.stat().st_mtime_ns != before.get(str(p)):
                        new_files.append({"name": str(p.relative_to(job_dir)), "path": str(p), "size": p.stat().st_size})
                except Exception:
                    pass
        cur = [w for w in windows(session) if not (w.get("title") or "").startswith(_MAIN_PREFIX)]
        if new_files and not cur:
            break
        time.sleep(0.5)
    if not new_files:
        raise AppError("dxf_export_not_found", "no new DXF files were produced", {"dxfsDir": str(dxf_dir), "windows": windows(session)})
    return {"jobId": job, "dxfsDir": str(dxf_dir), "files": new_files, "fileCount": len(new_files), "messages": messages}


def manage_licenses(session: Session) -> dict:
    """Visible-only: Help > Manage Licenses; returns redacted dialog controls/state without loading or exporting license files."""
    require_visible_for_menu(session, "manage_licenses")
    _require_main(session)
    menu_command(session, ["Help", "Manage Licenses"])
    dlg = None
    deadline = time.time() + 15
    while time.time() < deadline:
        for w in other_windows(session):
            if find_elements(session, window_hwnd=str(w["hwnd"]), automation_id="LoadLicense_Button", max_results=1):
                dlg = w
                break
        if dlg:
            break
        time.sleep(0.4)
    if not dlg:
        raise AppError("license_window_missing", "Manage Licenses window did not appear", {"windows": windows(session)})
    hwnd = str(dlg["hwnd"])
    controls = []
    text_values = {}
    try:
        tree = get_tree(session, window_hwnd=hwnd, max_depth=14, max_nodes=500).get("nodes", [])
        for n in tree:
            aid = n.get("automation_id") or ""
            if aid in ("LoadLicense_Button", "ExportLicenseRequest_Button", "RetryConnection_Button",
                       "Refresh_Button", "SwitchAccounts_Button", "LicenseComputer_Button", "Revoke_Button",
                       "ComputerName", "License", "DisplayName", "TranslatedName", "OK_Button", "Cancel_Button"):
                controls.append({"controlType": n.get("control_type"), "name": n.get("name"), "automationId": aid,
                                 "enabled": n.get("enabled")})
            if aid in ("ComputerName", "License", "DisplayName", "LicenseComputer"):
                # Only report presence/length; never expose license or account payloads.
                text_values[aid] = {"present": bool(n.get("name")), "redacted": True}
        return {"windowTitle": dlg.get("title"), "controls": controls, "redactedFields": text_values}
    finally:
        try:
            close_btn = find_elements(session, window_hwnd=hwnd, automation_id="PART_CloseButton", max_results=2)
            if close_btn:
                invoke(session, close_btn[0]["id"]); time.sleep(0.4)
            else:
                wreq(session, "close_window", timeout=15, window_hwnd=hwnd); time.sleep(0.4)
        except Exception:
            pass


_UNITS_CHOICES = {
    "mm": ("mm", "Millimeters_RadioButton"),
    "millimeters": ("mm", "Millimeters_RadioButton"),
    "in": ("in", "Inches_RadioButton"),
    "inches": ("in", "Inches_RadioButton"),
}
_UNITS_DISPLAY_CHOICES = {
    "fractions": "Fractions_RadioButton",
    "decimals": "Decimals_RadioButton",
}
_UNITS_ROUNDING_CHOICES = {
    "sixteenths": "RoundToSixteenths_RadioButton",
    "thirtyseconds": "RoundToThirtySeconds_RadioButton",
    "tenths_mm": "RoundToTenthsMillimeter_RadioButton",
}
_UNITS_RADIO_IDS = (
    "Millimeters_RadioButton",
    "Inches_RadioButton",
    "Fractions_RadioButton",
    "Decimals_RadioButton",
    "RoundToSixteenths_RadioButton",
    "RoundToThirtySeconds_RadioButton",
    "RoundToTenthsMillimeter_RadioButton",
)


def _choice_arg(value: Any, mapping: dict[str, Any], name: str, allowed: tuple[str, ...]) -> str:
    key = value.strip().lower() if isinstance(value, str) else ""
    if key not in mapping:
        raise AppError("invalid_argument", f"{name} must be one of: {', '.join(allowed)}",
                       {"value": value, "allowed": list(allowed)})
    return key


def _toggle_is_on(state: dict) -> bool | None:
    """Interpret a UIA ToggleState from get_state: 0=Off, 1=On, 2=Indeterminate.

    Only On counts as checked. Indeterminate is reported as None so callers must
    decide explicitly instead of treating it as True through bool().
    """
    value = state.get("toggle_state")
    if value == 1:
        return True
    if value == 0:
        return False
    return None


def _radio_selected(session: Session, node_id: str) -> bool:
    st = wreq(session, "get_state", timeout=10, node_id=node_id)
    if "selected" in st:
        return bool(st.get("selected"))
    # UIA ToggleState: 0=Off, 1=On, 2=Indeterminate; only On counts as selected.
    return _toggle_is_on(st) is True


def _read_units_radios(session: Session, hwnd: str) -> dict[str, bool | None]:
    states: dict[str, bool | None] = {}
    for aid in _UNITS_RADIO_IDS:
        els = find_elements(session, window_hwnd=hwnd, automation_id=aid, max_results=2)
        if not els:
            continue
        try:
            states[aid] = _radio_selected(session, els[0]["id"])
        except Exception:
            states[aid] = None
    return states


def _units_from_radios(states: dict[str, bool | None]) -> dict[str, str | None]:
    if states.get("Millimeters_RadioButton"):
        units = "mm"
    elif states.get("Inches_RadioButton"):
        units = "in"
    else:
        units = None
    if states.get("Fractions_RadioButton"):
        display = "fractions"
    elif states.get("Decimals_RadioButton"):
        display = "decimals"
    else:
        display = None
    if states.get("RoundToSixteenths_RadioButton"):
        rounding = "sixteenths"
    elif states.get("RoundToThirtySeconds_RadioButton"):
        rounding = "thirtyseconds"
    elif states.get("RoundToTenthsMillimeter_RadioButton"):
        rounding = "tenths_mm"
    else:
        rounding = None
    return {"units": units, "display": display, "rounding": rounding}


def _select_units_radio(session: Session, hwnd: str, automation_id: str) -> bool:
    for action in ("select", "invoke"):
        els = find_elements(session, window_hwnd=hwnd, automation_id=automation_id, max_results=2)
        if not els:
            return False
        try:
            if action == "select":
                select(session, els[0]["id"])
            else:
                invoke(session, els[0]["id"])
        except Exception:
            continue
        time.sleep(0.3)
        check = find_elements(session, window_hwnd=hwnd, automation_id=automation_id, max_results=2)
        if not check:
            return False
        try:
            if _radio_selected(session, check[0]["id"]):
                return True
        except Exception:
            pass
    check = find_elements(session, window_hwnd=hwnd, automation_id=automation_id, max_results=2)
    if not check:
        return False
    try:
        return _radio_selected(session, check[0]["id"])
    except Exception:
        return False


def set_units(session: Session, units: str, display: str | None = None,
              rounding: str | None = None) -> dict:
    """Visible-only: Tools > Units... select unit/display/rounding radios and accept OK; reports observed state."""
    require_visible_for_menu(session, "set_units")
    unit_key = _choice_arg(units, _UNITS_CHOICES, "units", ("mm", "in", "inches", "millimeters"))
    unit_canonical, unit_radio = _UNITS_CHOICES[unit_key]
    display_key = None
    if display is not None:
        display_key = _choice_arg(display, _UNITS_DISPLAY_CHOICES, "display", ("fractions", "decimals"))
    rounding_key = None
    if rounding is not None:
        rounding_key = _choice_arg(rounding, _UNITS_ROUNDING_CHOICES, "rounding",
                                   ("sixteenths", "thirtyseconds", "tenths_mm"))
    requested = {"units": unit_canonical, "display": display_key, "rounding": rounding_key}
    mw = _require_main(session)
    menu_command(session, ["Tools", "Units..."], window_hwnd=str(mw["hwnd"]))
    dlg = None
    deadline = time.time() + 15
    while time.time() < deadline:
        handle_info_prompts(session)
        for w in _dialog_candidates(session):
            if find_elements(session, window_hwnd=str(w["hwnd"]), automation_id="Millimeters_RadioButton", max_results=1):
                dlg = w
                break
        if dlg:
            break
        time.sleep(0.4)
    if not dlg:
        raise AppError("units_dialog_missing", "Tools > Units dialog did not appear", {"windows": windows(session)})
    hwnd = str(dlg["hwnd"])
    try:
        before_states = _read_units_radios(session, hwnd)
        before = _units_from_radios(before_states)
        targets = [unit_radio]
        if display_key:
            targets.append(_UNITS_DISPLAY_CHOICES[display_key])
        if rounding_key:
            targets.append(_UNITS_ROUNDING_CHOICES[rounding_key])
        for radio in targets:
            if not find_elements(session, window_hwnd=hwnd, automation_id=radio, max_results=1):
                raise AppError("ui_unavailable", f"Units dialog radio button {radio} not found",
                               {"radio": radio, "windows": windows(session)})
            if not _select_units_radio(session, hwnd, radio):
                raise AppError("units_selection_failed", f"Units dialog radio button {radio} was not selected",
                               {"radio": radio, "requested": requested,
                                "radioStates": _read_units_radios(session, hwnd)})
        after_states = _read_units_radios(session, hwnd)
        after = _units_from_radios(after_states)
        mismatches = {}
        if after.get("units") != unit_canonical:
            mismatches["units"] = {"expected": unit_canonical, "actual": after.get("units")}
        if display_key and after.get("display") != display_key:
            mismatches["display"] = {"expected": display_key, "actual": after.get("display")}
        if rounding_key and after.get("rounding") != rounding_key:
            mismatches["rounding"] = {"expected": rounding_key, "actual": after.get("rounding")}
        if mismatches:
            raise AppError("units_selection_failed", "Units dialog radios did not reflect the requested selection",
                           {"mismatches": mismatches, "radioStates": after_states})
        ok = find_elements(session, window_hwnd=hwnd, automation_id="OK_Button", max_results=2)
        if not ok:
            raise AppError("ui_unavailable", "Units dialog OK_Button not found")
        invoke(session, ok[0]["id"])
        messages = []
        deadline = time.time() + 15
        while time.time() < deadline:
            messages.extend(handle_info_prompts(session))
            if not any(w.get("hwnd") == dlg.get("hwnd") for w in windows(session)):
                break
            time.sleep(0.35)
        messages.extend(handle_info_prompts(session))
        closed = not any(w.get("hwnd") == dlg.get("hwnd") for w in windows(session))
        if not closed:
            raise AppError("units_dialog_timeout", "Units dialog did not close after OK",
                           {"requested": requested, "applied": after, "messages": messages,
                            "windows": windows(session)})
        return {
            "requested": requested,
            "applied": after,
            "changed": before != after,
            "before": before,
            "radioStates": after_states,
            "windowTitle": dlg.get("title") or "",
            "dialogClosed": True,
            "persistence": "not_verified",
            "messages": messages,
        }
    finally:
        try:
            if any(w.get("hwnd") == dlg.get("hwnd") for w in windows(session)):
                wreq(session, "close_window", timeout=15, window_hwnd=hwnd)
                time.sleep(0.4)
        except Exception:
            pass


def _find_admin_center_checkbox(session: Session, hwnd: str) -> dict | None:
    els = find_elements(session, window_hwnd=hwnd, control_type="CheckBox", name_contains="Admin", max_results=5)
    if not els:
        els = find_elements(session, window_hwnd=hwnd, control_type="CheckBox",
                            automation_id_contains="Admin", max_results=5)
    return els[0] if els else None


def admin_center(session: Session, enable_admin_controls: bool | None = None) -> dict:
    """Visible-only: Tools > Admin Center... read or toggle 'Enable User Admin Controls', then close the window."""
    require_visible_for_menu(session, "admin_center")
    if enable_admin_controls is not None and not isinstance(enable_admin_controls, bool):
        raise AppError("invalid_argument", "enable_admin_controls must be a boolean or null")
    mw = _require_main(session)
    menu_command(session, ["Tools", "Admin Center..."], window_hwnd=str(mw["hwnd"]))
    dlg = None
    deadline = time.time() + 15
    while time.time() < deadline:
        handle_info_prompts(session)
        for w in _dialog_candidates(session):
            if "Admin Center" in (w.get("title") or "") or _find_admin_center_checkbox(session, str(w["hwnd"])):
                dlg = w
                break
        if dlg:
            break
        time.sleep(0.4)
    if not dlg:
        raise AppError("admin_center_missing", "Tools > Admin Center window did not appear", {"windows": windows(session)})
    hwnd = str(dlg["hwnd"])
    cb = _find_admin_center_checkbox(session, hwnd)
    if not cb:
        boxes = find_elements(session, window_hwnd=hwnd, control_type="CheckBox", max_results=10)
        try:
            wreq(session, "close_window", timeout=15, window_hwnd=hwnd)
            time.sleep(0.4)
        except Exception:
            pass
        raise AppError("ui_unavailable", "Enable User Admin Controls checkbox not found in Admin Center",
                       {"windowTitle": dlg.get("title") or "", "checkboxes": [b.get("name") for b in boxes]})
    control = {"controlType": cb.get("control_type"), "name": cb.get("name") or "",
               "automationId": cb.get("automation_id") or "", "enabled": cb.get("enabled")}
    messages: list[str] = []
    result: dict | None = None
    try:
        try:
            st = wreq(session, "get_state", timeout=10, node_id=cb["id"])
            if "toggle_state" not in st:
                raise AppError("ui_unavailable", "Admin Center checkbox does not expose TogglePattern state")
            state = st.get("toggle_state")
            if state not in (0, 1):
                raise AppError("ui_unavailable", "Admin Center checkbox has an indeterminate ToggleState",
                               {"toggleState": state})
            before = state == 1
        except AppError:
            raise
        except Exception as ex:
            raise AppError("ui_unavailable", f"could not read Admin Center checkbox state: {ex}")
        after = before
        toggled = False
        if enable_admin_controls is not None and before != bool(enable_admin_controls):
            try:
                wreq(session, "toggle", timeout=15, node_id=cb["id"])
            except Exception as ex:
                raise AppError("ui_unavailable", f"could not toggle Admin Center checkbox: {ex}")
            toggled = True
            time.sleep(0.3)
            try:
                st = wreq(session, "get_state", timeout=10, node_id=cb["id"])
            except Exception as ex:
                raise AppError("ui_unavailable", f"could not re-read Admin Center checkbox state: {ex}")
            if "toggle_state" not in st:
                raise AppError("ui_unavailable", "Admin Center checkbox state is unreadable after toggle")
            state = st.get("toggle_state")
            if state not in (0, 1):
                raise AppError("ui_unavailable", "Admin Center checkbox has an indeterminate ToggleState after toggle",
                               {"toggleState": state})
            after = state == 1
            if after != bool(enable_admin_controls):
                raise AppError("admin_controls_toggle_failed", "Admin Center checkbox did not change as requested",
                               {"expected": bool(enable_admin_controls), "before": before, "after": after})
        ok = find_elements(session, window_hwnd=hwnd, automation_id="OK_Button", max_results=2)
        if not ok:
            ok = find_elements(session, window_hwnd=hwnd, control_type="Button", name="OK", max_results=2)
        ok_invoked = False
        fallback_close = False
        if ok:
            invoke(session, ok[0]["id"])
            ok_invoked = True
            deadline = time.time() + 10
            while time.time() < deadline and any(w.get("hwnd") == dlg.get("hwnd") for w in windows(session)):
                messages.extend(handle_info_prompts(session))
                time.sleep(0.3)
            if any(w.get("hwnd") == dlg.get("hwnd") for w in windows(session)):
                wreq(session, "close_window", timeout=15, window_hwnd=hwnd)
                fallback_close = True
                time.sleep(0.4)
        else:
            wreq(session, "close_window", timeout=15, window_hwnd=hwnd)
            fallback_close = True
            time.sleep(0.4)
        messages.extend(handle_info_prompts(session))
        closed = not any(w.get("hwnd") == dlg.get("hwnd") for w in windows(session))
        notes: list[str] = []
        if toggled and not ok_invoked:
            notes.append("OK button was not found; the window was closed directly and the toggled value may be unsaved")
        elif toggled and fallback_close:
            notes.append("the window did not close after OK; it was closed directly and the toggled value may be unsaved")
        if not closed:
            notes.append("the Admin Center window was still open after close attempts")
        if ok_invoked and not fallback_close:
            closed_via = "ok" if closed else "none"
            saved = True if closed else None
        elif ok_invoked:
            closed_via = "ok_then_close_window" if closed else "none"
            saved = False if toggled else None
        else:
            closed_via = "close_window" if closed else "none"
            saved = False if toggled else None
        result = {
            "windowTitle": dlg.get("title") or "",
            "control": control,
            "requested": enable_admin_controls,
            "before": before,
            "after": after,
            "changed": before != after,
            "toggled": toggled,
            "okInvoked": ok_invoked,
            "closed": closed,
            "closedVia": closed_via,
            "saved": saved,
            "persistence": "not_verified",
            "messages": messages,
        }
        if notes:
            result["note"] = "; ".join(notes)
        return result
    finally:
        # Only clean up when exiting with an exception; a normal result already
        # reflects the final closed state after its own close attempts.
        if result is None:
            try:
                if any(w.get("hwnd") == dlg.get("hwnd") for w in windows(session)):
                    wreq(session, "close_window", timeout=15, window_hwnd=hwnd)
                    time.sleep(0.4)
            except Exception:
                pass


def export_cutlist(session: Session, format: str = "csv", dest_dir: str = "") -> dict:
    """Visible-only: File > Export > Export Cutlist using the Cutlist Export dialog."""
    require_visible_for_menu(session, "export_cutlist")
    _require_main(session)
    job = sync_job(session)
    if not job:
        raise AppError("no_job_open", "open a job before exporting a cutlist")
    if not (dest_dir or "").strip():
        raise AppError("invalid_path", "dest_dir is required for export_cutlist")
    fmt = (format or "csv").strip().lower()
    radio_map = {"csv": "CSV_RadioButton", "text": "Txt_RadioButton", "txt": "Txt_RadioButton",
                 "standard": "Txt_RadioButton", "tiger": "Tiger_RadioButton", "tigerstop": "Tiger_RadioButton",
                 "razor": "Razor_RadioButton", "razorgage": "Razor_RadioButton"}
    radio = radio_map.get(fmt)
    if not radio:
        raise AppError("invalid_argument", "format must be csv/text/tiger/razor", {"format": format})
    dest = _validate_user_dir(dest_dir, role="dest_dir", create=True)
    mw = _require_main(session)
    tabs = find_elements(session, window_hwnd=str(mw["hwnd"]), automation_id="Cutlist_TabItem", max_results=5)
    if not tabs:
        raise AppError("ui_unavailable", "Cutlist tab not found")
    select(session, min(tabs, key=lambda n: n.get("depth", 999))["id"])
    time.sleep(0.8)
    menu_command(session, ["File", "Export", "Export Cutlist..."])
    # handle_notices=False: this is a visible-only tool, so a leftover "Save Changes?"
    # must be surfaced, not answered Yes by wait_for_window's default.
    dlg, _ = wait_for_window(session, lambda w: "cutlist export" in (w.get("title") or "").lower()
                             or "Cutlist Export" in (w.get("title") or ""), 15, handle_notices=False)
    if not dlg:
        # Some locales may localize the title; locate the top-level dialog with Exp_Button.
        deadline = time.time() + 8
        while time.time() < deadline:
            for w in other_windows(session):
                if find_elements(session, window_hwnd=str(w["hwnd"]), automation_id="Exp_Button", max_results=1):
                    dlg = w
                    break
            if dlg:
                break
            time.sleep(0.4)
    if not dlg:
        raise AppError("cutlist_dialog_missing", "Cutlist Export dialog did not appear", {"windows": windows(session)})
    hwnd = str(dlg["hwnd"])
    try:
        rad = find_elements(session, window_hwnd=hwnd, automation_id=radio, max_results=2)
        if not rad:
            raise AppError("ui_unavailable", f"Cutlist Export radio {radio} not found")
        try:
            invoke(session, rad[0]["id"])
        except Exception:
            select(session, rad[0]["id"])
        time.sleep(0.3)
        loc = find_elements(session, window_hwnd=hwnd, automation_id="Loc_TextBox", max_results=2)
        if not loc:
            raise AppError("ui_unavailable", "Cutlist Export location field not found")
        wreq(session, "set_value", timeout=15, node_id=loc[0]["id"], value=str(dest))
        time.sleep(0.3)
        exp = find_elements(session, window_hwnd=hwnd, automation_id="Exp_Button", max_results=2)
        if not exp or not exp[0].get("enabled"):
            raise AppError("ui_unavailable", "Cutlist Export button is not enabled")
        invoke(session, exp[0]["id"])
        deadline = time.time() + 60
        messages = []
        while time.time() < deadline:
            messages.extend(handle_info_prompts(session))
            cur = windows(session)
            if not any((w.get("hwnd") == dlg["hwnd"]) for w in cur):
                break
            time.sleep(0.4)
        ok = find_elements(session, window_hwnd=hwnd, automation_id="OK_Button", max_results=2)
        if ok:
            invoke(session, ok[0]["id"])
        deadline = time.time() + 10
        while time.time() < deadline and any((w.get("hwnd") == dlg["hwnd"]) for w in windows(session)):
            time.sleep(0.3)
        files = []
        for p in sorted(dest.rglob("*")):
            if p.is_file():
                files.append({"name": str(p.relative_to(dest)), "size": p.stat().st_size})
        return {"jobId": job, "format": fmt, "destination": str(dest), "files": files, "fileCount": len(files), "messages": messages}
    finally:
        # Best effort cancel if still open.
        try:
            if any((w.get("hwnd") == dlg["hwnd"]) for w in windows(session)):
                cancel = find_elements(session, window_hwnd=hwnd, automation_id="Cancel_Button", max_results=2)
                if cancel:
                    invoke(session, cancel[0]["id"])
        except Exception:
            pass


def export_html_report(session: Session, tab: str = "cutlist", timeout: float = 30.0) -> dict:
    """Visible-only: File > Export > Export to HTML for Cutlist/Order/Pricing, collecting Reports/*.html outputs."""
    require_visible_for_menu(session, "export_html_report")
    _require_main(session)
    job = sync_job(session)
    if not job:
        raise AppError("no_job_open", "open a job before exporting an HTML report")
    tab_map = {"cutlist": "Cutlist_TabItem", "order": "Order_TabItem", "pricing": "Pricing_TabItem", "price": "Pricing_TabItem"}
    aid = tab_map.get((tab or "").strip().lower())
    if not aid:
        raise AppError("invalid_argument", "tab must be cutlist, order or pricing", {"tab": tab})
    mw = _require_main(session)
    tabs = find_elements(session, window_hwnd=str(mw["hwnd"]), automation_id=aid, max_results=5)
    if not tabs:
        raise AppError("ui_unavailable", f"{aid} not found")
    select(session, min(tabs, key=lambda n: n.get("depth", 999))["id"])
    time.sleep(0.8)
    job_dir = _safe_job_dir(job)
    reports = job_dir / "Reports"
    before = {}
    if reports.exists():
        for p in reports.rglob("*"):
            if p.is_file():
                try:
                    before[str(p)] = p.stat().st_mtime_ns
                except Exception:
                    pass
    started = time.time()
    menu_command(session, ["File", "Export", "Export to HTML..."])
    # Some tabs open a Cutlist Printing Options dialog.
    deadline = time.time() + 8
    dlg = None
    while time.time() < deadline:
        for w in other_windows(session):
            if find_elements(session, window_hwnd=str(w["hwnd"]), automation_id="OK_Button", max_results=1):
                dlg = w
                break
        if dlg:
            break
        time.sleep(0.4)
    messages = []
    if dlg:
        ok = find_elements(session, window_hwnd=str(dlg["hwnd"]), automation_id="OK_Button", max_results=2)
        if ok:
            invoke(session, ok[0]["id"])
    deadline = time.time() + max(10.0, timeout)
    new_files = []
    while time.time() < deadline:
        messages.extend(handle_info_prompts(session))
        new_files = []
        if reports.exists():
            for p in reports.rglob("*"):
                if p.is_file() and p.suffix.lower() in (".html", ".htm"):
                    try:
                        if p.stat().st_mtime_ns != before.get(str(p)) and p.stat().st_size > 0:
                            new_files.append({"name": str(p.relative_to(job_dir)), "path": str(p), "size": p.stat().st_size})
                    except Exception:
                        pass
        if new_files:
            break
        time.sleep(0.5)
    if not new_files:
        raise AppError("html_report_not_found", "no new HTML report was produced", {"reportsDir": str(reports), "windows": windows(session)})
    return {"jobId": job, "tab": tab, "reports": new_files, "messages": messages}


def export_pricing_csv(session: Session, dest_path: str, run_name: str | None = None,
                       overwrite: bool = False) -> dict:
    """Export the selected pricing run to CSV through Pricing > Export (SaveFileDialog)."""
    _require_main(session)
    job = sync_job(session)
    if not job:
        raise AppError("no_job_open", "open a job before exporting pricing CSV")
    p = Path(dest_path)
    if not p.is_absolute():
        raise AppError("invalid_path", "dest_path must be an absolute path", {"path": dest_path})
    if p.suffix.lower() != ".csv":
        raise AppError("invalid_path", "dest_path must end with .csv", {"path": dest_path})
    parent = _validate_user_dir(str(p.parent), role="output directory", create=False)
    out = parent / p.name
    if out.exists() and not out.is_file():
        raise AppError("invalid_path", "dest_path exists and is not a file", {"path": str(out)})
    data = parse_pricing_file(job)
    runs = data.get("runs", [])
    if not runs:
        raise AppError("no_pricing_runs", "this job has no pricing runs to export")
    target_run = run_name or (data.get("latestRun") or {}).get("name")
    if not target_run or target_run not in [r.get("name") for r in runs]:
        raise AppError("pricing_run_not_found", f"pricing run {run_name!r} was not found", {"runs": [r.get("name") for r in runs]})
    backup = None
    existed = out.exists()
    if existed:
        if not overwrite:
            raise AppError("output_exists", "CSV destination already exists; pass overwrite=true to back it up and replace", {"path": str(out)})
        backup = BACKUPS.backup_paths("pricing_csv", job, [out], label=target_run)
        try:
            out.unlink()
        except Exception as ex:
            raise AppError("overwrite_prepare_failed", f"could not replace existing CSV after backup: {ex}", {"backup": backup})
    mw = _require_main(session)
    tabs = find_elements(session, window_hwnd=str(mw["hwnd"]), automation_id="Pricing_TabItem", max_results=5)
    if not tabs:
        raise AppError("ui_unavailable", "Pricing tab not found")
    select(session, min(tabs, key=lambda n: n.get("depth", 999))["id"])
    time.sleep(0.8)
    mw = _require_main(session)
    _select_pricing_run(session, mw, target_run)
    messages = []
    deadline = time.time() + 20
    export_btn = None
    while time.time() < deadline:
        messages.extend(handle_auto_prompts(session))
        export_btn = find_elements(session, window_hwnd=str(mw["hwnd"]), automation_id="Export_Button", max_results=2)
        if export_btn and export_btn[0].get("enabled"):
            break
        time.sleep(0.5)
    if not export_btn or not export_btn[0].get("enabled"):
        raise AppError("pricing_export_not_ready", "Pricing Export button did not become enabled after selecting the run",
                       {"runName": target_run, "messages": messages})
    _drain_prompts(session)
    invoke(session, export_btn[0]["id"])
    picker, _ = wait_for_window(
        session,
        lambda w: (w.get("class") or "") == "#32770" and (w.get("process") or "").lower() == "mozaik.exe",
        20,
    )
    if not picker:
        raise AppError("save_dialog_missing", "pricing CSV Save File dialog did not appear", {"windows": windows(session)})
    hwnd = str(picker["hwnd"])
    edit = find_elements(session, window_hwnd=hwnd, control_type="Edit", automation_id="1001", max_results=3)
    if not edit:
        edit = find_elements(session, window_hwnd=hwnd, control_type="Edit", name="文件名:", max_results=3)
    if not edit:
        raise AppError("ui_unavailable", "Save File filename field (1001) not found")
    wreq(session, "set_value", timeout=15, node_id=edit[0]["id"], value=str(out))
    time.sleep(0.4)
    save_btn = find_elements(session, window_hwnd=hwnd, control_type="Button", automation_id="1", max_results=3)
    if not save_btn:
        raise AppError("ui_unavailable", "Save File Save button (1) not found")
    _drain_prompts(session)
    invoke(session, save_btn[0]["id"])
    deadline = time.time() + 90
    completed = False
    while time.time() < deadline:
        messages.extend(handle_auto_prompts(session))
        cur = windows(session)
        dlg_open = any((w.get("class") or "") == "#32770" for w in cur)
        if not dlg_open and out.exists() and out.is_file() and out.stat().st_size > 0:
            time.sleep(0.4)
            if out.exists() and out.stat().st_size > 0:
                completed = True
                break
        if not dlg_open and not out.exists():
            unknown = [w for w in other_windows(session) if (w.get("title") or "") not in ("Complete", "Done.")]
            if unknown:
                raise action_required(session, unknown[0], "unexpected dialog while exporting pricing CSV")
        time.sleep(0.4)
    if not completed:
        raise AppError("pricing_csv_export_timeout", "CSV file was not written by Mozaik", {"path": str(out), "windows": windows(session)})
    # The app may raise a "Finished" information dialog after writing the CSV.
    messages.extend(_settle_design_operation(session, 2.0))
    try:
        text = out.read_text(encoding="utf-8-sig", errors="replace")
    except Exception:
        text = ""
    preview = text.splitlines()[:10]
    return {"jobId": job, "runName": target_run, "path": str(out), "bytes": out.stat().st_size,
            "lineCount": len(text.splitlines()), "preview": preview, "overwritten": existed,
            "backup": backup, "messages": messages}


_JOB_MANAGER_COLUMNS = ["Customer", "JobAbbr", "DateModified", "User", "Status", "Tag",
                        "DateCreated", "Address1", "Address2", "Phone", "Email", "Category"]


def _open_job_manager_settings(session: Session) -> dict:
    _ensure_home(session)
    mw = _require_main(session)
    _drain_prompts(session)
    btn = find_elements(session, window_hwnd=str(mw["hwnd"]), automation_id="Settings_Button", max_results=2)
    if not btn or not btn[0].get("enabled"):
        raise AppError("ui_unavailable", "Home Settings button is not available")
    invoke(session, btn[0]["id"])
    dlg, _ = wait_for_window(session, lambda w: (w.get("title") or "") == "Job Manager Settings", 15)
    if not dlg:
        raise AppError("job_manager_settings_dialog_missing", "Job Manager Settings dialog did not appear", {"windows": windows(session)})
    return dlg


def _read_job_manager_columns(session: Session, hwnd: str) -> dict:
    result = {}
    for name in _JOB_MANAGER_COLUMNS:
        els = find_elements(session, window_hwnd=hwnd, control_type="CheckBox", name=name, max_results=3)
        if not els:
            raise AppError("ui_unavailable", f"Job Manager column checkbox {name!r} not found")
        st = wreq(session, "get_state", timeout=10, node_id=els[0]["id"])
        checked = _toggle_is_on(st)
        if checked is None:
            raise AppError("ui_unavailable", f"Job Manager column checkbox {name!r} has an indeterminate ToggleState",
                           {"column": name, "toggleState": st.get("toggle_state")})
        result[name] = checked
    return result


def get_job_manager_settings(session: Session) -> dict:
    """Read Home > Settings (Job Manager Settings) visibility columns; closes dialog with Cancel."""
    dlg = _open_job_manager_settings(session)
    hwnd = str(dlg["hwnd"])
    try:
        columns = _read_job_manager_columns(session, hwnd)
        return {"columns": columns}
    finally:
        cancel = find_elements(session, window_hwnd=hwnd, automation_id="Cancel_Button", max_results=2)
        if cancel:
            try:
                invoke(session, cancel[0]["id"]); time.sleep(0.4)
            except Exception:
                pass


def update_settings(session: Session, *, columns: dict[str, bool]) -> dict:
    """Update Job Manager Settings column visibility via Home > Settings, with settings backup and dialog re-open verification."""
    if not isinstance(columns, dict) or not columns:
        raise AppError("invalid_argument", "columns must be a non-empty object of column name to boolean")
    wanted = {}
    lower_map = {name.casefold(): name for name in _JOB_MANAGER_COLUMNS}
    for key, val in columns.items():
        canonical = lower_map.get(str(key).strip().casefold())
        if not canonical:
            raise AppError("invalid_argument", f"unknown Job Manager column {key!r}", {"columns": _JOB_MANAGER_COLUMNS})
        if not isinstance(val, bool):
            raise AppError("invalid_argument", f"column {key!r} must be boolean")
        wanted[canonical] = val
    settings_dir = paths.app_dir() / "Settings"
    sources = [p for p in sorted(settings_dir.iterdir()) if p.is_file()] if settings_dir.exists() else []
    backup = BACKUPS.backup_paths("settings", "job_manager", sources, label="job-manager")
    dlg = _open_job_manager_settings(session)
    hwnd = str(dlg["hwnd"])
    before = _read_job_manager_columns(session, hwnd)
    for name, desired in wanted.items():
        els = find_elements(session, window_hwnd=hwnd, control_type="CheckBox", name=name, max_results=3)
        if not els:
            raise AppError("ui_unavailable", f"Job Manager column checkbox {name!r} not found")
        st = wreq(session, "get_state", timeout=10, node_id=els[0]["id"])
        current = _toggle_is_on(st)
        if current is None:
            raise AppError("ui_unavailable", f"Job Manager column checkbox {name!r} has an indeterminate ToggleState",
                           {"column": name, "toggleState": st.get("toggle_state"), "backup": backup})
        if current != desired:
            wreq(session, "toggle", timeout=15, node_id=els[0]["id"])
            time.sleep(0.25)
    after_toggle = _read_job_manager_columns(session, hwnd)
    mismatches = {k: {"expected": v, "actual": after_toggle.get(k)} for k, v in wanted.items() if after_toggle.get(k) != v}
    if mismatches:
        raise AppError("settings_toggle_failed", "Job Manager Settings checkboxes did not change as requested",
                       {"mismatches": mismatches, "backup": backup})
    ok = find_elements(session, window_hwnd=hwnd, automation_id="OK_Button", max_results=2)
    if not ok:
        raise AppError("ui_unavailable", "Job Manager Settings OK button not found")
    invoke(session, ok[0]["id"])
    deadline = time.time() + 10
    while time.time() < deadline and any((w.get("title") or "") == "Job Manager Settings" for w in windows(session)):
        handle_auto_prompts(session); time.sleep(0.3)
    if any((w.get("title") or "") == "Job Manager Settings" for w in windows(session)):
        raise AppError("job_manager_settings_stuck", "Job Manager Settings dialog did not close after OK", {"windows": windows(session)})
    messages = handle_auto_prompts(session)
    # Re-open the dialog to verify this session accepts the new values.
    dlg2 = _open_job_manager_settings(session)
    hwnd2 = str(dlg2["hwnd"])
    try:
        verified = _read_job_manager_columns(session, hwnd2)
        bad = {k: {"expected": v, "actual": verified.get(k)} for k, v in wanted.items() if verified.get(k) != v}
        if bad:
            raise AppError("settings_not_applied", "Job Manager Settings did not retain the new values", {"mismatches": bad, "backup": backup})
    finally:
        cancel = find_elements(session, window_hwnd=hwnd2, automation_id="Cancel_Button", max_results=2)
        if cancel:
            try:
                invoke(session, cancel[0]["id"]); time.sleep(0.4)
            except Exception:
                pass
    return {"updatedColumns": wanted, "columnsBefore": before, "columnsAfter": verified,
            "verifiedByDialogReopen": True, "backup": backup, "messages": messages}


_ROOM_SETTING_FIELDS = {
    "wallheight": ("WallHeights_TextBox", "wallHeight", "heights", False),
    "h_walls": ("WallHeights_TextBox", "wallHeight", "heights", False),
    "soffitheight": ("SoffitHeight_TextBox", "soffitHeight", "heights", False),
    "h_soffit": ("SoffitHeight_TextBox", "soffitHeight", "heights", False),
    "basecabinetheight": ("BaseCabHeight_TextBox", "baseCabinetHeight", "heights", False),
    "h_basecab": ("BaseCabHeight_TextBox", "baseCabinetHeight", "heights", False),
    "wallcabinetheight": ("WallCabHeight_TextBox", "wallCabinetHeight", "heights", False),
    "h_wallcab": ("WallCabHeight_TextBox", "wallCabinetHeight", "heights", False),
    "fridgecabinetheight": ("FridgeCabHeight_TextBox", "fridgeCabinetHeight", "heights", False),
    "h_fridgecab": ("FridgeCabHeight_TextBox", "fridgeCabinetHeight", "heights", False),
    "rangehoodheight": ("HoodCabHeight_TextBox", "rangeHoodHeight", "heights", False),
    "h_rangecab": ("HoodCabHeight_TextBox", "rangeHoodHeight", "heights", False),
    "vanitycabinetheight": ("VanityCabHeight_TextBox", "vanityCabinetHeight", "heights", False),
    "h_vanitycab": ("VanityCabHeight_TextBox", "vanityCabinetHeight", "heights", False),
    "wallthickness": ("WallThicknesses_TextBox", "wallThickness", "heights", False),
    "wallthicknesses": ("WallThicknesses_TextBox", "wallThickness", "heights", False),
    "walldepth": ("WallCabDepth_TextBox", "wallDepth", "depths", False),
    "d_wall": ("WallCabDepth_TextBox", "wallDepth", "depths", False),
    "basedepth": ("BaseCabDepth_TextBox", "baseDepth", "depths", False),
    "d_base": ("BaseCabDepth_TextBox", "baseDepth", "depths", False),
    "talldepth": ("TallCabDepth_TextBox", "tallDepth", "depths", False),
    "d_tall": ("TallCabDepth_TextBox", "tallDepth", "depths", False),
    "fridgeclearance": ("FridgeClearance_TextBox", "fridgeClearance", "clearances", True),
    "cl_fridge": ("FridgeClearance_TextBox", "fridgeClearance", "clearances", True),
    "windowclearance": ("WindowClearance_TextBox", "windowClearance", "clearances", True),
    "cl_window": ("WindowClearance_TextBox", "windowClearance", "clearances", True),
    "doorclearance": ("DoorClearance_TextBox", "doorClearance", "clearances", True),
    "cl_door": ("DoorClearance_TextBox", "doorClearance", "clearances", True),
    "rangeclearance": ("RangeClearance_TextBox", "rangeClearance", "clearances", True),
    "cl_range": ("RangeClearance_TextBox", "rangeClearance", "clearances", True),
}


def update_room_settings(session: Session, settings: dict[str, Any], room: str | None = None,
                         save: bool = True) -> dict:
    """Update visible Room Heights values through Room tab text boxes, with backup and save/verify."""
    if not isinstance(settings, dict) or not settings:
        raise AppError("invalid_argument", "settings must be a non-empty object")
    normalized: dict[str, tuple[str, float, str, str]] = {}
    for key, raw in settings.items():
        spec = _ROOM_SETTING_FIELDS.get(str(key).strip().lower())
        if not spec:
            raise AppError("unsupported_room_setting", f"unsupported room setting: {key!r}",
                           {"supported": sorted({v[1] for v in _ROOM_SETTING_FIELDS.values()})})
        aid, canonical, group, allow_zero = spec
        if isinstance(raw, bool) or not isinstance(raw, (int, float, str)):
            raise AppError("invalid_argument", f"setting {key!r} must be numeric")
        try:
            value = float(raw)
        except Exception:
            raise AppError("invalid_argument", f"setting {key!r} must be numeric")
        if value < 0 or (value == 0 and not allow_zero) or value > 100000:
            raise AppError("invalid_argument", f"setting {key!r} is out of range", {"value": value})
        normalized[canonical] = (aid, value, str(int(value)) if value.is_integer() else f"{value:.4f}".rstrip("0").rstrip("."), group)
    _require_main(session)
    job = sync_job(session)
    if not job:
        raise AppError("no_job_open", "open a job before updating room settings")
    mw = _ensure_room_tab(session)
    if room:
        _room_combo_select(session, mw, room)
    old_name, title = _room_viewer_room_name(session, mw)
    if not old_name:
        raise AppError("room_select_unverified", "could not determine the active room from Room Viewer")
    jd = _safe_job_dir(job)
    sources = sorted(jd.glob("Room*.des")) + [jd / "SavedViews.xml"]
    backup = BACKUPS.backup_paths("room", job, [p for p in sources if p.exists()], label=f"{old_name}-settings")
    mw = _ensure_room_tab(session)
    for group in ("heights", "depths", "clearances"):
        group_fields = [c for c, v in normalized.items() if v[3] == group]
        if not group_fields:
            continue
        tab_nodes = []
        if group == "heights":
            tab_nodes = find_elements(session, window_hwnd=str(mw["hwnd"]), automation_id="Heights_TabItem", max_results=2)
        elif group == "depths":
            tab_nodes = find_elements(session, window_hwnd=str(mw["hwnd"]), automation_id="Depths_TabItem", max_results=2)
        else:
            tree = get_tree(session, window_hwnd=str(mw["hwnd"]), max_depth=18, max_nodes=1500)["nodes"]
            by_id = {n["id"]: n for n in tree}
            text = next((n for n in tree if (n.get("control_type") == "Text" and (n.get("name") or "").strip() == "Clearances")), None)
            if text:
                par = by_id.get(text.get("parent_id"))
                tab_nodes = [par if par and par.get("control_type") == "TabItem" else text]
        if tab_nodes:
            try:
                select(session, tab_nodes[0]["id"]); time.sleep(0.5)
            except Exception:
                pass
        else:
            raise AppError("room_setting_tab_missing", f"room sub-tab for {group} was not found")
        for canonical in group_fields:
            aid, value, text, _group = normalized[canonical]
            els = find_elements(session, window_hwnd=str(mw["hwnd"]), automation_id=aid, max_results=2)
            if not els:
                raise AppError("room_setting_field_missing", f"room field {aid} is not visible", {"field": canonical})
            wreq(session, "set_value", timeout=15, node_id=els[0]["id"], value=text)
            time.sleep(0.25)
    messages = []
    save_btn = find_elements(session, window_hwnd=str(mw["hwnd"]), automation_id="Save_Button", max_results=2)
    if save_btn and save_btn[0].get("enabled"):
        try:
            invoke(session, save_btn[0]["id"])
            time.sleep(0.5)
        except Exception:
            pass
    messages.extend(handle_auto_prompts(session))
    persisted = None
    applied = {}
    if save:
        save_job(session, job)
        from . import readonly_catalog
        rooms_after = readonly_catalog.get_rooms(_safe_job_dir(job), max_products=0).get("rooms", [])
        target_room = next((r for r in rooms_after if (r.get("name") or "").casefold() == old_name.casefold()), None)
        if not target_room:
            raise AppError("room_settings_not_persisted", "room disappeared after saving settings", {"room": old_name, "backup": backup})
        actual_parms = target_room.get("roomParms") or {}
        mismatches = {}
        for canonical, (_aid, expected, _text, _group) in normalized.items():
            actual = actual_parms.get(canonical)
            applied[canonical] = actual
            try:
                okval = actual is not None and abs(float(actual) - float(expected)) <= 0.01
            except Exception:
                okval = False
            if not okval:
                mismatches[canonical] = {"expected": expected, "actual": actual}
        if mismatches:
            raise AppError("room_settings_not_applied", "room settings were not persisted as requested",
                           {"room": old_name, "mismatches": mismatches, "backup": backup})
        persisted = True
    else:
        for canonical, (_aid, expected, _text, _group) in normalized.items():
            applied[canonical] = expected
    return {"jobId": job, "room": old_name, "applied": applied, "persisted": persisted,
            "backup": backup, "messages": messages}


def _current_room_and_job(session: Session) -> tuple[str, str]:
    _require_main(session)
    job = sync_job(session)
    if not job:
        raise AppError("no_job_open", "open a job before editing Room design")
    mw = _ensure_room_tab(session)
    room, title = _room_viewer_room_name(session, mw)
    if not room:
        raise AppError("room_select_unverified", "could not determine the active room from Room Viewer")
    return job, room


def _select_tab_room(session: Session, mw: dict, room: str) -> None:
    combo = find_elements(session, window_hwnd=str(mw["hwnd"]), automation_id="Room_ComboBox", max_results=2)
    if not combo:
        raise AppError("ui_unavailable", "Room selector not found on the active tab")
    item, available = _select_combo_item(session, combo[0]["id"], room, allow_indexed=True)
    if not item:
        raise AppError("room_not_found", f"room {room!r} was not found", {"available": available})


def _room_design_backup(job: str, room: str, label: str) -> dict:
    jd = _safe_job_dir(job)
    sources = sorted(jd.glob("Room*.des")) + [jd / "SavedViews.xml"]
    return BACKUPS.backup_paths("room_design", job, [p for p in sources if p.exists()], label=f"{room}-{label}")


def autobuild_tops(session: Session, room: str | None = None, save: bool = True) -> dict:
    """Invoke Tops > Autobuild Tops for the active/specified room, backing up Room files first."""
    job, current = _current_room_and_job(session)
    target = room or current
    mw = _require_main(session)
    tabs = find_elements(session, window_hwnd=str(mw["hwnd"]), automation_id="Tops_TabItem", max_results=4)
    if not tabs:
        raise AppError("ui_unavailable", "Tops tab not found")
    select(session, min(tabs, key=lambda n: n.get("depth", 999))["id"])
    time.sleep(0.8)
    mw = _require_main(session)
    _select_tab_room(session, mw, target)
    from . import readonly_catalog
    before = _room_counts_from_rooms(readonly_catalog.get_rooms(_safe_job_dir(job), max_products=0), target)
    backup = _room_design_backup(job, target, "tops")
    _drain_prompts(session)
    btn = find_elements(session, window_hwnd=str(mw["hwnd"]), automation_id="AutoTops_Button", max_results=2)
    if not btn or not btn[0].get("enabled"):
        raise AppError("ui_unavailable", "Autobuild Tops button is not available")
    invoke(session, btn[0]["id"])
    messages = _settle_design_operation(session, 2.0)
    if save:
        save_job(session, job)
        after = _room_counts_from_rooms(readonly_catalog.get_rooms(_safe_job_dir(job), max_products=0), target)
        return {"jobId": job, "room": target, "action": "autobuild_tops", "persisted": True,
                "countsBefore": before, "countsAfter": after, "changed": before != after,
                "backup": backup, "messages": messages}
    return {"jobId": job, "room": target, "action": "autobuild_tops", "persisted": False,
            "countsBefore": before, "backup": backup, "messages": messages}


def _room_counts_from_rooms(data: dict, room: str) -> dict:
    for r in data.get("rooms", []):
        if (r.get("name") or "").casefold() == room.casefold():
            return r.get("counts") or {}
    return {}


def _settle_design_operation(session: Session, timeout: float = 2.0) -> list[str]:
    messages = []
    deadline = time.time() + float(timeout)
    while time.time() < deadline:
        messages.extend(handle_auto_prompts(session))
        cur = windows(session)
        busy = any((w.get("title") or "") in ("Please Wait", "Pricing", "Estimating", "Building", "Autobuild") for w in cur)
        if not busy:
            unknown = other_windows(session)
            if unknown:
                raise action_required(session, unknown[0])
        time.sleep(0.35)
    messages.extend(handle_auto_prompts(session))
    return messages


_MOLDING_CHECKBOXES = {
    "ceiling": "AMCeil_CheckBox",
    "crown": "AMCrown_CheckBox",
    "lightrail": "AMLRail_CheckBox",
    "light_rail": "AMLRail_CheckBox",
    "light rail": "AMLRail_CheckBox",
    "chairrail": "AMChair_CheckBox",
    "chair_rail": "AMChair_CheckBox",
    "chair rail": "AMChair_CheckBox",
    "baseboards": "AMBase_CheckBox",
    "baseboard": "AMBase_CheckBox",
    "toeskins": "AMToeSkins_CheckBox",
    "toe_skins": "AMToeSkins_CheckBox",
    "toe skins": "AMToeSkins_CheckBox",
}


def autobuild_molding(session: Session, room: str | None = None,
                      selections: dict[str, bool] | None = None, save: bool = True) -> dict:
    """Autobuild Molding: toggle Automatic Molding checkboxes, accept OK, backup/save/verify counts."""
    job, current = _current_room_and_job(session)
    target = room or current
    selected: dict[str, bool] = {}
    if selections is not None:
        if not isinstance(selections, dict) or not selections:
            raise AppError("invalid_argument", "selections must be a non-empty object of molding types to booleans")
        for key, val in selections.items():
            aid = _MOLDING_CHECKBOXES.get(str(key).strip().lower())
            if not aid:
                raise AppError("invalid_argument", f"unknown molding type {key!r}",
                               {"supported": ["ceiling", "crown", "lightRail", "chairRail", "baseboards", "toeSkins"]})
            if not isinstance(val, bool):
                raise AppError("invalid_argument", f"molding selection {key!r} must be boolean")
            selected[aid] = val
    mw = _require_main(session)
    tabs = find_elements(session, window_hwnd=str(mw["hwnd"]), automation_id="Molding_TabItem", max_results=4)
    if not tabs:
        raise AppError("ui_unavailable", "Molding tab not found")
    select(session, min(tabs, key=lambda n: n.get("depth", 999))["id"])
    time.sleep(0.8)
    mw = _require_main(session)
    _select_tab_room(session, mw, target)
    from . import readonly_catalog
    before = _room_counts_from_rooms(readonly_catalog.get_rooms(_safe_job_dir(job), max_products=0), target)
    backup = _room_design_backup(job, target, "molding")
    _drain_prompts(session)
    btn = find_elements(session, window_hwnd=str(mw["hwnd"]), automation_id="AutoMold_Button", max_results=2)
    if not btn or not btn[0].get("enabled"):
        raise AppError("ui_unavailable", "Autobuild Molding button is not available")
    invoke(session, btn[0]["id"])
    dlg, _ = wait_for_window(session, lambda w: (w.get("title") or "") == "Automatic Molding", 15)
    if not dlg:
        raise AppError("molding_dialog_missing", "Automatic Molding dialog did not appear", {"windows": windows(session)})
    hwnd = str(dlg["hwnd"])
    used = {}
    for aid in sorted(set(_MOLDING_CHECKBOXES.values())):
        el = find_elements(session, window_hwnd=hwnd, automation_id=aid, max_results=2)
        if el:
            try:
                st = wreq(session, "get_state", timeout=10, node_id=el[0]["id"])
                used[aid] = _toggle_is_on(st) is True
            except Exception:
                used[aid] = False
    for aid, desired in selected.items():
        result = _set_checkbox(session, hwnd, aid, desired)
        if result is None:
            raise AppError("ui_unavailable", f"molding checkbox {aid} not found")
        used[aid] = desired
    if not any(used.values()):
        raise AppError("no_molding_types_selected", "at least one Automatic Molding option must be selected", {"selections": used})
    ok = find_elements(session, window_hwnd=hwnd, automation_id="OK_Button", max_results=2)
    if not ok:
        raise AppError("ui_unavailable", "Automatic Molding OK button not found")
    invoke(session, ok[0]["id"])
    deadline = time.time() + 20
    while time.time() < deadline and any((w.get("title") or "") == "Automatic Molding" for w in windows(session)):
        handle_auto_prompts(session); time.sleep(0.4)
    messages = _settle_design_operation(session, 2.0)
    if save:
        save_job(session, job)
        after = _room_counts_from_rooms(readonly_catalog.get_rooms(_safe_job_dir(job), max_products=0), target)
        return {"jobId": job, "room": target, "action": "autobuild_molding", "persisted": True,
                "selections": used, "countsBefore": before, "countsAfter": after,
                "changed": before != after, "backup": backup, "messages": messages}
    return {"jobId": job, "room": target, "action": "autobuild_molding", "persisted": False,
            "selections": used, "countsBefore": before, "backup": backup, "messages": messages}


def save_current_view(session: Session, name: str, room: str | None = None, save: bool = True) -> dict:
    """Save the current Room Viewer 3D view via Save Current View (Add a new saved view)."""
    if not isinstance(name, str) or not name.strip():
        raise AppError("invalid_argument", "view name cannot be empty")
    name = name.strip()
    if len(name) > 100 or any(ord(ch) < 32 for ch in name):
        raise AppError("invalid_argument", "view name must be <=100 chars without control characters")
    _require_main(session)
    job = sync_job(session)
    if not job:
        raise AppError("no_job_open", "open a job before saving a view")
    if room:
        select_room(session, room)
    data = room_viewer(session, tab="3d", close=False)
    room_name = data.get("room")
    if not room_name:
        raise AppError("room_select_unverified", "could not determine the current room for the saved view")
    jd = _safe_job_dir(job)
    from . import readonly_catalog
    existing = readonly_catalog.get_saved_views(jd, room=room_name).get("views", [])
    if any((v.get("name") or "").casefold() == name.casefold() for v in existing):
        # Close the viewer we just opened before failing.
        rv = next((w for w in windows(session) if (w.get("title") or "").startswith("Room Viewer")), None)
        if rv:
            try:
                wreq(session, "close_window", timeout=15, window_hwnd=str(rv["hwnd"]))
            except Exception:
                pass
        raise AppError("saved_view_exists", f"a saved view named {name!r} already exists for room {room_name!r}")
    backup = _room_design_backup(job, room_name, "saved-view")
    rv = next((w for w in windows(session) if (w.get("title") or "").startswith("Room Viewer")), None)
    if not rv:
        raise AppError("ui_unavailable", "Room Viewer window is not open")
    hwnd = str(rv["hwnd"])
    save_btn = None
    deadline = time.time() + 10
    while time.time() < deadline:
        save_btn = find_elements(session, window_hwnd=hwnd, automation_id="BtnViewSaveView", max_results=2)
        if save_btn and save_btn[0].get("enabled"):
            break
        time.sleep(0.3)
    if not save_btn or not save_btn[0].get("enabled"):
        raise AppError("ui_unavailable", "Save View button is not available in Room Viewer 3D View")
    invoke(session, save_btn[0]["id"])
    dlg, _ = wait_for_window(session, lambda w: (w.get("title") or "") == "Save Current View", 15)
    if not dlg:
        raise AppError("save_view_dialog_missing", "Save Current View dialog did not appear", {"windows": windows(session)})
    dhwnd = str(dlg["hwnd"])
    try:
        add_new = find_elements(session, window_hwnd=dhwnd, automation_id="AddNew_RadioButton", max_results=2)
        if add_new:
            try:
                select(session, add_new[0]["id"])
            except Exception:
                try:
                    invoke(session, add_new[0]["id"])
                except Exception:
                    pass
        edit = find_elements(session, window_hwnd=dhwnd, automation_id="NewName_TextBox", max_results=2)
        if not edit:
            raise AppError("ui_unavailable", "saved view name field was not found")
        wreq(session, "set_value", timeout=15, node_id=edit[0]["id"], value=name)
        ok = find_elements(session, window_hwnd=dhwnd, automation_id="OK_Button", max_results=2)
        if not ok:
            raise AppError("ui_unavailable", "Save Current View OK button not found")
        invoke(session, ok[0]["id"])
        messages = []
        deadline = time.time() + 15
        while time.time() < deadline:
            cur = windows(session)
            notice = next((w for w in cur if (w.get("title") or "") in ("Notice", "Warning")), None)
            if notice:
                msg = None
                try:
                    tree = get_tree(session, window_hwnd=str(notice["hwnd"]), max_depth=6, max_nodes=100).get("nodes", [])
                    e = next((n for n in tree if n.get("automation_id") in ("MessageTextBox", "Message_TextBox")), None)
                    if e:
                        msg = wreq(session, "get_state", timeout=10, node_id=e["id"]).get("value")
                except Exception:
                    pass
                _click_dialog_button(session, str(notice["hwnd"]), aids=("OK_Button",), names=("OK",))
                raise AppError("saved_view_rejected", msg or "Mozaik rejected the saved view name", {"messages": [msg] if msg else []})
            messages.extend(handle_auto_prompts(session))
            if not any((w.get("title") or "") == "Save Current View" for w in windows(session)):
                break
            time.sleep(0.35)
        if any((w.get("title") or "") == "Save Current View" for w in windows(session)):
            raise AppError("save_view_dialog_timeout", "Save Current View dialog did not close after OK")
    finally:
        try:
            wreq(session, "close_window", timeout=15, window_hwnd=hwnd); time.sleep(0.4)
        except Exception:
            pass
    persisted = None
    if save:
        save_job(session, job)
        views = readonly_catalog.get_saved_views(_safe_job_dir(job), room=room_name).get("views", [])
        persisted = any((v.get("name") or "") == name for v in views)
        if not persisted:
            raise AppError("saved_view_not_persisted", "saved view was not found in SavedViews.xml after save/relaunch",
                           {"name": name, "room": room_name, "backup": backup})
    return {"jobId": job, "room": room_name, "name": name, "created": True, "saved": bool(save),
            "persisted": persisted, "backup": backup, "messages": messages}


_ROOM_CLEAR_CHECKBOXES = {
    "walls": "ClrWalls_CheckBox",
    "cabinets": "ClrCabs_CheckBox",
    "appliances": "ClrAppls_CheckBox",
    "countertops": "ClrTops_CheckBox",
    "tops": "ClrTops_CheckBox",
    "moldings": "ClrMold_CheckBox",
    "toeskins": "ClrToeSkins_CheckBox",
    "toe_skins": "ClrToeSkins_CheckBox",
    "rulers": "ClrRuler_CheckBox",
    "annotations": "ClrAnnotation_CheckBox",
}


def clear_room(session: Session, room: str | None = None, clear: list[str] | None = None,
               save: bool = True) -> dict:
    """Clear selected Room contents via Room > Delete_Button > 'Room Clear' dialog, with backup."""
    if not isinstance(clear, list) or not clear:
        raise AppError("invalid_argument", "clear must be a non-empty array of content types")
    wanted: set[str] = set()
    for item in clear:
        key = str(item).strip().lower()
        if key == "all":
            wanted.update(_ROOM_CLEAR_CHECKBOXES.values())
            continue
        aid = _ROOM_CLEAR_CHECKBOXES.get(key)
        if not aid:
            raise AppError("invalid_argument", f"unknown clear option {item!r}",
                           {"supported": ["walls", "cabinets", "appliances", "countertops", "moldings", "toeskins", "rulers", "annotations", "all"]})
        wanted.add(aid)
    job, current = _current_room_and_job(session)
    target = room or current
    mw = _require_main(session)
    tabs = find_elements(session, window_hwnd=str(mw["hwnd"]), automation_id="Room_TabItem", max_results=6)
    if tabs:
        select(session, min(tabs, key=lambda n: n.get("depth", 999))["id"]); time.sleep(0.6)
    mw = _require_main(session)
    _room_combo_select(session, mw, target)
    from . import readonly_catalog
    before = _room_counts_from_rooms(readonly_catalog.get_rooms(_safe_job_dir(job), max_products=0), target)
    backup = _room_design_backup(job, target, "clear")
    _drain_prompts(session)
    delete_btn = find_elements(session, window_hwnd=str(mw["hwnd"]), automation_id="Delete_Button", max_results=3)
    if not delete_btn or not delete_btn[0].get("enabled"):
        raise AppError("ui_unavailable", "Room Delete/Clear button is not available")
    invoke(session, delete_btn[0]["id"])
    dlg, _ = wait_for_window(session, lambda w: (w.get("title") or "") == "Room Clear", 15)
    if not dlg:
        raise AppError("room_clear_dialog_missing", "Room Clear dialog did not appear", {"windows": windows(session)})
    hwnd = str(dlg["hwnd"])
    all_ids = sorted(set(_ROOM_CLEAR_CHECKBOXES.values()))
    try:
        for aid in all_ids:
            desired = aid in wanted
            result = _set_checkbox(session, hwnd, aid, desired)
            if result is None:
                raise AppError("ui_unavailable", f"Room Clear checkbox {aid} not found")
        if not any(aid in wanted for aid in all_ids):
            raise AppError("no_clear_options_selected", "at least one Room Clear option must be selected")
        ok = find_elements(session, window_hwnd=hwnd, automation_id="OK_Button", max_results=2)
        if not ok:
            raise AppError("ui_unavailable", "Room Clear OK button not found")
        invoke(session, ok[0]["id"])
    except Exception:
        cancel = find_elements(session, window_hwnd=hwnd, automation_id="Cancel_Button", max_results=2)
        if cancel:
            try:
                invoke(session, cancel[0]["id"])
            except Exception:
                pass
        raise
    deadline = time.time() + 20
    messages = []
    while time.time() < deadline:
        messages.extend(handle_auto_prompts(session))
        cur = windows(session)
        if not any((w.get("title") or "") == "Room Clear" for w in cur):
            remaining = other_windows(session)
            if remaining:
                # Room Clear has no modelled confirmation dialog (its own dialog is closed by
                # OK_Button above), so any Warning/Confirm here is unexpected: surface it
                # instead of answering Yes to an unknown prompt on a destructive operation.
                raise action_required(session, remaining[0])
            break
        time.sleep(0.4)
    if any((w.get("title") or "") == "Room Clear" for w in windows(session)):
        raise AppError("room_clear_dialog_stuck", "Room Clear dialog did not close after OK", {"windows": windows(session)})
    if save:
        save_job(session, job)
        after = _room_counts_from_rooms(readonly_catalog.get_rooms(_safe_job_dir(job), max_products=0), target)
        return {"jobId": job, "room": target, "cleared": sorted(x for x in clear),
                "persisted": True, "countsBefore": before, "countsAfter": after,
                "changed": before != after, "backup": backup, "messages": messages}
    return {"jobId": job, "room": target, "cleared": sorted(x for x in clear),
            "persisted": False, "countsBefore": before, "backup": backup, "messages": messages}


def create_room(session: Session, name: str, save: bool = True) -> dict:
    """Create a new room via Room_ComboBox '+ New Room' and the Enter Name dialog."""
    name = _validate_room_name(name)
    _require_main(session)
    job = sync_job(session)
    if not job:
        raise AppError("no_job_open", "open a job before creating a room")
    from . import readonly_catalog
    existing = readonly_catalog.get_rooms(_safe_job_dir(job), max_products=0).get("rooms", [])
    if any((r.get("name") or "").casefold() == name.casefold() for r in existing):
        raise AppError("room_exists", f"a room named {name!r} already exists")
    backup = _room_design_backup(job, name, "create")
    mw = _ensure_room_tab(session)
    combo = find_elements(session, window_hwnd=str(mw["hwnd"]), automation_id="Room_ComboBox", max_results=2)
    if not combo:
        raise AppError("ui_unavailable", "Room selector not found on the Room tab")
    wreq(session, "expand", timeout=15, node_id=combo[0]["id"])
    time.sleep(0.5)
    items = wreq(session, "find_descendants", timeout=15, parent_node_id=combo[0]["id"],
                 control_type="ListItem", max_results=200).get("elements", [])
    new_item = next((i for i in items if "new room" in (i.get("name") or "").lower()), None)
    if not new_item:
        try:
            wreq(session, "collapse", timeout=10, node_id=combo[0]["id"])
        except Exception:
            pass
        raise AppError("ui_unavailable", "New Room item not found in Room selector", {"available": [i.get("name") for i in items]})
    for method in ("select", "invoke"):
        try:
            wreq(session, method, timeout=15, node_id=new_item["id"])
        except Exception:
            pass
    time.sleep(0.4)
    try:
        wreq(session, "collapse", timeout=10, node_id=combo[0]["id"])
    except Exception:
        pass
    dlg, _ = wait_for_window(session, lambda w: (w.get("title") or "") == "Enter Name", 15)
    if not dlg:
        raise AppError("name_dialog_missing", "Enter Name dialog did not appear for the new room", {"windows": windows(session)})
    _fill_name_dialog(session, name)
    messages = []
    deadline = time.time() + 15
    while time.time() < deadline:
        cur = windows(session)
        notice = next((w for w in cur if (w.get("title") or "") in ("Notice", "Warning")), None)
        if notice:
            msg = None
            try:
                tree = get_tree(session, window_hwnd=str(notice["hwnd"]), max_depth=6, max_nodes=100).get("nodes", [])
                edit = next((n for n in tree if n.get("automation_id") in ("MessageTextBox", "Message_TextBox")), None)
                if edit:
                    msg = wreq(session, "get_state", timeout=10, node_id=edit["id"]).get("value")
            except Exception:
                pass
            _click_dialog_button(session, str(notice["hwnd"]), aids=("OK_Button",), names=("OK",))
            raise AppError("room_name_rejected", msg or "Mozaik rejected the room name", {"messages": [msg] if msg else []})
        messages.extend(handle_auto_prompts(session))
        if not any((w.get("title") or "") == "Enter Name" for w in windows(session)):
            break
        time.sleep(0.4)
    if any((w.get("title") or "") == "Enter Name" for w in windows(session)):
        raise AppError("room_create_dialog_timeout", "Enter Name dialog did not close for the new room")
    time.sleep(0.8)
    mw = _ensure_room_tab(session)
    # The new room may not become active automatically; select it in the selector and
    # verify the selector now contains the new name (an empty room may have no Room Viewer).
    _room_combo_select(session, mw, name)
    persisted = None
    if save:
        save_job(session, job)
        rooms_after = readonly_catalog.get_rooms(_safe_job_dir(job), max_products=0).get("rooms", [])
        persisted = any((r.get("name") or "").casefold() == name.casefold() for r in rooms_after)
        if not persisted:
            raise AppError("room_create_not_persisted", "new room was not found in Room*.des after save/relaunch",
                           {"name": name, "backup": backup})
    return {"jobId": job, "name": name, "created": True, "saved": bool(save), "persisted": persisted,
            "backup": backup, "messages": messages}


def rename_room(session: Session, new_name: str, room: str | None = None, save: bool = True) -> dict:
    new_name = _validate_room_name(new_name)
    _require_main(session)
    job = sync_job(session)
    if not job:
        raise AppError("no_job_open", "open a job before renaming a room")
    mw = _ensure_room_tab(session)
    if room:
        _room_combo_select(session, mw, room)
    old_name, title = _room_viewer_room_name(session, mw)
    if not old_name:
        raise AppError("room_select_unverified", "could not determine the active room from Room Viewer")
    if old_name == new_name:
        return {"jobId": job, "oldName": old_name, "newName": new_name, "renamed": False, "unchanged": True}
    jd = _safe_job_dir(job)
    from . import readonly_catalog
    try:
        rooms_now = readonly_catalog.get_rooms(jd, max_products=0).get("rooms", [])
    except Exception:
        rooms_now = []
    if any((r.get("name") or "").casefold() == new_name.casefold() and (r.get("name") or "") != old_name for r in rooms_now):
        raise AppError("room_exists", f"a room named {new_name!r} already exists")
    sources = sorted(jd.glob("Room*.des")) + [jd / "SavedViews.xml"]
    backup = BACKUPS.backup_paths("room", job, [p for p in sources if p.exists()], label=old_name)
    mw = _ensure_room_tab(session)
    edit_btn = find_elements(session, window_hwnd=str(mw["hwnd"]), automation_id="EditRoomName_Button", max_results=2)
    if not edit_btn or not edit_btn[0].get("enabled"):
        raise AppError("ui_unavailable", "Edit Room Name button is not available")
    _drain_prompts(session)
    invoke(session, edit_btn[0]["id"])
    dlg, _ = wait_for_window(session, lambda w: (w.get("title") or "") == "Enter Name", 20)
    if not dlg:
        raise AppError("name_dialog_missing", "Enter Name dialog did not appear for room rename", {"windows": windows(session)})
    _fill_name_dialog(session, new_name)
    deadline = time.time() + 15
    messages = []
    while time.time() < deadline:
        cur = windows(session)
        notice = next((w for w in cur if (w.get("title") or "") in ("Notice", "Warning")), None)
        if notice:
            tree = get_tree(session, window_hwnd=str(notice["hwnd"]), max_depth=6, max_nodes=100).get("nodes", [])
            edit = next((n for n in tree if n.get("automation_id") in ("MessageTextBox", "Message_TextBox")), None)
            msg = None
            if edit:
                try:
                    msg = wreq(session, "get_state", timeout=10, node_id=edit["id"]).get("value")
                except Exception:
                    pass
            _click_dialog_button(session, str(notice["hwnd"]), aids=("OK_Button",), names=("OK",))
            raise AppError("room_name_rejected", msg or "Mozaik rejected the room name", {"messages": [msg] if msg else []})
        if not any((w.get("title") or "") == "Enter Name" for w in cur):
            break
        messages.extend(handle_auto_prompts(session))
        time.sleep(0.4)
    if any((w.get("title") or "") == "Enter Name" for w in windows(session)):
        raise AppError("room_rename_dialog_timeout", "Enter Name dialog did not close after room rename")
    active, active_title = _room_viewer_room_name(session, _require_main(session))
    if active is None or active.casefold() != new_name.casefold():
        raise AppError("room_rename_failed", "Room Viewer did not show the new room name after rename",
                       {"expected": new_name, "active": active, "viewerTitle": active_title, "backup": backup})
    persisted = None
    if save:
        save_job(session, job)
        try:
            rooms_after = readonly_catalog.get_rooms(_safe_job_dir(job), max_products=0).get("rooms", [])
            names = [r.get("name") for r in rooms_after]
            persisted = new_name in names and old_name not in names
        except Exception:
            persisted = False
        if not persisted:
            raise AppError("room_rename_not_persisted", "room rename was not persisted after save/relaunch",
                           {"oldName": old_name, "newName": new_name, "backup": backup})
    return {"jobId": job, "oldName": old_name, "newName": new_name, "renamed": True, "saved": bool(save),
            "persisted": persisted, "backup": backup, "messages": messages}

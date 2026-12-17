"""MCP server implementation for Mozaik (stdio)."""

from __future__ import annotations

import asyncio
import atexit
import base64
import inspect
import json
import os
import sys
import time
import traceback
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Optional

from . import actions, paths, readonly_catalog
from .audit import AuditLogger
from .contracts import ActionRequiredError, AppError, ann, error, success, success_with_image
from .sessions import RpcError, SessionManager, Session
from .tasks import TaskManager

# ---------------------------------------------------------------------------
# Windows-safe stdio for the MCP SDK (binary newline handling)
# ---------------------------------------------------------------------------
if sys.platform == "win32":
    import msvcrt
    from io import TextIOWrapper

    msvcrt.setmode(sys.stdin.fileno(), os.O_BINARY)
    msvcrt.setmode(sys.stdout.fileno(), os.O_BINARY)

    import anyio
    import anyio.lowlevel
    import mcp.server.stdio as mcp_stdio
    import mcp.server.fastmcp.server as fastmcp_server
    import mcp.types as types
    from mcp.shared.message import SessionMessage

    @asynccontextmanager
    async def _patched_stdio_server(stdin=None, stdout=None):
        if not stdin:
            stdin = anyio.wrap_file(TextIOWrapper(sys.stdin.buffer, encoding="utf-8", newline="\n"))
        if not stdout:
            stdout = anyio.wrap_file(TextIOWrapper(sys.stdout.buffer, encoding="utf-8", newline="\n"))
        read_stream_writer, read_stream = anyio.create_memory_object_stream(0)
        write_stream, write_stream_reader = anyio.create_memory_object_stream(0)

        async def stdin_reader():
            try:
                async with read_stream_writer:
                    async for line in stdin:
                        try:
                            message = types.JSONRPCMessage.model_validate_json(line)
                        except Exception as exc:
                            await read_stream_writer.send(exc)
                            continue
                        await read_stream_writer.send(SessionMessage(message))
            except anyio.ClosedResourceError:
                await anyio.lowlevel.checkpoint()

        async def stdout_writer():
            try:
                async with write_stream_reader:
                    async for session_message in write_stream_reader:
                        text = session_message.message.model_dump_json(by_alias=True, exclude_none=True)
                        await stdout.write(text + "\n")
                        await stdout.flush()
            except anyio.ClosedResourceError:
                await anyio.lowlevel.checkpoint()

        async with anyio.create_task_group() as tg:
            tg.start_soon(stdin_reader)
            tg.start_soon(stdout_writer)
            yield read_stream, write_stream

    mcp_stdio.stdio_server = _patched_stdio_server
    fastmcp_server.stdio_server = _patched_stdio_server

from mcp.server.fastmcp import FastMCP  # noqa: E402

SESSIONS = SessionManager()
TASKS = TaskManager()
AUDIT = AuditLogger()
_DEBUG_LOG = paths.log_dir() / "server-errors.log"


def _log_internal(message: str) -> None:
    try:
        paths.log_dir().mkdir(parents=True, exist_ok=True)
        with open(_DEBUG_LOG, "a", encoding="utf-8") as f:
            f.write(message.rstrip() + "\n")
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Result wrapper
# ---------------------------------------------------------------------------

def _error_payload_from_exception(ex: Exception) -> tuple[str, str, dict]:
    if isinstance(ex, RpcError):
        return ex.code, ex.message, ex.details or {}
    if isinstance(ex, AppError):
        return ex.code, ex.message, ex.details or {}
    return "internal_error", f"{type(ex).__name__}: {ex}", {}


def _error_result(ex: Exception) -> Any:
    if isinstance(ex, ActionRequiredError):
        payload = {
            "error": {
                "code": "action_required",
                "message": ex.message,
                "details": {
                    "dialog": ex.dialog,
                    "controls": ex.controls,
                    "screenshotPath": ex.image_path,
                },
            },
            "actionRequired": True,
            "dialog": ex.dialog,
            "controls": ex.controls,
            "screenshotPath": ex.image_path,
        }
        content = [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, indent=2, default=str)}]
        from mcp.types import CallToolResult, ImageContent, TextContent

        blocks = [TextContent(type="text", text=json.dumps(payload, ensure_ascii=False, indent=2, default=str))]
        if ex.image_path and Path(ex.image_path).exists():
            try:
                raw = Path(ex.image_path).read_bytes()
                blocks.append(ImageContent(type="image", data=base64.b64encode(raw).decode("ascii"), mimeType="image/png"))
            except Exception:
                pass
        return CallToolResult(content=blocks, structuredContent=payload, isError=True)
    code, message, details = _error_payload_from_exception(ex)
    return error(code, message, details)


def _wrap(fn):
    sig = inspect.signature(fn)

    def wrapped(*args, **kwargs):
        started = time.time()
        argdict: dict[str, Any] = {}
        try:
            bound = sig.bind_partial(*args, **kwargs)
            argdict = dict(bound.arguments)
        except Exception:
            argdict = dict(kwargs)
        session_id = argdict.get("session_id")
        try:
            result = fn(*args, **kwargs)
            if isinstance(result, (dict, list, str, int, float, bool)) or result is None:
                if isinstance(result, dict):
                    result = success(result, extra_text=None)
                else:
                    result = success({"result": result})
            # CallToolResult objects (including image results) are passed through.
            outcome = "ok" if not getattr(result, "isError", False) else "error"
            err = None
            if outcome == "error":
                sc = getattr(result, "structuredContent", None) or {}
                err = sc.get("error")
            AUDIT.log(fn.__name__, session_id if isinstance(session_id, str) else None,
                      None, argdict, outcome, (time.time() - started) * 1000, err)
            return result
        except Exception as ex:
            code, message, details = _error_payload_from_exception(ex)
            _log_internal(f"[{fn.__name__}] {type(ex).__name__}: {ex}\n{traceback.format_exc()}")
            result = _error_result(ex)
            AUDIT.log(fn.__name__, session_id if isinstance(session_id, str) else None, None,
                      argdict, "error", (time.time() - started) * 1000,
                      {"code": code, "message": message})
            return result

    wrapped.__name__ = fn.__name__
    wrapped.__qualname__ = fn.__qualname__
    wrapped.__doc__ = fn.__doc__
    wrapped.__annotations__ = getattr(fn, "__annotations__", {})
    wrapped.__wrapped__ = fn
    return wrapped


@asynccontextmanager
async def _lifespan(_server):
    try:
        yield
    finally:
        await asyncio.to_thread(_shutdown_server)


def _shutdown_server() -> None:
    try:
        TASKS.drop_session(SESSIONS.current.id) if SESSIONS.current else None
    except Exception:
        pass
    try:
        SESSIONS.shutdown()
    except Exception as ex:
        _log_internal(f"[shutdown] {type(ex).__name__}: {ex}\n{traceback.format_exc()}")


atexit.register(_shutdown_server)

mcp = FastMCP(
    "mozaik",
    instructions=(
        "Mozaik 15.0.7.0 application control server. Use start_session to create an isolated "
        "hidden Mozaik instance (default offline), then semantic tools or ui_* escape tools. "
        "All writes go through the running application. Long operations return task_id."
    ),
    lifespan=_lifespan,
)


def _session(session_id: str) -> Session:
    return SESSIONS.require(session_id)


def _drop_task_session(session_id: str) -> None:
    TASKS.drop_session(session_id)


# ---------------------------------------------------------------------------
# Session and task tools
# ---------------------------------------------------------------------------

@mcp.tool(annotations=ann(destructive=False, idempotent=False), structured_output=False)
@_wrap
def start_session(mode: str = "hidden", online: bool = False, startup_timeout_sec: int = 180) -> dict:
    """Start an MCP-owned Mozaik instance.

    mode: 'hidden' (default, private desktop with no visible windows/focus changes) or
    'visible' (interactive desktop). online=True enables the real OIDC login path;
    the default offline mode works without an account. Returns a session_id used by
    all session-bound tools.
    """
    mode_l = (mode or "hidden").lower()
    if mode_l not in ("hidden", "visible"):
        raise AppError("invalid_mode", "mode must be 'hidden' or 'visible'")
    if not Path(str(paths.launcher_script())).is_file():
        raise AppError("package_missing", "Mozaik distribution launcher was not found", {"launcher": str(paths.launcher_script())})
    if not (paths.app_dir() / "Mozaik.exe").is_file():
        raise AppError("app_missing", "Mozaik.exe was not found in the configured App directory", {"appDir": str(paths.app_dir())})
    timeout = max(30, min(600, int(startup_timeout_sec)))
    session = SESSIONS.start(mode=mode_l, online=bool(online), startup_timeout=float(timeout))
    stable = actions.ensure_stable_startup(session)
    actions.dismiss_notices(session)
    actions.sync_job(session)
    info = actions.session_info(session, TASKS.list(session.id))
    info["started"] = True
    info["startupRecovery"] = stable
    return info


@mcp.tool(annotations=ann(idempotent=False), structured_output=False)
@_wrap
def attach_session() -> dict:
    """Attach to an already-running visible Mozaik instance on the interactive desktop. The MCP does not own or close it."""
    session = SESSIONS.start(mode="attach", attached=True, startup_timeout=5.0)
    actions.dismiss_notices(session)
    actions.sync_job(session)
    info = actions.session_info(session, TASKS.list(session.id))
    info["attached"] = True
    return info


@mcp.tool(annotations=ann(read_only=True, idempotent=True), structured_output=False)
@_wrap
def get_session(session_id: str) -> dict:
    """Return the current window, job, license metadata, mode and task state for a session."""
    session = _session(session_id)
    return actions.session_info(session, TASKS.list(session.id))


@mcp.tool(annotations=ann(destructive=False), structured_output=False)
@_wrap
def restart_session(session_id: str, online: Optional[bool] = None) -> dict:
    """Save and restart an MCP-owned app instance, optionally switching online mode, then reopen the current job."""
    session = _session(session_id)
    if session.attached:
        raise AppError("attached_session", "an attached Mozaik instance is owned by the user and cannot be restarted")
    previous_job = actions.sync_job(session)
    actions.restart_owned_app(session, online=online)
    if previous_job:
        actions._open_job_row(session, previous_job)
    actions.sync_job(session)
    info = actions.session_info(session, TASKS.list(session.id))
    info["restarted"] = True
    info["reopenedJob"] = actions.sync_job(session)
    return info


@mcp.tool(annotations=ann(destructive=True), structured_output=False)
@_wrap
def close_session(session_id: str) -> dict:
    """Save and close an MCP-owned session (restoring license/credential state), or detach an attached session."""
    session = SESSIONS.require(session_id)
    _drop_task_session(session_id)
    result = SESSIONS.close(session_id, wait_sec=30.0)
    return result


@mcp.tool(annotations=ann(read_only=True), structured_output=False)
@_wrap
def get_task(session_id: str, task_id: str) -> dict:
    """Get status, progress, result or error for a background task."""
    _session(session_id)
    return TASKS.get(session_id, task_id).to_public()


@mcp.tool(annotations=ann(read_only=True, idempotent=True), structured_output=False)
@_wrap
def wait_task(session_id: str, task_id: str, timeout_sec: int = 30) -> dict:
    """Wait up to timeout_sec (max 110) for a background task and return its current state."""
    _session(session_id)
    task = TASKS.wait(session_id, task_id, timeout_sec=float(timeout_sec))
    return task.to_public()


@mcp.tool(annotations=ann(destructive=True), structured_output=False)
@_wrap
def cancel_task(session_id: str, task_id: str) -> dict:
    """Request cancellation of a running background task."""
    _session(session_id)
    return TASKS.cancel(session_id, task_id).to_public()


@mcp.tool(annotations=ann(read_only=True), structured_output=False)
@_wrap
def get_screenshot(session_id: str, window_hwnd: Optional[str] = None, window_title: Optional[str] = None,
                   process_name: Optional[str] = None, max_width: int = 1600) -> Any:
    """Capture a Mozaik/Optimize window as PNG image content. Hidden-desktop windows may not be renderable."""
    session = _session(session_id)
    if not any((window_hwnd, window_title, process_name)):
        mw = actions.main_window(session)
        if not mw:
            raise AppError("no_app_window", "Mozaik main window is not open")
        window_hwnd = str(mw["hwnd"])
    shot = actions.screenshot(session, window_hwnd=window_hwnd, window_title=window_title,
                              process_name=process_name, max_width=max(200, min(3840, int(max_width))))
    if shot.get("blank") or not shot.get("imagePath"):
        raise AppError(
            "screenshot_unavailable",
            "window capture produced a blank image; the hidden desktop does not expose rendered WPF/D3D pixels",
            {"window": shot.get("window"), "captureMode": shot.get("captureMode"), "mode": session.mode},
        )
    return success_with_image(shot, shot["imagePath"])


# ---------------------------------------------------------------------------
# Job tools
# ---------------------------------------------------------------------------

@mcp.tool(annotations=ann(read_only=True, idempotent=True), structured_output=False)
@_wrap
def list_jobs(session_id: str, category: str = "all", query: Optional[str] = None) -> dict:
    """List jobs from the active app's Jobs directory with their JobDat category; filter by category (Active/Completed/Lost/Trash/all) and case-insensitive name query."""
    session = _session(session_id)
    return actions.list_jobs(session, category=category, query=query)


@mcp.tool(annotations=ann(read_only=True, idempotent=True), structured_output=False)
@_wrap
def get_job(session_id: str, job_id: Optional[str] = None) -> dict:
    """Read job metadata (JobDat fields), file inventory and Optimize run files. Defaults to the current job."""
    session = _session(session_id)
    return actions.get_job(session, job_id)


@mcp.tool(annotations=ann(destructive=False), structured_output=False)
@_wrap
def open_job(session_id: str, job_id: str) -> dict:
    """Open a job through the Home jobs grid. A modified current job is auto-saved before switching."""
    session = _session(session_id)
    return actions.open_job(session, job_id)


@mcp.tool(annotations=ann(destructive=False), structured_output=False)
@_wrap
def save_job(session_id: str, job_id: Optional[str] = None) -> dict:
    """Auto-save the current job. On hidden MCP-owned sessions this closes and relaunches the app via Save Changes? -> Yes."""
    session = _session(session_id)
    return actions.save_job(session, job_id)


@mcp.tool(annotations=ann(destructive=False), structured_output=False)
@_wrap
def close_job(session_id: str) -> dict:
    """Auto-save and close the current job, returning the owned app to its Home screen."""
    session = _session(session_id)
    return actions.close_job(session)


@mcp.tool(annotations=ann(destructive=True), structured_output=False)
@_wrap
def delete_job(session_id: str, job_id: str, permanent: bool = False) -> dict:
    """Back up a job, then move it to Trash via the app category UI; permanent=True also deletes from Trash and removes the folder."""
    session = _session(session_id)
    return actions.delete_job(session, job_id, permanent=permanent)


@mcp.tool(annotations=ann(destructive=False), structured_output=False)
@_wrap
def restore_job(session_id: str, job_id: str, category: str = "Active") -> dict:
    """Restore a job from Trash to Active (default), Completed, or Lost using Home > Move To Category."""
    session = _session(session_id)
    return actions.restore_job(session, job_id, category=category)


@mcp.tool(annotations=ann(destructive=True), structured_output=False)
@_wrap
def move_job_to_category(session_id: str, job_id: str, category: str) -> dict:
    """Move a job to Active/Completed/Lost/Trash via Home > Move To Category; backs up before moving to Trash."""
    session = _session(session_id)
    return actions.move_job_to_category(session, job_id, category)


# ---------------------------------------------------------------------------
# Cutlist / Pricing / Optimize
# ---------------------------------------------------------------------------

@mcp.tool(annotations=ann(destructive=True), structured_output=False)
@_wrap
def import_job(session_id: str, source_path: str, overwrite: bool = False) -> dict:
    """Import a job folder via Home > Import Job folder picker; source folder must contain JobDat.dat; overwrite backs up existing job first."""
    session = _session(session_id)
    return actions.import_job(session, source_path, overwrite=overwrite)


@mcp.tool(annotations=ann(destructive=False), structured_output=False)
@_wrap
def export_job(session_id: str, job_id: str, dest_dir: str, overwrite: bool = False) -> dict:
    """Export a Home job via Export Job folder picker into <dest_dir>\\<job_id>; overwrite backs up existing target first."""
    session = _session(session_id)
    return actions.export_job(session, job_id, dest_dir, overwrite=overwrite)


@mcp.tool(annotations=ann(destructive=False), structured_output=False)
@_wrap
def create_job(session_id: str, name: str) -> dict:
    """Create a new job via Home > New Job (Enter Name), then open it; closes the current job first (auto-save)."""
    session = _session(session_id)
    return actions.create_job(session, name)


@mcp.tool(annotations=ann(destructive=True), structured_output=False)
@_wrap
def copy_job(session_id: str, job_id: str, new_name: str) -> dict:
    """Copy an existing Home job to a new job name using the app's Copy action (closes current job first)."""
    session = _session(session_id)
    return actions.copy_job(session, job_id, new_name)


@mcp.tool(annotations=ann(destructive=True), structured_output=False)
@_wrap
def rename_job(session_id: str, job_id: str, new_name: str) -> dict:
    """Rename a Home job using the app's Rename action (closes current job first)."""
    session = _session(session_id)
    return actions.rename_job(session, job_id, new_name)


def _catalog_job_dir(session: Session, job_id: Optional[str]) -> tuple[str, Path]:
    name = job_id or actions.sync_job(session)
    if not name:
        raise AppError("no_job_open", "no job is open and no job_id was supplied")
    jd = actions._safe_job_dir(name)
    if not jd.exists():
        raise AppError("job_not_found", f"job directory not found: {name}")
    return name, jd


@mcp.tool(annotations=ann(read_only=True, idempotent=True), structured_output=False)
@_wrap
def get_rooms(session_id: str, job_id: Optional[str] = None, max_products: int = 200) -> dict:
    """Read Room*.des from a job (default current) and return rooms, walls, room parameters, products and counts."""
    session = _session(session_id)
    name, jd = _catalog_job_dir(session, job_id)
    result = readonly_catalog.get_rooms(jd, max_products=max(0, int(max_products)))
    return result


@mcp.tool(annotations=ann(read_only=True, idempotent=True), structured_output=False)
@_wrap
def get_saved_views(session_id: str, job_id: Optional[str] = None, room: Optional[str] = None) -> dict:
    """Read SavedViews.xml for a job, optional filter by room name or unique id."""
    session = _session(session_id)
    name, jd = _catalog_job_dir(session, job_id)
    return readonly_catalog.get_saved_views(jd, room=room)


@mcp.tool(annotations=ann(read_only=True, idempotent=True), structured_output=False)
@_wrap
def list_room_templates(session_id: str) -> dict:
    """List room parameter and room settings templates from the active app's Data directory."""
    _session(session_id)
    return readonly_catalog.list_room_templates(paths.app_dir())


@mcp.tool(annotations=ann(read_only=True, idempotent=True), structured_output=False)
@_wrap
def list_product_library(session_id: str, library: Optional[str] = None, query: Optional[str] = None,
                         max_nodes: int = 500) -> dict:
    """List Product Libraries/*/Library.ndx trees, optionally filtered by library name or node query."""
    _session(session_id)
    return readonly_catalog.list_product_library(paths.app_dir(), library=library, query=query,
                                                 max_nodes=max(1, int(max_nodes)))


@mcp.tool(annotations=ann(read_only=True, idempotent=True), structured_output=False)
@_wrap
def list_libraries(session_id: str, kind: Optional[str] = None, query: Optional[str] = None,
                   limit: int = 100, offset: int = 0) -> dict:
    """List supported app library records (materials, material_templates, texture_groups, door_profiles, drawers, parts, notes, products, inserts)."""
    _session(session_id)
    return readonly_catalog.list_libraries(paths.app_dir(), kind=kind, query=query,
                                           limit=max(1, min(1000, int(limit))), offset=max(0, int(offset)))


@mcp.tool(annotations=ann(read_only=True, idempotent=True), structured_output=False)
@_wrap
def get_library_item(session_id: str, kind: str, name_or_id: str) -> dict:
    """Fetch one library record by name, id, or qualified product id; returns not_found/ambiguous errors."""
    _session(session_id)
    return readonly_catalog.get_library_item(paths.app_dir(), kind=kind, name_or_id=name_or_id)


@mcp.tool(annotations=ann(read_only=True, idempotent=True), structured_output=False)
@_wrap
def get_exports(session_id: str, job_id: Optional[str] = None) -> dict:
    """Read-only inventory of job exports, report/label templates, and Paperless output/configured directory."""
    session = _session(session_id)
    name, jd = _catalog_job_dir(session, job_id)
    return readonly_catalog.get_exports(jd, paths.app_dir())


@mcp.tool(annotations=ann(destructive=False), structured_output=False)
@_wrap
def select_room(session_id: str, room: str) -> dict:
    """Select an existing room on the Room tab and verify it through the Room Viewer title."""
    session = _session(session_id)
    return actions.select_room(session, room)


@mcp.tool(annotations=ann(destructive=True), structured_output=False)
@_wrap
def save_current_view(session_id: str, name: str, room: Optional[str] = None, save: bool = True) -> dict:
    """Save the current Room Viewer 3D view via Save Current View, backing up Room files and optionally save/verify SavedViews.xml."""
    session = _session(session_id)
    return actions.save_current_view(session, name, room=room, save=save)


@mcp.tool(annotations=ann(destructive=True), structured_output=False)
@_wrap
def clear_room(session_id: str, room: Optional[str] = None, clear: Optional[list[str]] = None,
               save: bool = True) -> dict:
    """Clear selected Room content types via the Room Clear dialog, with Room-file backup and optional save/verify counts."""
    session = _session(session_id)
    return actions.clear_room(session, room=room, clear=clear, save=save)


@mcp.tool(annotations=ann(destructive=True), structured_output=False)
@_wrap
def create_room(session_id: str, name: str, save: bool = True) -> dict:
    """Create a room via Room selector '+ New Room' + Enter Name, with Room-file backup and optional save/verify."""
    session = _session(session_id)
    return actions.create_room(session, name, save=save)


@mcp.tool(annotations=ann(destructive=False), structured_output=False)
@_wrap
def room_viewer(session_id: str, tab: str = "render", view: Optional[str] = None,
                room: Optional[str] = None, close: bool = True) -> dict:
    """Open Room Viewer, select 3d/render/gallery tab and optional saved view, return controls, then optionally close it."""
    session = _session(session_id)
    return actions.room_viewer(session, tab=tab, view=view, room=room, close=close)


@mcp.tool(annotations=ann(destructive=False), structured_output=False)
@_wrap
def product_viewer(session_id: str, product: Optional[str] = None, tab: str = "3d", close: bool = True) -> dict:
    """Open Order > Products row in Product Viewer, switch to a view tab, return controls, optionally close it."""
    session = _session(session_id)
    return actions.product_viewer(session, product=product, tab=tab, close=close)


@mcp.tool(annotations=ann(destructive=True), structured_output=False)
@_wrap
def update_room_settings(session_id: str, settings: dict[str, Any], room: Optional[str] = None,
                         save: bool = True) -> dict:
    """Update Room Heights values (wallHeight/soffitHeight/baseCabinetHeight/wallCabinetHeight/fridgeCabinetHeight/rangeHoodHeight/vanityCabinetHeight/wallThickness), with backup and save/verify."""
    session = _session(session_id)
    return actions.update_room_settings(session, settings, room=room, save=save)


@mcp.tool(annotations=ann(read_only=True, idempotent=True), structured_output=False)
@_wrap
def get_order(session_id: str) -> dict:
    """Read the Order > Products grid (Quan/Name/Width/Height/Depth/Description/Fin/ID) without editing it."""
    session = _session(session_id)
    return actions.get_order(session)


@mcp.tool(annotations=ann(read_only=True, idempotent=True), structured_output=False)
@_wrap
def get_room_tab_state(session_id: str) -> dict:
    """Read the visible Room tab state: current room, Heights field values and Save/ThreeD enabled flags."""
    session = _session(session_id)
    return actions.get_room_tab_state(session)


@mcp.tool(annotations=ann(destructive=True), structured_output=False)
@_wrap
def autobuild_tops(session_id: str, room: Optional[str] = None, save: bool = True) -> dict:
    """Invoke Tops > Autobuild Tops for a room, backing up Room files and optionally save/verify counts."""
    session = _session(session_id)
    return actions.autobuild_tops(session, room=room, save=save)


@mcp.tool(annotations=ann(destructive=True), structured_output=False)
@_wrap
def autobuild_molding(session_id: str, room: Optional[str] = None,
                      selections: Optional[dict[str, bool]] = None, save: bool = True) -> dict:
    """Invoke Molding > Autobuild Molding with Automatic Molding checkbox selections, backing up Room files and optionally save/verify counts."""
    session = _session(session_id)
    return actions.autobuild_molding(session, room=room, selections=selections, save=save)


@mcp.tool(annotations=ann(destructive=True), structured_output=False)
@_wrap
def rename_room(session_id: str, new_name: str, room: Optional[str] = None, save: bool = True) -> dict:
    """Rename the active (or specified) room via Edit Room Name, with backup; save defaults to close/save/relaunch verification."""
    session = _session(session_id)
    return actions.rename_room(session, new_name, room=room, save=save)


@mcp.tool(annotations=ann(read_only=True, idempotent=True), structured_output=False)
@_wrap
def get_job_manager_settings(session_id: str) -> dict:
    """Read Home > Settings (Job Manager Settings) column visibility (Customer/JobAbbr/.../Category)."""
    session = _session(session_id)
    return actions.get_job_manager_settings(session)


@mcp.tool(annotations=ann(destructive=True), structured_output=False)
@_wrap
def update_settings(session_id: str, columns: dict[str, bool]) -> dict:
    """Update Job Manager Settings column visibility via Home > Settings; backs up Settings and verifies by reopening the dialog."""
    session = _session(session_id)
    return actions.update_settings(session, columns=columns)


@mcp.tool(annotations=ann(read_only=True, idempotent=True), structured_output=False)
@_wrap
def get_account_status(session_id: str) -> dict:
    """Read local account/license status without network login or exposing raw tokens."""
    session = _session(session_id)
    return actions.get_account_status(session)


@mcp.tool(annotations=ann(read_only=True, idempotent=True), structured_output=False)
@_wrap
def get_update_status(session_id: str) -> dict:
    """Report local app version and update-check state without contacting update servers."""
    session = _session(session_id)
    return actions.get_update_status(session)


@mcp.tool(annotations=ann(read_only=True, idempotent=True), structured_output=False)
@_wrap
def get_settings(session_id: str) -> dict:
    """Read app-level settings XML files under App\\Settings plus selected current-job settings (read-only)."""
    session = _session(session_id)
    return actions.get_settings(session)


@mcp.tool(annotations=ann(read_only=True, idempotent=True), structured_output=False)
@_wrap
def get_cutlist(session_id: str, max_rows: int = 500) -> dict:
    """Read the current job's Cutlist tab grid as headers, raw cells and structured row fields."""
    session = _session(session_id)
    return actions.get_cutlist(session, max_rows=max(1, min(2000, int(max_rows))))


@mcp.tool(annotations=ann(read_only=True, idempotent=True), structured_output=False)
@_wrap
def get_pricing(session_id: str) -> dict:
    """Read Pricing.dat for the current job and return run summaries plus rows from the latest pricing run."""
    session = _session(session_id)
    return actions.get_pricing(session)


@mcp.tool(annotations=ann(destructive=False), structured_output=False)
@_wrap
def run_pricing(session_id: str, run_name: Optional[str] = None, template: Optional[str] = None,
                room: Optional[str] = None, max_wait_sec: int = 180) -> dict:
    """Create a pricing run via Pricing > Create Pricing Run (New Pricing Template Run), optionally naming/template/room; backs up Pricing.dat and waits for update."""
    session = _session(session_id)
    return actions.run_pricing(session, run_name=run_name, template=template, room=room,
                               max_wait_sec=int(max_wait_sec))


@mcp.tool(annotations=ann(destructive=False), structured_output=False)
@_wrap
def open_library_editor(session_id: str, kind: str, close: bool = True) -> dict:
    """Visible session only: Libraries > <item>; returns a redacted control snapshot, optionally closing the dialog; hidden returns requires_visible_session."""
    session = _session(session_id)
    return actions.open_library_editor(session, kind, close=close)


@mcp.tool(annotations=ann(destructive=False), structured_output=False)
@_wrap
def account_session(session_id: str, action: str = "login") -> dict:
    """Visible session only: Help > Login/Logout to Cyncly Account; OIDC/browser flow is external; hidden returns requires_visible_session."""
    session = _session(session_id)
    return actions.account_session(session, action=action)


@mcp.tool(annotations=ann(destructive=False), structured_output=False)
@_wrap
def check_for_updates(session_id: str) -> dict:
    """Visible+online session only: Home Updates > Check for Updates; hidden returns requires_visible_session and offline returns requires_online_session."""
    session = _session(session_id)
    return actions.check_for_updates(session)


@mcp.tool(annotations=ann(destructive=False), structured_output=False)
@_wrap
def install_update(session_id: str) -> dict:
    """Always external_boundary: update installation requires the elevated external updater and interactive desktop."""
    session = _session(session_id)
    return actions.install_update(session)


@mcp.tool(annotations=ann(destructive=False), structured_output=False)
@_wrap
def export_cutlist(session_id: str, format: str = "csv", dest_dir: str = "") -> dict:
    """Visible session only: File > Export > Export Cutlist (Cutlist Export dialog); hidden sessions return requires_visible_session."""
    session = _session(session_id)
    return actions.export_cutlist(session, format=format, dest_dir=dest_dir)


@mcp.tool(annotations=ann(destructive=False), structured_output=False)
@_wrap
def paperless_configure(session_id: str, dest_dir: str) -> dict:
    """Visible session only: configure Paperless Export App Data destination via Device Configuration; hidden returns requires_visible_session."""
    session = _session(session_id)
    return actions.paperless_configure(session, dest_dir)


@mcp.tool(annotations=ann(destructive=False), structured_output=False)
@_wrap
def paperless_export(session_id: str, dest_dir: Optional[str] = None, run_name: Optional[str] = None,
                     timeout: float = 120.0) -> dict:
    """Visible session only: Export App Data > ExportAll with Use Current Display Settings, collecting .mzkasy/.mzkcut; hidden returns requires_visible_session."""
    session = _session(session_id)
    return actions.paperless_export(session, dest_dir=dest_dir, run_name=run_name, timeout=float(timeout))


@mcp.tool(annotations=ann(destructive=False), structured_output=False)
@_wrap
def export_dxf_sheets(session_id: str, timeout: float = 120.0) -> dict:
    """Visible session only: File > Export > Export DXFs; hidden returns requires_visible_session."""
    session = _session(session_id)
    return actions.export_dxf_sheets(session, timeout=float(timeout))


@mcp.tool(annotations=ann(destructive=False), structured_output=False)
@_wrap
def manage_licenses(session_id: str) -> dict:
    """Visible session only: Help > Manage Licenses (redacted controls); hidden returns requires_visible_session."""
    session = _session(session_id)
    return actions.manage_licenses(session)


@mcp.tool(annotations=ann(destructive=True, idempotent=True), structured_output=False)
@_wrap
def set_units(session_id: str, units: str, display: Optional[str] = None,
              rounding: Optional[str] = None) -> dict:
    """Visible session only: Tools > Units... select unit/display/rounding radios and accept OK; hidden returns requires_visible_session."""
    session = _session(session_id)
    return actions.set_units(session, units=units, display=display, rounding=rounding)


@mcp.tool(annotations=ann(destructive=True, idempotent=True), structured_output=False)
@_wrap
def admin_center(session_id: str, enable_admin_controls: Optional[bool] = None) -> dict:
    """Visible session only: Tools > Admin Center... read or toggle 'Enable User Admin Controls' and close the window; hidden returns requires_visible_session."""
    session = _session(session_id)
    return actions.admin_center(session, enable_admin_controls=enable_admin_controls)


@mcp.tool(annotations=ann(destructive=False), structured_output=False)
@_wrap
def export_html_report(session_id: str, tab: str = "cutlist", timeout: float = 30.0) -> dict:
    """Visible session only: File > Export > Export to HTML report into the job Reports folder; hidden returns requires_visible_session."""
    session = _session(session_id)
    return actions.export_html_report(session, tab=tab, timeout=float(timeout))


@mcp.tool(annotations=ann(destructive=False), structured_output=False)
@_wrap
def export_pricing_csv(session_id: str, dest_path: str, run_name: Optional[str] = None,
                       overwrite: bool = False) -> dict:
    """Export a pricing run to CSV via Pricing > Export and the Save File dialog; overwrite backs up the existing file."""
    session = _session(session_id)
    return actions.export_pricing_csv(session, dest_path, run_name=run_name, overwrite=overwrite)


@mcp.tool(annotations=ann(destructive=False), structured_output=False)
@_wrap
def optimize_start(session_id: str, max_wait_sec: int = 240) -> dict:
    """Start the Cutlist -> Optimize flow as a background task. Poll get_task/wait_task for patterns and run title."""
    session = _session(session_id)
    job = actions.sync_job(session)
    if not job:
        raise AppError("no_job_open", "open a job before starting Optimize")
    task = TASKS.start(session_id, "optimize", f"Optimize job {job}", actions.optimize_task, session,
                       max_wait=float(max(30, min(900, int(max_wait_sec)))))
    return {"taskId": task.id, "status": task.status, "jobId": job}


@mcp.tool(annotations=ann(read_only=True, idempotent=True), structured_output=False)
@_wrap
def optimize_list_runs(session_id: str, job_id: Optional[str] = None) -> dict:
    """List Job/*.opt run files and optional OptimizeRuns.xml entries for a job (defaults to the current job)."""
    session = _session(session_id)
    return actions.optimize_list_runs(session, job_id)


@mcp.tool(annotations=ann(read_only=True, idempotent=True), structured_output=False)
@_wrap
def optimize_get_run(session_id: str, run_id: str, job_id: Optional[str] = None) -> dict:
    """Find one Optimize run by run id, number, or 'Run #N'."""
    session = _session(session_id)
    return actions.optimize_get_run(session, run_id, job_id)


@mcp.tool(annotations=ann(destructive=False), structured_output=False)
@_wrap
def gcode_start(session_id: str, material: Optional[str] = None, create_labels: bool = False,
                flipped_sheets: bool = False, individual_flipped: bool = False,
                max_wait_sec: int = 180) -> dict:
    """Generate GCode from the currently open Optimize run as a background task.

    material optionally selects a material in the Optimize window. The boolean options set the
    GCode Options checkboxes (Create CNC Labels, flipped/sheet/individual programs). The result lists
    new files under the job folder. If the selected machine post is missing, the task fails with
    code 'post_file_missing'.
    """
    session = _session(session_id)
    if not actions.sync_job(session):
        raise AppError("no_job_open", "open a job and run Optimize before generating GCode")
    task = TASKS.start(session_id, "gcode", "Generate GCode", actions.gcode_task, session,
                       material=material, create_labels=bool(create_labels),
                       flipped_sheets=bool(flipped_sheets), individual_flipped=bool(individual_flipped),
                       max_wait=float(max(30, min(900, int(max_wait_sec)))))
    return {"taskId": task.id, "status": task.status, "jobId": actions.sync_job(session)}


@mcp.tool(annotations=ann(read_only=True, idempotent=True), structured_output=False)
@_wrap
def cnc_list_posts(session_id: str) -> dict:
    """List CNC post-processors (.pop) and matching AutoLabel (.AL) files in the active app."""
    session = _session(session_id)
    return actions.cnc_list_posts(session)


@mcp.tool(annotations=ann(open_world=True), structured_output=False)
@_wrap
def cnc_request_post(session_id: str) -> dict:
    """Open the app's Request CNC Post Processor page via Tools menu (requires a visible session)."""
    session = _session(session_id)
    return actions.cnc_request_post(session)


@mcp.tool(annotations=ann(destructive=False), structured_output=False)
@_wrap
def render_start(session_id: str, view: Optional[str] = None, backend: str = "ai",
                 wait_sec: float = 60.0) -> dict:
    """Start an AI/cloud render for a saved view in an online session and wait for a RenderHistory batch; offline sessions return requires_online_session."""
    session = _session(session_id)
    return actions.render_start(session, view=view, backend=backend, wait_sec=float(wait_sec))


@mcp.tool(annotations=ann(destructive=False), structured_output=False)
@_wrap
def render_options(session_id: str) -> dict:
    """Open Room Viewer's Render panel and return render button/toggle/quota controls, then close Room Viewer."""
    session = _session(session_id)
    return actions.render_options(session)


@mcp.tool(annotations=ann(read_only=True, idempotent=True), structured_output=False)
@_wrap
def render_history(session_id: str, job_id: Optional[str] = None) -> dict:
    """Read RenderHistory.xml for a job (defaults to current) and resolve image file paths."""
    session = _session(session_id)
    return actions.render_history(session, job_id)


# ---------------------------------------------------------------------------
# ui_* escape tools
# ---------------------------------------------------------------------------

_UI_SELECTORS = "Optional selectors: window_hwnd, window_title, process_name, control_type, name, automation_id, index."


@mcp.tool(annotations=ann(read_only=True, idempotent=True), structured_output=False)
@_wrap
def ui_windows(session_id: str) -> dict:
    """List visible Mozaik/Optimize top-level windows on this session's desktop."""
    _session(session_id)
    wins = actions.windows(_session(session_id))
    return {"windows": wins, "count": len(wins)}


@mcp.tool(annotations=ann(read_only=True, idempotent=True), structured_output=False)
@_wrap
def ui_tree(session_id: str, window_hwnd: Optional[str] = None, window_title: Optional[str] = None,
            process_name: Optional[str] = None, max_depth: int = 12, max_nodes: int = 800,
            include_rect: bool = False) -> dict:
    """Return the UIA control tree for a selected window. Node ids are valid only within this worker/session."""
    session = _session(session_id)
    return actions.get_tree(session, window_hwnd=window_hwnd, window_title=window_title,
                            process_name=process_name, max_depth=max_depth, max_nodes=max_nodes,
                            include_rect=include_rect)


@mcp.tool(annotations=ann(read_only=True, idempotent=True), structured_output=False)
@_wrap
def ui_find(session_id: str, control_type: Optional[str] = None, name: Optional[str] = None,
            automation_id: Optional[str] = None, name_contains: Optional[str] = None,
            automation_id_contains: Optional[str] = None, window_hwnd: Optional[str] = None,
            window_title: Optional[str] = None, process_name: Optional[str] = None,
            max_results: int = 100, from_descendants: bool = False, parent_node_id: Optional[str] = None,
            include_rect: bool = False) -> dict:
    """Find UIA elements by control properties. from_descendants=True uses UIA FindAll for hidden WPF templates."""
    session = _session(session_id)
    if from_descendants:
        res = actions.ui_result(
            session, "find_descendants", timeout=60,
            window_hwnd=window_hwnd, window_title=window_title, process_name=process_name,
            parent_node_id=parent_node_id, control_type=control_type, name=name,
            automation_id=automation_id, name_contains=name_contains,
            automation_id_contains=automation_id_contains, max_results=max_results,
            include_rect=include_rect,
        )
        return res
    res = actions.ui_result(
        session, "find_elements", timeout=60,
        window_hwnd=window_hwnd, window_title=window_title, process_name=process_name,
        control_type=control_type, name=name, automation_id=automation_id,
        name_contains=name_contains, automation_id_contains=automation_id_contains,
        max_results=max_results, include_rect=include_rect,
    )
    return res


@mcp.tool(annotations=ann(destructive=True), structured_output=False)
@_wrap
def ui_action(session_id: str, action: str, node_id: Optional[str] = None, window_hwnd: Optional[str] = None,
              window_title: Optional[str] = None, process_name: Optional[str] = None,
              control_type: Optional[str] = None, name: Optional[str] = None,
              automation_id: Optional[str] = None, index: int = 0, value: Optional[str] = None) -> dict:
    """Invoke a UIA pattern on an element: invoke, toggle, select, expand, collapse, focus, legacy_default, set_value."""
    session = _session(session_id)
    a = (action or "").strip().lower()
    params = dict(node_id=node_id, window_hwnd=window_hwnd, window_title=window_title,
                  process_name=process_name, control_type=control_type, name=name,
                  automation_id=automation_id, index=index)
    if a == "invoke":
        return actions.ui_result(session, "invoke", timeout=30, **params)
    if a == "toggle":
        return actions.ui_result(session, "toggle", timeout=30, **params)
    if a == "select":
        return actions.ui_result(session, "select", timeout=30, **params)
    if a == "expand":
        return actions.ui_result(session, "expand", timeout=30, **params)
    if a == "collapse":
        return actions.ui_result(session, "collapse", timeout=30, **params)
    if a == "focus":
        return actions.ui_result(session, "focus", timeout=30, **params)
    if a == "legacy_default":
        return actions.ui_result(session, "legacy_default", timeout=30, **params)
    if a == "set_value":
        if value is None:
            raise AppError("invalid_argument", "value is required for set_value")
        return actions.ui_result(session, "set_value", timeout=30, value=str(value), **params)
    raise AppError("invalid_action", f"unsupported ui_action: {action}")


@mcp.tool(annotations=ann(read_only=True, idempotent=True), structured_output=False)
@_wrap
def ui_state(session_id: str, node_id: Optional[str] = None, window_hwnd: Optional[str] = None,
             window_title: Optional[str] = None, process_name: Optional[str] = None,
             control_type: Optional[str] = None, name: Optional[str] = None,
             automation_id: Optional[str] = None, index: int = 0, mode: str = "state") -> dict:
    """Read UIA state (value/toggle/selection/expand) or LegacyIAccessible properties for an element."""
    session = _session(session_id)
    params = dict(node_id=node_id, window_hwnd=window_hwnd, window_title=window_title,
                  process_name=process_name, control_type=control_type, name=name,
                  automation_id=automation_id, index=index)
    if (mode or "state").lower() == "legacy":
        return actions.ui_result(session, "legacy_info", timeout=30, **params)
    return actions.ui_result(session, "get_state", timeout=30, **params)


@mcp.tool(annotations=ann(destructive=False), structured_output=False)
@_wrap
def ui_menu(session_id: str, path: list[str], window_hwnd: Optional[str] = None,
            window_title: Optional[str] = None, process_name: Optional[str] = None) -> dict:
    """Invoke a menu path using Expand/Invoke patterns. Native menus generally require a visible session."""
    session = _session(session_id)
    return actions.menu_command(session, path, window_hwnd=window_hwnd,
                                window_title=window_title, process_name=process_name)


@mcp.tool(annotations=ann(read_only=True, idempotent=True), structured_output=False)
@_wrap
def ui_wait(session_id: str, present: bool = True, timeout_ms: int = 10000, node_id: Optional[str] = None,
            window_hwnd: Optional[str] = None, window_title: Optional[str] = None,
            process_name: Optional[str] = None, control_type: Optional[str] = None,
            name: Optional[str] = None, automation_id: Optional[str] = None, index: int = 0) -> dict:
    """Wait for an element to appear or disappear via UIA."""
    session = _session(session_id)
    return actions.ui_result(session, "wait_for", timeout=max(5.0, timeout_ms / 1000.0 + 5), present=present,
                             timeout_ms=max(0, min(120000, int(timeout_ms))), node_id=node_id,
                             window_hwnd=window_hwnd, window_title=window_title, process_name=process_name,
                             control_type=control_type, name=name, automation_id=automation_id, index=index)


@mcp.tool(annotations=ann(destructive=False), structured_output=False)
@_wrap
def ui_input(session_id: str, action: str, node_id: Optional[str] = None, window_hwnd: Optional[str] = None,
             window_title: Optional[str] = None, process_name: Optional[str] = None,
             control_type: Optional[str] = None, name: Optional[str] = None,
             automation_id: Optional[str] = None, index: int = 0, x: Optional[int] = None,
             y: Optional[int] = None, to_x: Optional[int] = None, to_y: Optional[int] = None,
             text: Optional[str] = None, key: Optional[str] = None, modifiers: Optional[list[str]] = None,
             button: str = "left", count: int = 1, delta: int = 0, duration_ms: int = 250) -> dict:
    """Send target-window-scoped input messages (click/double_click/right_click/hover/drag/scroll/type/key). No SendInput."""
    session = _session(session_id)
    return actions.ui_result(
        session, "input", timeout=60, action=action, node_id=node_id, window_hwnd=window_hwnd,
        window_title=window_title, process_name=process_name, control_type=control_type, name=name,
        automation_id=automation_id, index=index, x=x, y=y, to_x=to_x, to_y=to_y, text=text,
        key=key, modifiers=modifiers, button=button, count=count, delta=delta, duration_ms=duration_ms,
    )


@mcp.tool(annotations=ann(destructive=True), structured_output=False)
@_wrap
def ui_window(session_id: str, action: str, window_hwnd: Optional[str] = None,
              window_title: Optional[str] = None, process_name: Optional[str] = None) -> dict:
    """Control a top-level window: close, minimize, maximize, restore, normal."""
    session = _session(session_id)
    a = (action or "").strip().lower()
    if a == "close":
        return actions.ui_result(session, "close_window", timeout=30, window_hwnd=window_hwnd,
                                 window_title=window_title, process_name=process_name)
    state_map = {"minimize": "minimized", "minimized": "minimized", "maximize": "maximized",
                 "maximized": "maximized", "restore": "normal", "normal": "normal"}
    if a not in state_map:
        raise AppError("invalid_action", f"unsupported ui_window action: {action}")
    return actions.ui_result(session, "window_state", timeout=30, state=state_map[a], window_hwnd=window_hwnd,
                             window_title=window_title, process_name=process_name)


@mcp.tool(annotations=ann(read_only=True), structured_output=False)
@_wrap
def ui_screenshot(session_id: str, window_hwnd: Optional[str] = None, window_title: Optional[str] = None,
                  process_name: Optional[str] = None, max_width: int = 1600) -> Any:
    """Capture a window as MCP image content (same implementation as get_screenshot)."""
    return get_screenshot.__wrapped__(session_id, window_hwnd, window_title, process_name, max_width)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main() -> None:
    mcp.run(transport="stdio")

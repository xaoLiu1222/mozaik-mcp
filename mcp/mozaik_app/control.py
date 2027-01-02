"""Mouse-free control layer for Mozaik / Optimize using Windows UI Automation patterns.

Only UI Automation control patterns are used for mutations (Invoke, Toggle,
SelectionItem, ExpandCollapse, Value, Window.Close). No cursor movement,
global keyboard injection, foreground activation, or click_input is used.
"""

from __future__ import annotations

import ctypes
import json
import sys
import threading
import time
from collections import deque
from ctypes import wintypes

import comtypes
from pywinauto import Application

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
EnumWindowsProc = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)

user32.IsWindowVisible.argtypes = [wintypes.HWND]
user32.IsWindowVisible.restype = wintypes.BOOL
user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
user32.GetWindowTextLengthW.restype = ctypes.c_int
user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
user32.GetWindowTextW.restype = ctypes.c_int
user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
user32.GetClassNameW.restype = ctypes.c_int
user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
user32.GetWindowThreadProcessId.restype = wintypes.DWORD

kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
kernel32.OpenProcess.restype = wintypes.HANDLE
kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
kernel32.CloseHandle.restype = wintypes.BOOL
kernel32.QueryFullProcessImageNameW.argtypes = [
    wintypes.HANDLE,
    wintypes.DWORD,
    wintypes.LPWSTR,
    ctypes.POINTER(wintypes.DWORD),
]
kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL

TARGET_PROCESSES = {"mozaik.exe", "optimize.exe"}
NOISE_CLASSES = {
    "tooltips_class32",
    "sysshadow",
    "ime",
    "msctfime ui",
    "ciceroUIWndFrame".lower(),
    "mediaContextNotificationWindow".lower(),
    "systemresourcenotifywindow",
}


class ControlError(RuntimeError):
    pass


def _process_name(pid: int) -> str:
    h = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not h:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(1024)
        size = wintypes.DWORD(len(buf))
        if kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
            import os

            return os.path.basename(buf.value)
        return ""
    finally:
        kernel32.CloseHandle(h)


def _window_title(hwnd: int) -> str:
    n = user32.GetWindowTextLengthW(hwnd)
    buf = ctypes.create_unicode_buffer(n + 2)
    user32.GetWindowTextW(hwnd, buf, n + 1)
    return buf.value


def _window_class(hwnd: int) -> str:
    buf = ctypes.create_unicode_buffer(256)
    user32.GetClassNameW(hwnd, buf, 256)
    return buf.value


def visible_windows() -> list[dict]:
    out: list[dict] = []

    def cb(hwnd, _lparam):
        if not user32.IsWindowVisible(hwnd):
            return True
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        pname = _process_name(pid.value)
        if pname.lower() not in TARGET_PROCESSES:
            return True
        cls = _window_class(hwnd)
        if cls.lower() in NOISE_CLASSES:
            return True
        out.append(
            {
                "hwnd": int(hwnd),
                "hwnd_hex": f"0x{int(hwnd):X}",
                "pid": int(pid.value),
                "process": pname,
                "title": _window_title(hwnd),
                "class": cls,
            }
        )
        return True

    user32.EnumWindows(EnumWindowsProc(cb), 0)
    return out


def _norm_process(value: str | None) -> str | None:
    if not value:
        return None
    v = value.strip().lower()
    if v == "all":
        return None
    if not v.endswith(".exe"):
        v += ".exe"
    return v


def _parse_hwnd(value) -> int | None:
    if value is None or value == "":
        return None
    if isinstance(value, int):
        return value
    s = str(value).strip()
    try:
        return int(s, 0)
    except Exception as ex:
        raise ControlError(f"invalid window_hwnd: {value!r}") from ex


def _filter_windows(
    *,
    window_hwnd=None,
    window_title: str | None = None,
    process_name: str | None = None,
    pid: int | None = None,
) -> list[dict]:
    hwnd = _parse_hwnd(window_hwnd)
    proc = _norm_process(process_name)
    wins = visible_windows()
    if hwnd is not None:
        wins = [w for w in wins if w["hwnd"] == hwnd]
    if proc:
        wins = [w for w in wins if w["process"].lower() == proc]
    if pid is not None:
        wins = [w for w in wins if w["pid"] == int(pid)]
    if window_title:
        needle = window_title.lower()
        wins = [w for w in wins if needle in (w["title"] or "").lower()]
    return wins


def select_window(
    *,
    window_hwnd=None,
    window_title: str | None = None,
    process_name: str | None = None,
    default_main: bool = True,
) -> dict:
    wins = _filter_windows(
        window_hwnd=window_hwnd, window_title=window_title, process_name=process_name
    )
    if not wins and window_hwnd is None and not window_title and not process_name and default_main:
        # Fallback: prefer the running Mozaik main window, then any Mozaik window,
        # then any Optimize window.
        allw = visible_windows()
        preferred = [w for w in allw if (w["title"] or "").startswith("Mozaik Enterprise")]
        if not preferred:
            preferred = [w for w in allw if w["process"].lower() == "mozaik.exe"]
        if not preferred:
            preferred = [w for w in allw if (w["title"] or "").startswith("Optimize!")]
        if preferred:
            wins = preferred
    if not wins:
        raise ControlError(
            "no matching visible Mozaik/Optimize window. Available: "
            + json.dumps(visible_windows(), ensure_ascii=False)
        )
    if len(wins) > 1:
        # Prefer titled windows, then the largest top-level window is not tracked;
        # callers that need a specific window should pass window_hwnd/title/process.
        titled = [w for w in wins if w["title"]]
        if len(titled) == 1:
            return titled[0]
    return wins[0]


def _window_wrapper(hwnd: int):
    app = Application(backend="uia").connect(handle=hwnd)
    return app.window(handle=hwnd)


def _children(wrapper) -> list:
    try:
        return list(wrapper.children())
    except Exception:
        return []


def _text_of(wrapper) -> str:
    try:
        t = wrapper.window_text()
        if t:
            return t
    except Exception:
        pass
    try:
        return getattr(wrapper.element_info, "name", "") or ""
    except Exception:
        return ""


def _info(wrapper, include_rect: bool = False) -> dict:
    info = {}
    try:
        ei = wrapper.element_info
        info["control_type"] = getattr(ei, "control_type", "") or ""
        info["name"] = getattr(ei, "name", None)
        if info["name"] is None:
            info["name"] = _text_of(wrapper)
        info["automation_id"] = getattr(ei, "automation_id", "") or ""
        info["class_name"] = getattr(ei, "class_name", "") or ""
        info["framework_id"] = getattr(ei, "framework_id", "") or ""
    except Exception:
        info.setdefault("control_type", "")
        info.setdefault("name", _text_of(wrapper))
        info.setdefault("automation_id", "")
        info.setdefault("class_name", "")
        info.setdefault("framework_id", "")
    try:
        info["enabled"] = bool(wrapper.is_enabled())
    except Exception:
        info["enabled"] = None
    try:
        info["visible"] = bool(wrapper.is_visible())
    except Exception:
        info["visible"] = None
    if include_rect:
        try:
            r = wrapper.rectangle()
            info["rect"] = [r.left, r.top, r.right, r.bottom]
        except Exception:
            info["rect"] = None
    return info


# ---------------------------------------------------------------------------
# Node cache and tree traversal
# ---------------------------------------------------------------------------

_nodes: dict[str, dict] = {}
_node_seq = 0


def _cache_node(wrapper, window_rec: dict | None = None) -> str:
    global _node_seq
    _node_seq += 1
    nid = f"n{_node_seq}"
    _nodes[nid] = {"wrapper": wrapper, "window": window_rec or {}}
    return nid


def _node_record(nid: str) -> dict:
    rec = _nodes.get(str(nid))
    if not rec:
        raise ControlError(
            f"node_id {nid!r} is not in the current element cache; run get_tree/find_elements again"
        )
    return rec


def _window_record_for_wrapper(wrapper, top_rec: dict | None = None) -> dict:
    if top_rec is not None:
        return top_rec
    try:
        pid = wrapper.element_info.process_id
    except Exception:
        pid = None
    for w in visible_windows():
        if pid is not None and w["pid"] == pid:
            return w
    return {}


def walk_tree(root_wrapper, root_window: dict, max_depth: int = 12, max_nodes: int = 800,
              include_rect: bool = False, predicate=None):
    """Breadth-first walk using UIA tree children. Returns matching node records."""
    out: list[dict] = []
    queue = deque([(root_wrapper, None, 0)])
    seen = 0
    while queue and seen < max_nodes:
        wrapper, parent_id, depth = queue.popleft()
        seen += 1
        try:
            info = _info(wrapper, include_rect=include_rect)
        except Exception:
            continue
        ok = True
        if predicate is not None:
            try:
                ok = bool(predicate(info))
            except Exception:
                ok = False
        nid = None
        if ok:
            nid = _cache_node(wrapper, root_window)
            out.append(
                {
                    "id": nid,
                    "parent_id": parent_id,
                    "depth": depth,
                    **info,
                    "window_hwnd": root_window.get("hwnd"),
                    "window_title": root_window.get("title", ""),
                    "pid": root_window.get("pid"),
                    "process": root_window.get("process", ""),
                }
            )
        if depth < max_depth:
            for ch in _children(wrapper):
                queue.append((ch, nid, depth + 1))
        if len(out) >= max_nodes:
            break
    return out


def _matches(info: dict, control_type=None, name=None, automation_id=None,
             name_contains=None, automation_id_contains=None) -> bool:
    if control_type:
        if (info.get("control_type") or "").lower() != control_type.lower():
            return False
    if name is not None and info.get("name") != name:
        return False
    if automation_id is not None and info.get("automation_id") != automation_id:
        return False
    if name_contains is not None:
        if name_contains.lower() not in (info.get("name") or "").lower():
            return False
    if automation_id_contains is not None:
        if automation_id_contains.lower() not in (info.get("automation_id") or "").lower():
            return False
    return True


def find_elements_impl(
    *,
    window_hwnd=None,
    window_title: str | None = None,
    process_name: str | None = None,
    parent_node_id: str | None = None,
    control_type: str | None = None,
    name: str | None = None,
    automation_id: str | None = None,
    name_contains: str | None = None,
    automation_id_contains: str | None = None,
    max_depth: int = 14,
    max_results: int = 100,
    max_nodes_per_window: int = 2500,
    include_rect: bool = False,
) -> list[dict]:
    if not any(
        x is not None for x in (control_type, name, automation_id, name_contains, automation_id_contains)
    ):
        raise ControlError("find_elements needs at least one of control_type/name/automation_id/name_contains/automation_id_contains")

    roots: list[tuple[object, dict]] = []
    if parent_node_id:
        rec = _node_record(parent_node_id)
        roots.append((rec["wrapper"], rec.get("window") or _window_record_for_wrapper(rec["wrapper"])))
    else:
        wins = _filter_windows(
            window_hwnd=window_hwnd, window_title=window_title, process_name=process_name
        )
        for w in wins:
            try:
                roots.append((_window_wrapper(w["hwnd"]), w))
            except Exception:
                continue

    results: list[dict] = []
    for root_wrapper, wrec in roots:
        def pred(info):
            return _matches(info, control_type, name, automation_id, name_contains, automation_id_contains)

        found = walk_tree(
            root_wrapper,
            wrec,
            max_depth=max_depth,
            max_nodes=min(max_nodes_per_window, max_results * 20 + 200),
            include_rect=include_rect,
            predicate=pred,
        )
        results.extend(found)
        if len(results) >= max_results:
            break
    return results[:max_results]


def find_descendants_impl(
    *,
    window_hwnd=None,
    window_title: str | None = None,
    process_name: str | None = None,
    parent_node_id: str | None = None,
    control_type: str | None = None,
    name: str | None = None,
    automation_id: str | None = None,
    name_contains: str | None = None,
    automation_id_contains: str | None = None,
    max_results: int = 100,
    include_rect: bool = False,
) -> list[dict]:
    """Search using UIA FindAll(TreeScope_Descendants) instead of the BFS children() walk.

    Some WPF templates expose elements that pywinauto's children() BFS does not reach in a
    hidden/inactive window (e.g. Room Viewer's right-side Render panel). This searches the
    full descendant set while retaining the same cached node_id mechanism.
    """
    if not any(x is not None for x in (control_type, name, automation_id, name_contains, automation_id_contains)):
        raise ControlError("find_descendants needs at least one of control_type/name/automation_id/name_contains/automation_id_contains")
    roots = []
    if parent_node_id:
        rec = _node_record(parent_node_id)
        roots.append((rec["wrapper"], rec.get("window") or _window_record_for_wrapper(rec["wrapper"])))
    else:
        for w in _filter_windows(window_hwnd=window_hwnd, window_title=window_title, process_name=process_name):
            try:
                roots.append((_window_wrapper(w["hwnd"]), w))
            except Exception:
                continue
    results: list[dict] = []
    errors = []
    for root_wrapper, wrec in roots:
        try:
            # WindowSpecification proxies descendants() differently; resolve the actual UIAWrapper first.
            wroot = root_wrapper.wrapper_object() if hasattr(root_wrapper, "wrapper_object") else root_wrapper
            nodes = wroot.descendants()
        except Exception as ex:
            errors.append(f"{type(ex).__name__}: {ex}")
            continue
        for w in nodes:
            try:
                info = _info(w, include_rect=include_rect)
                if not _matches(info, control_type, name, automation_id, name_contains, automation_id_contains):
                    continue
                nid = _cache_node(w, wrec)
                results.append({"id": nid, **info,
                                "window_hwnd": wrec.get("hwnd"), "window_title": wrec.get("title", ""),
                                "pid": wrec.get("pid"), "process": wrec.get("process", "")})
                if len(results) >= max_results:
                    break
            except Exception:
                continue
        if len(results) >= max_results:
            break
    if not results and errors:
        raise ControlError("find_descendants failed: " + "; ".join(errors))
    return results


def _resolve_element(
    *,
    node_id: str | None = None,
    window_hwnd=None,
    window_title: str | None = None,
    process_name: str | None = None,
    control_type: str | None = None,
    name: str | None = None,
    automation_id: str | None = None,
    index: int = 0,
):
    if node_id:
        rec = _node_record(node_id)
        wrapper = rec["wrapper"]
        info = _info(wrapper)
        info.update(id=str(node_id), window=(rec.get("window") or {}))
        return wrapper, info
    if not any(x is not None for x in (control_type, name, automation_id)):
        raise ControlError("provide node_id or at least one of name/automation_id/control_type")
    found = find_elements_impl(
        window_hwnd=window_hwnd,
        window_title=window_title,
        process_name=process_name,
        control_type=control_type,
        name=name,
        automation_id=automation_id,
        max_results=max(int(index) + 1, 20),
    )
    if len(found) <= int(index):
        raise ControlError(
            f"no element at index {index}; matches={len(found)} "
            f"(control_type={control_type!r}, name={name!r}, automation_id={automation_id!r})"
        )
    rec = found[int(index)]
    rec2 = _nodes[rec["id"]]
    return rec2["wrapper"], rec


def window_state_op(state: str = "maximized", node_id=None, window_hwnd=None, window_title=None,
                    process_name=None, control_type=None, name=None, automation_id=None, index=0) -> dict:
    """Set a window's visual state via UIA WindowPattern (normal/minimized/maximized)."""
    hwnd = None
    if node_id:
        wrapper = _node_record(node_id)["wrapper"]
        info = _info(wrapper)
        try: hwnd = int(wrapper.element_info.handle)
        except Exception: hwnd = None
    else:
        if window_hwnd is None and window_title is None and process_name is None:
            raise ControlError("window_state requires window_hwnd, window_title, or process_name")
        w = select_window(window_hwnd=window_hwnd, window_title=window_title, process_name=process_name)
        hwnd = int(w["hwnd"])
        wrapper = _window_wrapper(hwnd)
        info = _info(wrapper)
    states = {"normal": 0, "minimized": 1, "maximized": 2}
    if state not in states:
        raise ControlError(f"invalid state: {state!r}")
    pattern = "WindowPattern.SetWindowVisualState"
    try:
        wrapper.iface_window.SetWindowVisualState(states[state])
    except Exception as ex:
        if hwnd is None:
            raise ControlError(f"SetWindowVisualState failed: {type(ex).__name__}: {ex}") from ex
        # Some WPF windows do not expose WindowPattern; ShowWindow on the hidden desktop is safe.
        SW = {"normal": 9, "minimized": 6, "maximized": 3}[state]  # SW_RESTORE / SW_MINIMIZE / SW_MAXIMIZE
        if not user32.ShowWindow(hwnd, SW):
            raise ControlError(f"ShowWindow failed after {type(ex).__name__}: {ex}") from ex
        pattern = "ShowWindow"
    return {"ok": True, "pattern": pattern, "state": state, "element": _summarize(info)}


def focus_op(node_id=None, window_hwnd=None, window_title=None, process_name=None,
             control_type=None, name=None, automation_id=None, index=0) -> dict:
    """Set UIA keyboard focus to an element using IUIAutomationElement.SetFocus (no mouse/keyboard injection).
    This is only used by the hidden-desktop worker; it must never target a window on the interactive desktop."""
    wrapper, info = _resolve_element(
        node_id=node_id, window_hwnd=window_hwnd, window_title=window_title,
        process_name=process_name, control_type=control_type, name=name,
        automation_id=automation_id, index=index,
    )
    try:
        wrapper.set_focus()
    except Exception as ex:
        raise ControlError(f"SetFocus failed: {type(ex).__name__}: {ex}") from ex
    return {"ok": True, "pattern": "SetFocus", "element": _summarize(info)}


def legacy_default_op(node_id=None, window_hwnd=None, window_title=None, process_name=None,
                      control_type=None, name=None, automation_id=None, index=0) -> dict:
    """Invoke LegacyIAccessiblePattern.DoDefaultAction (e.g. a DataGrid row that exposes no Invoke pattern)."""
    wrapper, info = _resolve_element(
        node_id=node_id, window_hwnd=window_hwnd, window_title=window_title,
        process_name=process_name, control_type=control_type, name=name,
        automation_id=automation_id, index=index,
    )
    try:
        from pywinauto import uia_defines as uia_defs
        impl = uia_defs.get_elem_interface(wrapper.element_info.element, "LegacyIAccessible")
        impl.DoDefaultAction()
    except Exception as ex:
        raise ControlError(f"DoDefaultAction failed: {type(ex).__name__}: {ex}") from ex
    return {"ok": True, "pattern": "LegacyIAccessible.DoDefaultAction", "element": _summarize(info)}


def legacy_info_op(node_id=None, window_hwnd=None, window_title=None, process_name=None,
                   control_type=None, name=None, automation_id=None, index=0) -> dict:
    """Return LegacyIAccessible properties (Name/Value/Description/DefaultAction etc.) for an element."""
    wrapper, info = _resolve_element(
        node_id=node_id, window_hwnd=window_hwnd, window_title=window_title,
        process_name=process_name, control_type=control_type, name=name,
        automation_id=automation_id, index=index,
    )
    try:
        props = dict(wrapper.legacy_properties() or {})
    except Exception as ex:
        raise ControlError(f"legacy_properties failed: {type(ex).__name__}: {ex}") from ex
    return {"ok": True, "properties": props, "element": _summarize(info)}


def _try_pattern(wrapper, order: list[str]) -> tuple[str, list[str]]:
    errors: list[str] = []
    for pat in order:
        try:
            if pat == "invoke":
                wrapper.iface_invoke.Invoke()
                return "InvokePattern", errors
            if pat == "toggle":
                wrapper.iface_toggle.Toggle()
                return "TogglePattern", errors
            if pat == "select":
                wrapper.iface_selection_item.Select()
                return "SelectionItemPattern", errors
            if pat == "expand":
                wrapper.iface_expand_collapse.Expand()
                return "ExpandCollapsePattern.Expand", errors
            if pat == "collapse":
                wrapper.iface_expand_collapse.Collapse()
                return "ExpandCollapsePattern.Collapse", errors
        except Exception as ex:
            errors.append(f"{pat}: {type(ex).__name__}: {ex}")
    raise ControlError("no supported UIA pattern; " + "; ".join(errors))


def _summarize(info: dict) -> dict:
    keys = ("id", "control_type", "name", "automation_id", "enabled", "visible", "window_hwnd", "window_title", "pid", "process")
    out = {k: info.get(k) for k in keys if k in info}
    if "window" in info and isinstance(info["window"], dict):
        out["window"] = info["window"]
    return out


# ---------------------------------------------------------------------------
# Public control operations
# ---------------------------------------------------------------------------

def list_windows_op() -> dict:
    return {"ok": True, "windows": visible_windows()}


def get_tree_op(window_hwnd=None, window_title=None, process_name=None, max_depth=12,
                max_nodes=800, include_rect=False) -> dict:
    w = select_window(window_hwnd=window_hwnd, window_title=window_title, process_name=process_name)
    root = _window_wrapper(w["hwnd"])
    nodes = walk_tree(root, w, max_depth=int(max_depth), max_nodes=int(max_nodes), include_rect=bool(include_rect))
    return {"ok": True, "window": w, "node_count": len(nodes), "nodes": nodes}


def find_elements_op(**kwargs) -> dict:
    found = find_elements_impl(**kwargs)
    return {"ok": True, "count": len(found), "elements": found}


def get_state_op(node_id=None, window_hwnd=None, window_title=None, process_name=None,
                 control_type=None, name=None, automation_id=None, index=0) -> dict:
    wrapper, info = _resolve_element(
        node_id=node_id, window_hwnd=window_hwnd, window_title=window_title,
        process_name=process_name, control_type=control_type, name=name,
        automation_id=automation_id, index=index,
    )
    out = {"ok": True, "element": _summarize(info)}
    try:
        out["value"] = wrapper.iface_value.CurrentValue
    except Exception:
        pass
    try:
        out["toggle_state"] = int(wrapper.iface_toggle.CurrentToggleState)
    except Exception:
        pass
    try:
        out["selected"] = bool(wrapper.iface_selection_item.CurrentIsSelected)
    except Exception:
        pass
    try:
        out["expand_state"] = int(wrapper.iface_expand_collapse.CurrentExpandCollapseState)
    except Exception:
        pass
    return out


def invoke_op(node_id=None, window_hwnd=None, window_title=None, process_name=None,
              control_type=None, name=None, automation_id=None, index=0) -> dict:
    wrapper, info = _resolve_element(
        node_id=node_id, window_hwnd=window_hwnd, window_title=window_title,
        process_name=process_name, control_type=control_type, name=name,
        automation_id=automation_id, index=index,
    )
    ct = (info.get("control_type") or "").lower()
    if ct == "checkbox":
        order = ["toggle", "invoke"]
    elif ct in ("radiobutton", "tabitem", "listitem", "dataitem", "treeitem"):
        order = ["select", "invoke", "toggle", "expand"]
    elif ct == "menuitem":
        order = ["invoke", "expand", "select", "toggle"]
    else:
        order = ["invoke", "toggle", "select", "expand"]
    pattern, errors = _try_pattern(wrapper, order)
    return {"ok": True, "pattern": pattern, "attempt_errors": errors, "element": _summarize(info)}


def set_value_op(value: str, node_id=None, window_hwnd=None, window_title=None,
                 process_name=None, control_type=None, name=None, automation_id=None,
                 index=0) -> dict:
    wrapper, info = _resolve_element(
        node_id=node_id, window_hwnd=window_hwnd, window_title=window_title,
        process_name=process_name, control_type=control_type, name=name,
        automation_id=automation_id, index=index,
    )
    try:
        wrapper.iface_value.SetValue(str(value))
    except Exception as ex:
        raise ControlError(f"ValuePattern.SetValue failed: {type(ex).__name__}: {ex}") from ex
    return {"ok": True, "pattern": "ValuePattern.SetValue", "element": _summarize(info), "value": str(value)}


def toggle_op(node_id=None, window_hwnd=None, window_title=None, process_name=None,
              control_type=None, name=None, automation_id=None, index=0) -> dict:
    wrapper, info = _resolve_element(node_id=node_id, window_hwnd=window_hwnd, window_title=window_title,
                                      process_name=process_name, control_type=control_type, name=name,
                                      automation_id=automation_id, index=index)
    try:
        wrapper.iface_toggle.Toggle()
    except Exception as ex:
        raise ControlError(f"TogglePattern.Toggle failed: {type(ex).__name__}: {ex}") from ex
    return {"ok": True, "pattern": "TogglePattern", "element": _summarize(info)}


def select_op(node_id=None, window_hwnd=None, window_title=None, process_name=None,
              control_type=None, name=None, automation_id=None, index=0) -> dict:
    wrapper, info = _resolve_element(node_id=node_id, window_hwnd=window_hwnd, window_title=window_title,
                                      process_name=process_name, control_type=control_type, name=name,
                                      automation_id=automation_id, index=index)
    try:
        wrapper.iface_selection_item.Select()
    except Exception as ex:
        raise ControlError(f"SelectionItemPattern.Select failed: {type(ex).__name__}: {ex}") from ex
    return {"ok": True, "pattern": "SelectionItemPattern", "element": _summarize(info)}


def expand_op(**kwargs) -> dict:
    wrapper, info = _resolve_element(**kwargs)
    try:
        wrapper.iface_expand_collapse.Expand()
    except Exception as ex:
        raise ControlError(f"ExpandCollapsePattern.Expand failed: {type(ex).__name__}: {ex}") from ex
    return {"ok": True, "pattern": "ExpandCollapsePattern.Expand", "element": _summarize(info)}


def collapse_op(**kwargs) -> dict:
    wrapper, info = _resolve_element(**kwargs)
    try:
        wrapper.iface_expand_collapse.Collapse()
    except Exception as ex:
        raise ControlError(f"ExpandCollapsePattern.Collapse failed: {type(ex).__name__}: {ex}") from ex
    return {"ok": True, "pattern": "ExpandCollapsePattern.Collapse", "element": _summarize(info)}


def close_window_op(window_hwnd=None, window_title=None, process_name=None, non_blocking: bool = False) -> dict:
    w = select_window(window_hwnd=window_hwnd, window_title=window_title, process_name=process_name)
    hwnd = w["hwnd"]
    if non_blocking:
        # Post WM_CLOSE without waiting for the window to process it. Synchronous
        # WindowPattern.Close() blocks inside the worker if the app opens a modal
        # confirmation (e.g. "Save?") during Closing. Existing callers pass nothing
        # and keep the original synchronous behaviour.
        ok = user32.PostMessageW(hwnd, 0x0010, 0, 0)
        if not ok:
            raise ControlError(f"WM_CLOSE post failed for hwnd {hwnd}")
        return {"ok": True, "pattern": "WM_CLOSE (non-blocking post)", "window": w}
    try:
        wrapper = _window_wrapper(hwnd)
        wrapper.iface_window.Close()
        return {"ok": True, "pattern": "WindowPattern.Close", "window": w}
    except Exception as ex:
        # Some owned WPF popups do not expose the UIA WindowPattern. WM_CLOSE is a
        # targeted window message, not a mouse/keyboard event, and only affects this hwnd.
        ok = user32.PostMessageW(hwnd, 0x0010, 0, 0)
        time.sleep(0.4)
        if not ok:
            raise ControlError(f"WindowPattern.Close failed ({type(ex).__name__}: {ex}); WM_CLOSE also failed") from ex
        if user32.IsWindow(hwnd):
            raise ControlError(f"WindowPattern.Close failed ({type(ex).__name__}: {ex}); WM_CLOSE posted but window is still open (close confirmation may be pending)")
        return {"ok": True, "pattern": "WM_CLOSE", "window": w}


def wait_for_op(present=True, timeout_ms=10000, node_id=None, window_hwnd=None,
                window_title=None, process_name=None, control_type=None, name=None,
                automation_id=None, index=0) -> dict:
    deadline = time.time() + max(0.0, int(timeout_ms) / 1000.0)
    last_err = None
    while True:
        try:
            wrapper, info = _resolve_element(
                node_id=node_id, window_hwnd=window_hwnd, window_title=window_title,
                process_name=process_name, control_type=control_type, name=name,
                automation_id=automation_id, index=index,
            )
            if present:
                return {"ok": True, "present": True, "element": _summarize(info)}
            last_err = "element still present"
        except Exception as ex:
            last_err = str(ex)
            if not present:
                return {"ok": True, "present": False}
        if time.time() >= deadline:
            raise ControlError(f"wait_for timed out: {last_err}")
        time.sleep(0.2)


# ---------------------------------------------------------------------------
# Menu command helper (pattern-only, no keyboard/mouse)
# ---------------------------------------------------------------------------

def _menu_matches_in_wrapper(wrapper) -> list:
    """Find visible MenuItem elements in a wrapper tree (depth-limited)."""
    out = []
    queue = deque([(wrapper, 0)])
    seen = 0
    while queue and seen < 2500:
        w, depth = queue.popleft()
        seen += 1
        try:
            inf = _info(w)
            ok = (inf.get("control_type") or "").lower() == "menuitem"
            if ok:
                try:
                    ok = bool(w.is_visible())
                except Exception:
                    ok = False
            if ok:
                out.append((w, inf))
        except Exception:
            pass
        if depth < 12:
            for ch in _children(w):
                queue.append((ch, depth + 1))
    return out


def _find_menu_items(pid: int, item_name: str, main_hwnd: int | None = None, first_level: bool = False):
    wins = [w for w in visible_windows() if w["pid"] == pid]
    if first_level and main_hwnd:
        wins = [w for w in wins if w["hwnd"] == main_hwnd] or wins
    found = []
    for wrec in wins:
        try:
            wrapper = _window_wrapper(wrec["hwnd"])
        except Exception:
            continue
        for mw, inf in _menu_matches_in_wrapper(wrapper):
            if (inf.get("name") or "") == item_name:
                found.append((mw, inf, wrec))
    if not found:
        # case-insensitive fallback
        for wrec in wins:
            try:
                wrapper = _window_wrapper(wrec["hwnd"])
            except Exception:
                continue
            for mw, inf in _menu_matches_in_wrapper(wrapper):
                if (inf.get("name") or "").lower() == item_name.lower():
                    found.append((mw, inf, wrec))
    return found


def _collapse_leftover_menus(pid: int, main_hwnd: int | None = None) -> None:
    """Best-effort collapse of expanded menu items left open by a failed sequence.

    WPF menu bars wrap MenuItems inside a Menu container, so use the same tree search
    as menu lookup rather than root.children() alone. Never raises out of best-effort cleanup.
    """
    try:
        wins = [w for w in visible_windows() if w["pid"] == pid]
    except Exception:
        return
    for wrec in wins:
        if main_hwnd and wrec["hwnd"] != main_hwnd:
            continue
        try:
            root = _window_wrapper(wrec["hwnd"])
            for child, _inf in _menu_matches_in_wrapper(root):
                try:
                    if int(child.iface_expand_collapse.CurrentExpandCollapseState) == 1:
                        child.iface_expand_collapse.Collapse()
                except Exception:
                    continue
        except Exception:
            continue


_ASYNC_MENU_LOCK = threading.Lock()


def menu_command_op(path, window_hwnd=None, window_title=None, process_name=None, async_dispatch: bool = False) -> dict:
    if not isinstance(path, (list, tuple)) or not path:
        raise ControlError("path must be a non-empty array of menu item names")
    if async_dispatch:
        # Run the menu sequence on ONE daemon thread at a time (single-flight lock) and
        # return immediately. The last menu item's UIA Invoke() can block until a modal
        # ShowDialog() closes; running it on the worker loop would stall every RPC, while
        # starting a second overlapping menu thread would race a disabled main window.
        import pythoncom
        import traceback

        if not _ASYNC_MENU_LOCK.acquire(blocking=False):
            raise ControlError("another async menu_command is already running")

        def _run_menu():
            target_pid, target_hwnd = None, window_hwnd
            try:
                pythoncom.CoInitialize()
            except Exception:
                pass
            try:
                try:
                    w = select_window(window_hwnd=window_hwnd, window_title=window_title, process_name=process_name)
                    target_pid, target_hwnd = w.get("pid"), w.get("hwnd")
                except Exception:
                    pass
                menu_command_op(path=path, window_hwnd=window_hwnd, window_title=window_title,
                                process_name=process_name, async_dispatch=False)
            except Exception as ex:
                traceback.print_exc(file=sys.stderr)
                print(f"[mozaik-mcp worker] async menu_command failed for {list(path)}: {ex}", file=sys.stderr, flush=True)
                if target_pid is not None:
                    _collapse_leftover_menus(target_pid, target_hwnd)
            finally:
                try:
                    pythoncom.CoUninitialize()
                except Exception:
                    pass
                _ASYNC_MENU_LOCK.release()

        try:
            threading.Thread(target=_run_menu, name="mozaik-menu-async", daemon=True).start()
        except Exception:
            _ASYNC_MENU_LOCK.release()
            raise
        return {"ok": True, "async": True, "path": list(path)}
    w = select_window(window_hwnd=window_hwnd, window_title=window_title, process_name=process_name)
    pid = w["pid"]
    main_hwnd = w["hwnd"]
    steps = []
    for idx, item_name in enumerate(path):
        item_name = str(item_name)
        if idx == 0:
            matches = _find_menu_items(pid, item_name, main_hwnd=main_hwnd, first_level=True)
            # If the first item is not in main window, search all process windows.
            if not matches:
                matches = _find_menu_items(pid, item_name, first_level=False)
        else:
            deadline = time.time() + 2.0
            matches = []
            while time.time() < deadline:
                matches = _find_menu_items(pid, item_name, first_level=False)
                if matches:
                    break
                time.sleep(0.15)
        if not matches:
            raise ControlError(f"menu item not found at step {idx}: {item_name!r}")
        # Prefer enabled menu items, then the first match.
        enabled = [(mw, inf, wr) for mw, inf, wr in matches if inf.get("enabled") is not False]
        mw, inf, wr = (enabled or matches)[0]
        is_last = idx == len(path) - 1
        order = (["invoke", "select", "toggle", "expand"] if is_last else ["expand", "invoke", "select"])
        try:
            pattern, _errs = _try_pattern(mw, order)
        except Exception as ex:
            raise ControlError(f"menu step {idx} {item_name!r} failed: {ex}") from ex
        steps.append({"item": item_name, "pattern": pattern, "window": wr})
        time.sleep(0.3)
    return {"ok": True, "path": list(path), "steps": steps}


# ---------------------------------------------------------------------------
# Screenshot and target-window input (no global SendInput / foreground change)
# ---------------------------------------------------------------------------

gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)


class _RECT(ctypes.Structure):
    _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long), ("right", ctypes.c_long), ("bottom", ctypes.c_long)]


class _POINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


user32.ClientToScreen.argtypes = [wintypes.HWND, ctypes.POINTER(_POINT)]
user32.ClientToScreen.restype = wintypes.BOOL


class _BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wintypes.DWORD),
        ("biWidth", ctypes.c_long),
        ("biHeight", ctypes.c_long),
        ("biPlanes", wintypes.WORD),
        ("biBitCount", wintypes.WORD),
        ("biCompression", wintypes.DWORD),
        ("biSizeImage", wintypes.DWORD),
        ("biXPelsPerMeter", ctypes.c_long),
        ("biYPelsPerMeter", ctypes.c_long),
        ("biClrUsed", wintypes.DWORD),
        ("biClrImportant", wintypes.DWORD),
    ]


class _BITMAPINFO(ctypes.Structure):
    _fields_ = [("bmiHeader", _BITMAPINFOHEADER), ("bmiColors", wintypes.DWORD * 3)]


user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(_RECT)]
user32.GetWindowRect.restype = wintypes.BOOL
user32.GetWindowDC.argtypes = [wintypes.HWND]
user32.GetWindowDC.restype = wintypes.HDC
user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
user32.ReleaseDC.restype = ctypes.c_int
user32.PrintWindow.argtypes = [wintypes.HWND, wintypes.HDC, wintypes.UINT]
user32.PrintWindow.restype = wintypes.BOOL
user32.ScreenToClient.argtypes = [wintypes.HWND, ctypes.POINTER(_POINT)]
user32.ScreenToClient.restype = wintypes.BOOL
user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
user32.PostMessageW.restype = wintypes.BOOL
user32.SendMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
user32.SendMessageW.restype = ctypes.c_ssize_t
user32.VkKeyScanW.argtypes = [wintypes.WCHAR]
user32.VkKeyScanW.restype = ctypes.c_short
gdi32.CreateCompatibleDC.argtypes = [wintypes.HDC]
gdi32.CreateCompatibleDC.restype = wintypes.HDC
gdi32.CreateCompatibleBitmap.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int]
gdi32.CreateCompatibleBitmap.restype = wintypes.HBITMAP
gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
gdi32.SelectObject.restype = wintypes.HGDIOBJ
gdi32.GetDIBits.argtypes = [wintypes.HDC, wintypes.HBITMAP, wintypes.UINT, wintypes.UINT, ctypes.c_void_p, ctypes.c_void_p, wintypes.UINT]
gdi32.GetDIBits.restype = ctypes.c_int
gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
gdi32.DeleteObject.restype = wintypes.BOOL
gdi32.DeleteDC.argtypes = [wintypes.HDC]
gdi32.DeleteDC.restype = wintypes.BOOL


def _top_hwnd_for_element(wrapper, info: dict, window_hwnd=None) -> int:
    if window_hwnd:
        h = _parse_hwnd(window_hwnd)
        if h:
            return h
    try:
        top = wrapper.top_level_parent()
        h = int(top.handle)
        if h:
            return h
    except Exception:
        pass
    rec = _window_record_for_wrapper(wrapper)
    if rec.get("hwnd"):
        return int(rec["hwnd"])
    raise ControlError("unable to resolve the top-level window for input")


def _center_client_point(hwnd: int, wrapper) -> tuple[int, int]:
    try:
        r = wrapper.rectangle()
        sx, sy = int((r.left + r.right) / 2), int((r.top + r.bottom) / 2)
    except Exception as ex:
        raise ControlError(f"unable to get element bounds: {ex}") from ex
    pt = _POINT(sx, sy)
    if not user32.ScreenToClient(hwnd, ctypes.byref(pt)):
        raise ControlError("ScreenToClient failed")
    return int(pt.x), int(pt.y)


def _click_at(hwnd: int, x: int, y: int, button: str = "left", count: int = 1, duration_ms: int = 30) -> None:
    lp = (int(y) & 0xFFFF) << 16 | (int(x) & 0xFFFF)
    down, up, mk = (0x0201, 0x0202, 0x0001) if button != "right" else (0x0204, 0x0205, 0x0002)
    user32.PostMessageW(hwnd, 0x0200, 0, lp)
    time.sleep(0.03)
    for _ in range(max(1, count)):
        user32.PostMessageW(hwnd, down, mk, lp)
        time.sleep(max(0.01, duration_ms / 1000.0))
        user32.PostMessageW(hwnd, up, 0, lp)
        time.sleep(0.05)


def _drag_at(hwnd: int, x1: int, y1: int, x2: int, y2: int, duration_ms: int = 300) -> None:
    def lp(x, y):
        return (int(y) & 0xFFFF) << 16 | (int(x) & 0xFFFF)

    user32.PostMessageW(hwnd, 0x0200, 0, lp(x1, y1))
    time.sleep(0.05)
    user32.PostMessageW(hwnd, 0x0201, 0x0001, lp(x1, y1))
    steps = max(4, 12)
    for i in range(1, steps + 1):
        t = i / steps
        user32.PostMessageW(hwnd, 0x0200, 0x0001, lp(round(x1 + (x2 - x1) * t), round(y1 + (y2 - y1) * t)))
        time.sleep(max(0.005, duration_ms / 1000.0 / steps))
    user32.PostMessageW(hwnd, 0x0202, 0, lp(x2, y2))


_VK_NAMES = {
    "backspace": 0x08, "tab": 0x09, "enter": 0x0D, "return": 0x0D, "shift": 0x10, "ctrl": 0x11,
    "control": 0x11, "alt": 0x12, "esc": 0x1B, "escape": 0x1B, "space": 0x20, "pageup": 0x21,
    "pagedown": 0x22, "end": 0x23, "home": 0x24, "left": 0x25, "up": 0x26, "right": 0x27,
    "down": 0x28, "delete": 0x2E, "insert": 0x2D,
}


def _vk_for(name: str) -> int:
    s = name.strip().lower()
    if s in _VK_NAMES:
        return _VK_NAMES[s]
    if len(s) == 1:
        code = ord(s.upper())
        if 0x30 <= code <= 0x39 or 0x41 <= code <= 0x5A:
            return code
        res = user32.VkKeyScanW(s)
        if res != -1:
            return res & 0xFF
    if s.startswith("f") and s[1:].isdigit():
        n = int(s[1:])
        if 1 <= n <= 24:
            return 0x70 + n - 1
    raise ControlError(f"unsupported key name: {name}")


user32.MapVirtualKeyW.argtypes = [wintypes.UINT, wintypes.UINT]
user32.MapVirtualKeyW.restype = wintypes.UINT


def _send_key(hwnd: int, key: str, modifiers: list[str] | None = None) -> None:
    mod_list = [_vk_for(m) for m in (modifiers or [])]
    vk = _vk_for(key)
    scan = user32.MapVirtualKeyW(vk, 0) & 0xFF

    def key_lparam(v: int, is_up: bool) -> int:
        sc = user32.MapVirtualKeyW(v, 0) & 0xFF
        lp = 1 | (sc << 16)
        if is_up:
            lp |= (1 << 30) | (1 << 31)
        return lp

    for m in mod_list:
        user32.SendMessageW(hwnd, 0x0100, m, key_lparam(m, False))
    user32.SendMessageW(hwnd, 0x0100, vk, key_lparam(vk, False))
    time.sleep(0.03)
    user32.SendMessageW(hwnd, 0x0101, vk, key_lparam(vk, True))
    for m in reversed(mod_list):
        user32.SendMessageW(hwnd, 0x0101, m, key_lparam(m, True))


def screenshot_op(window_hwnd=None, window_title=None, process_name=None, image_path=None,
                  max_width: int = 1600, capture_mode: str | None = None) -> dict:
    """Capture one Mozaik/Optimize top-level window using PrintWindow/WM_PRINT."""
    from PIL import Image

    w = select_window(window_hwnd=window_hwnd, window_title=window_title, process_name=process_name)
    hwnd = w["hwnd"]
    rect = _RECT()
    if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
        raise ControlError("GetWindowRect failed")
    width, height = max(1, rect.right - rect.left), max(1, rect.bottom - rect.top)
    hdc = user32.GetWindowDC(hwnd)
    if not hdc:
        raise ControlError("GetWindowDC failed")

    def capture(mode: str):
        memdc = gdi32.CreateCompatibleDC(hdc)
        bmp = gdi32.CreateCompatibleBitmap(hdc, width, height)
        old = gdi32.SelectObject(memdc, bmp)
        try:
            if mode in ("pw2", "pw0", "pw1"):
                flag = {"pw2": 2, "pw0": 0, "pw1": 1}[mode]
                ok = user32.PrintWindow(hwnd, memdc, flag)
                if not ok:
                    return None
            elif mode == "wmprint":
                user32.SendMessageW(hwnd, 0x0317, memdc, 0x1F)
            else:
                raise ControlError(f"unknown capture_mode: {mode}")
            bmi = _BITMAPINFO()
            bmi.bmiHeader.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
            bmi.bmiHeader.biWidth = width
            bmi.bmiHeader.biHeight = -height
            bmi.bmiHeader.biPlanes = 1
            bmi.bmiHeader.biBitCount = 32
            bmi.bmiHeader.biCompression = 0
            buf = ctypes.create_string_buffer(width * height * 4)
            gdi32.GetDIBits(memdc, bmp, 0, height, buf, ctypes.byref(bmi), 0)
            return Image.frombuffer("RGB", (width, height), buf, "raw", "BGRX", 0, 1).copy()
        finally:
            gdi32.SelectObject(memdc, old)
            gdi32.DeleteObject(bmp)
            gdi32.DeleteDC(memdc)

    modes = [capture_mode] if capture_mode else ["pw2", "wmprint", "pw0"]
    try:
        img = None
        used_mode = None
        blank = True
        for mode in modes:
            try:
                candidate = capture(mode)
            except Exception:
                candidate = None
            if candidate is None:
                continue
            img = candidate
            used_mode = mode
            extrema = candidate.convert("L").getextrema()
            if extrema[0] != extrema[1]:
                blank = False
                break
        if img is None:
            raise ControlError("PrintWindow/WM_PRINT produced no image")
        if max_width and width > int(max_width):
            ratio = int(max_width) / float(width)
            img = img.resize((int(max_width), max(1, int(height * ratio))), Image.Resampling.LANCZOS)
        if not image_path:
            raise ControlError("image_path is required")
        import os

        os.makedirs(os.path.dirname(os.path.abspath(image_path)), exist_ok=True)
        img.save(image_path, format="PNG", optimize=True)
        return {"ok": True, "window": w, "width": img.width, "height": img.height, "image_path": image_path, "captureMode": used_mode, "blank": blank}
    finally:
        user32.ReleaseDC(hwnd, hdc)


def input_op(action: str, node_id=None, window_hwnd=None, window_title=None, process_name=None,
             control_type=None, name=None, automation_id=None, index: int = 0,
             x=None, y=None, to_x=None, to_y=None, text: str | None = None, key: str | None = None,
             modifiers: list[str] | None = None, button: str = "left", count: int = 1,
             delta: int = 0, duration_ms: int = 250) -> dict:
    """Send target-window-scoped input messages. Never uses SendInput or activates a window."""
    wrapper = None
    elem_info = None
    has_elem_selector = node_id is not None or any(v is not None for v in (control_type, name, automation_id))
    if has_elem_selector:
        wrapper, elem_info = _resolve_element(
            node_id=node_id, window_hwnd=window_hwnd, window_title=window_title,
            process_name=process_name, control_type=control_type, name=name,
            automation_id=automation_id, index=index,
        )
        hwnd = _top_hwnd_for_element(wrapper, elem_info, window_hwnd)
    else:
        w = select_window(window_hwnd=window_hwnd, window_title=window_title, process_name=process_name)
        hwnd = int(w["hwnd"])
    if x is None and y is None and wrapper is not None:
        x, y = _center_client_point(hwnd, wrapper)
    elif x is None or y is None:
        if action not in ("type", "key"):
            raise ControlError("x and y are required when no element is selected")
    act = action.lower()
    if act in ("click", "double_click", "right_click"):
        if act == "double_click":
            _click_at(hwnd, int(x), int(y), "left", count=2, duration_ms=duration_ms)
        else:
            _click_at(hwnd, int(x), int(y), "right" if act == "right_click" else "left", count=max(1, int(count)), duration_ms=duration_ms)
    elif act == "hover":
        user32.PostMessageW(hwnd, 0x0200, 0, (int(y) & 0xFFFF) << 16 | (int(x) & 0xFFFF))
    elif act == "drag":
        if to_x is None or to_y is None:
            raise ControlError("to_x and to_y are required for drag")
        _drag_at(hwnd, int(x), int(y), int(to_x), int(to_y), duration_ms=duration_ms)
    elif act == "scroll":
        pt = _POINT(int(x), int(y))
        user32.ClientToScreen(hwnd, ctypes.byref(pt))
        lp = (int(pt.y) & 0xFFFF) << 16 | (int(pt.x) & 0xFFFF)
        user32.PostMessageW(hwnd, 0x020A, (int(delta) & 0xFFFF) << 16, lp)
    elif act == "type":
        if text is None:
            raise ControlError("text is required for type")
        if wrapper is not None:
            try:
                wrapper.set_focus()
                time.sleep(0.05)
            except Exception:
                pass
        for ch in str(text):
            if ch == "\n":
                _send_key(hwnd, "enter")
            elif ch == "\t":
                _send_key(hwnd, "tab")
            else:
                user32.PostMessageW(hwnd, 0x0102, ord(ch), 1)
            time.sleep(0.005)
    elif act == "key":
        if not key:
            raise ControlError("key is required for key action")
        parts = key.split("+")
        k = parts[-1]
        mods = list(modifiers or [])
        prefix_mods = [p.lower() for p in parts[:-1] if p.lower() in ("ctrl", "control", "alt", "shift", "cmd", "win")]
        for p in prefix_mods:
            mods.append("ctrl" if p == "control" else p)
        if wrapper is not None:
            try:
                wrapper.set_focus()
                time.sleep(0.05)
            except Exception:
                pass
        _send_key(hwnd, k, mods)
    else:
        raise ControlError(f"unsupported ui_input action: {action}")
    return {"ok": True, "action": act, "window_hwnd": hwnd, "x": x, "y": y, "element": _summarize(elem_info) if elem_info else None}


def describe_windows_text() -> str:
    return json.dumps(list_windows_op(), ensure_ascii=False, indent=2)

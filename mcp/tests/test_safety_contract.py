"""Static safety contract checks for the MCP implementation.

The operator requires no global pointer/keyboard injection and no foreground
activation. The worker RPC surface must not re-introduce those capabilities.
"""

from __future__ import annotations

import ast
import io
import re
import sys
import tokenize
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
APP = ROOT / "mcp" / "mozaik_app"
FORBIDDEN_CODE_NAMES = {
    "SetForegroundWindow",
    "SwitchToThisWindow",
    "click_input",
    "send_keys",
    "SendInput",
    "mouse_event",
    "keybd_event",
    "activate_window",
    "switch_window",
}


def code_names(path: Path) -> set[str]:
    names: set[str] = set()
    with path.open("r", encoding="utf-8") as fh:
        for tok in tokenize.generate_tokens(fh.readline):
            if tok.type == tokenize.NAME:
                names.add(tok.string)
    return names


def behavior_failures() -> list[str]:
    """Small pure checks for prompt/dialog behavior that regex assertions cannot prove."""
    failures: list[str] = []
    sys.path.insert(0, str(ROOT / "mcp"))
    from mozaik_app import actions

    sample_windows = [
        {"hwnd": 1, "title": "Mozaik Enterprise - Job: Sample", "class": "HwndWrapper", "process": "Mozaik.exe"},
        {"hwnd": 2, "title": "Optimize! - Run", "class": "HwndWrapper", "process": "Optimize.exe"},
        {"hwnd": 3, "title": "", "class": "HwndWrapper", "process": "Mozaik.exe"},
        {"hwnd": 4, "title": "Tooltip", "class": "HwndWrapper", "process": "Mozaik.exe"},
        {"hwnd": 5, "title": "Other", "class": "Edit", "process": "notepad.exe"},
        {"hwnd": 6, "title": "Admin Center", "class": "HwndWrapper", "process": "Mozaik.exe"},
    ]
    orig_windows = actions.windows
    try:
        actions.windows = lambda _session: sample_windows
        hwnds = [w["hwnd"] for w in actions._dialog_candidates(object())]
        if hwnds != [3, 6]:
            failures.append(f"actions.py: _dialog_candidates returned {hwnds}, expected [3, 6]")
    finally:
        actions.windows = orig_windows

    pending = ["Done.", "Success"]
    dismissed: list[str] = []

    def fake_windows(_session):
        if not pending:
            return []
        return [{"hwnd": 100 + len(dismissed), "title": pending[0], "class": "HwndWrapper", "process": "Mozaik.exe"}]

    def fake_dismiss(_session, win):
        dismissed.append(win["title"])
        pending.pop(0)
        return True, None

    orig_dismiss = actions._dismiss_info_prompt
    try:
        actions.windows = fake_windows
        actions._dismiss_info_prompt = fake_dismiss
        actions.handle_auto_prompts(object(), max_rounds=5)
    finally:
        actions.windows = orig_windows
        actions._dismiss_info_prompt = orig_dismiss
    if dismissed != ["Done.", "Success"]:
        failures.append(f"actions.py: message-less info prompts were not all handled: {dismissed}")

    warning_calls: list[str] = []
    try:
        actions.windows = lambda _session: [
            {"hwnd": 200, "title": "Warning", "class": "HwndWrapper", "process": "Mozaik.exe"}
        ]
        actions._dismiss_info_prompt = lambda _session, win: warning_calls.append(win["title"]) or (True, None)
        actions.handle_info_prompts(object(), max_rounds=2)
    finally:
        actions.windows = orig_windows
        actions._dismiss_info_prompt = orig_dismiss
    if warning_calls:
        failures.append("actions.py: Warning prompt was auto-dismissed")

    orig_wreq = actions.wreq
    try:
        for state, expected in ((0, False), (1, True), (2, False)):
            actions.wreq = lambda _session, _method, timeout=10, _state=state, **params: {"toggle_state": _state}
            got = actions._radio_selected(object(), "node")
            if got is not expected:
                failures.append(f"actions.py: _radio_selected(ToggleState={state}) returned {got}")
        actions.wreq = lambda *args, **kwargs: {"selected": True, "toggle_state": 0}
        if not actions._radio_selected(object(), "node"):
            failures.append("actions.py: _radio_selected must prefer SelectionItem.selected")
    finally:
        actions.wreq = orig_wreq
    for state, expected in ((0, False), (1, True), (2, None), (None, None)):
        got = actions._toggle_is_on({"toggle_state": state})
        if got is not expected:
            failures.append(f"actions.py: _toggle_is_on(ToggleState={state}) returned {got}, expected {expected}")

    # _set_checkbox reads state via wreq and toggles via wreq; an Indeterminate
    # checkbox must not be mistaken for "already checked".
    toggled: list[str] = []
    orig_find = actions.find_elements
    try:
        actions.find_elements = lambda *a, **k: [{"id": "cb"}]

        def fake_wreq(_session, method, timeout=10, **params):
            if method == "toggle":
                toggled.append("toggle")
            return {"toggle_state": 2}

        actions.wreq = fake_wreq
        actions._set_checkbox(object(), "hwnd", "Create_CheckBox", desired=True)
    finally:
        actions.find_elements = orig_find
        actions.wreq = orig_wreq
    if "toggle" not in toggled:
        failures.append("actions.py: _set_checkbox must not treat Indeterminate ToggleState as already checked")

    # account_session must invoke the actual 15.0.7.0 Help menu labels
    # ("Log in to Cyncly Account" logged out / "Logout of Cyncly Account" logged in).
    orig_require_main = actions._require_main
    orig_menu_command = actions.menu_command
    menu_calls: list[list[str]] = []
    try:
        actions._require_main = lambda _session: {"hwnd": 1}
        actions.menu_command = lambda _session, path, **kw: menu_calls.append(list(path)) or {"ok": True}
        for action, label in (("login", "Log in to Cyncly Account"), ("logout", "Logout of Cyncly Account")):
            res = actions.account_session(types.SimpleNamespace(mode="visible"), action=action)
            if menu_calls[-1:] != [["Help", label]]:
                failures.append(f"actions.py: account_session({action!r}) menu path {menu_calls[-1:]} != [['Help', {label!r}]]")
            if res.get("action") != action or res.get("menuInvoked") is not True or "note" not in res:
                failures.append(f"actions.py: account_session({action!r}) result shape changed: {res}")
        actions.account_session(types.SimpleNamespace(mode="visible"))
        if menu_calls[-1:] != [["Help", "Log in to Cyncly Account"]]:
            failures.append(f"actions.py: account_session default action path {menu_calls[-1:]} != login")
        before = len(menu_calls)
        try:
            actions.account_session(types.SimpleNamespace(mode="visible"), action="switch")
            failures.append("actions.py: account_session accepted an invalid action")
        except actions.AppError as ex:
            if ex.code != "invalid_argument":
                failures.append(f"actions.py: account_session invalid action code {ex.code!r}")
        if len(menu_calls) != before:
            failures.append("actions.py: account_session invoked a menu item for an invalid action")
        before = len(menu_calls)
        try:
            actions.account_session(types.SimpleNamespace(mode="hidden"), action="login")
            failures.append("actions.py: account_session did not enforce requires_visible_session")
        except actions.AppError as ex:
            if ex.code != "requires_visible_session":
                failures.append(f"actions.py: account_session hidden guard code {ex.code!r}")
        if len(menu_calls) != before:
            failures.append("actions.py: account_session invoked a menu item in a hidden session")
    finally:
        actions._require_main = orig_require_main
        actions.menu_command = orig_menu_command

    # Real unit checks for menu_command_op async_dispatch guards (no Mozaik needed):
    # (a) path validation runs before async branch (empty path raises in async mode too);
    # (b) single-flight lock rejects a second async menu while one is still running.
    sys.path.insert(0, str(ROOT / "mcp"))
    import warnings
    with warnings.catch_warnings():
        # pywinauto emits "Revert to STA COM threading mode" on first import; keep stdout clean for runner summaries.
        warnings.filterwarnings("ignore", message="Revert to STA COM threading mode", category=UserWarning)
        from mozaik_app import control as mcp_control
    for bad_path in ([], None):
        try:
            mcp_control.menu_command_op(bad_path, async_dispatch=True)
            failures.append(f"control.py: menu_command_op(path={bad_path!r}, async_dispatch=True) returned instead of raising ControlError")
        except mcp_control.ControlError:
            pass
        except Exception as ex:
            failures.append(f"control.py: menu_command_op bad path raised {type(ex).__name__}, expected ControlError")
    if not hasattr(mcp_control, "_ASYNC_MENU_LOCK"):
        failures.append("control.py: _ASYNC_MENU_LOCK single-flight lock missing for async menu_command")
    else:
        mcp_control._ASYNC_MENU_LOCK.acquire()
        try:
            mcp_control.menu_command_op(["Libraries", "Materials..."], async_dispatch=True)
            failures.append("control.py: menu_command_op(async_dispatch=True) started a second thread while one was running (no single-flight guard)")
        except mcp_control.ControlError:
            pass
        except Exception as ex:
            failures.append(f"control.py: async single-flight rejection raised {type(ex).__name__}, expected ControlError")
        finally:
            mcp_control._ASYNC_MENU_LOCK.release()
        if mcp_control._ASYNC_MENU_LOCK.locked():
            failures.append("control.py: _ASYNC_MENU_LOCK leaked locked state after rejection")

        # Real daemon-thread lifecycle test: start async menu with a failing internal step
        # and verify _run_menu releases the lock in its own `finally` (not just reject path).
        orig_select = mcp_control.select_window
        orig_find_items = mcp_control._find_menu_items
        orig_collapse = mcp_control._collapse_leftover_menus
        import io as _io
        import time as _time
        import contextlib as _ctx
        err_buf = _io.StringIO()
        try:
            mcp_control.select_window = lambda **kw: {"pid": 999999, "hwnd": 999999, "title": "Fake Main"}
            def _boom_find(*a, **kw):
                raise mcp_control.ControlError("simulated menu lookup failure inside daemon thread")
            mcp_control._find_menu_items = _boom_find
            collapsed_calls: list[tuple] = []
            mcp_control._collapse_leftover_menus = lambda pid, hwnd=None: collapsed_calls.append((pid, hwnd))
            with _ctx.redirect_stderr(err_buf):
                r = mcp_control.menu_command_op(["FakeTop", "FakeLeaf"], window_hwnd=999999, async_dispatch=True)
                deadline = _time.time() + 3.0
                while mcp_control._ASYNC_MENU_LOCK.locked() and _time.time() < deadline:
                    _time.sleep(0.05)
            if not r.get("async"):
                failures.append("control.py: async menu_command_op did not return async marker")
            if mcp_control._ASYNC_MENU_LOCK.locked():
                failures.append("control.py: _run_menu did not release _ASYNC_MENU_LOCK after thread failure")
            if not collapsed_calls:
                failures.append("control.py: failed daemon menu sequence did not invoke _collapse_leftover_menus")
            if "Traceback" not in err_buf.getvalue():
                failures.append("control.py: failed daemon menu sequence did not log a traceback to stderr")
        finally:
            mcp_control.select_window = orig_select
            mcp_control._find_menu_items = orig_find_items
            mcp_control._collapse_leftover_menus = orig_collapse

    # Positive root-AutomationId map checked against INDEPENDENT literal expectations
    # (not self-referentially against the constant itself), plus AST checks on ordering.
    EXPECTED_ROOTS_LITERAL = {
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
    if getattr(actions, "_LIBRARY_EDITOR_ROOT_IDS", None) != EXPECTED_ROOTS_LITERAL:
        failures.append(f"actions.py: _LIBRARY_EDITOR_ROOT_IDS differs from verified literal map: {getattr(actions, '_LIBRARY_EDITOR_ROOT_IDS', None)}")
    if set(getattr(actions, "_LIBRARY_MENU_ITEMS", {})) != set(EXPECTED_ROOTS_LITERAL):
        failures.append("actions.py: _LIBRARY_MENU_ITEMS keys do not match the 15 verified editor kinds")

    def _call_func_name(node: ast.AST) -> str:
        if isinstance(node, ast.Name):
            return node.id
        if isinstance(node, ast.Attribute):
            return node.attr
        return ""

    def _direct_nodes(fn: ast.AST) -> list[ast.AST]:
        found: list[ast.AST] = []

        class V(ast.NodeVisitor):
            def visit_FunctionDef(self, node):
                if node is fn:
                    for st in node.body:
                        self.visit(st)

            def visit_AsyncFunctionDef(self, node):
                self.visit_FunctionDef(node)

            def visit_Lambda(self, node):
                pass

            def generic_visit(self, node):
                found.append(node)
                super().generic_visit(node)

        V().visit(fn)
        return found

    olib_node = None
    for node in ast.parse((APP / "actions.py").read_text(encoding="utf-8")).body:
        if isinstance(node, ast.FunctionDef) and node.name == "open_library_editor":
            olib_node = node
            break
    if olib_node is None:
        failures.append("actions.py: open_library_editor not found in AST")
    else:
        dn = _direct_nodes(olib_node)
        hwnd_assigns = [
            n.lineno for n in dn
            if isinstance(n, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "before_hwnds" for t in n.targets)
        ]
        menu_calls = [n for n in dn if isinstance(n, ast.Call) and _call_func_name(n.func) == "menu_command"]
        if not hwnd_assigns or not menu_calls or min(hwnd_assigns) >= min(c.lineno for c in menu_calls):
            failures.append("actions.py: open_library_editor must assign before_hwnds BEFORE menu_command in the function body")
        if not menu_calls or not any(
            k.arg == "async_dispatch" and isinstance(k.value, ast.Constant) and k.value.value is True
            for k in menu_calls[0].keywords
        ):
            failures.append("actions.py: open_library_editor must call menu_command(..., async_dispatch=True) so modal ShowDialog cannot stall the worker")
        if not any(
            isinstance(n, ast.Compare) and any(isinstance(op, ast.Eq) for op in n.ops)
            and any(isinstance(x, ast.Name) and x.id == "expected_root_id" for x in ([n.left] + list(n.comparators)))
            for n in dn
        ):
            failures.append("actions.py: open_library_editor must adopt a candidate only when root AutomationId equals expected_root_id")
        nonblocking_posts = [
            c for c in dn
            if isinstance(c, ast.Call) and _call_func_name(c.func) == "wreq"
            and any(k.arg == "non_blocking" and isinstance(k.value, ast.Constant) and k.value.value is True for k in c.keywords)
        ]
        if not nonblocking_posts:
            failures.append("actions.py: open_library_editor must close via close_window(..., non_blocking=True) so Save? prompts cannot block the worker")


    # The permanent-delete confirmation is matched exactly on the message so an
    # unrelated Warning/Notice is never answered on an irreversible delete.
    if not hasattr(actions, "_is_expected_confirmation"):
        failures.append("actions.py: _is_expected_confirmation is missing; permanent delete would answer any Warning")
    else:
        # Observed dialog text on 15.0.7.0 (regression-20261224-104502-15472 action_required payload).
        expected = "Permanently delete selected jobs?"
        if getattr(actions, "_PERMANENT_DELETE_CONFIRM", None) != expected:
            failures.append("actions.py: _PERMANENT_DELETE_CONFIRM must be the observed 'Permanently delete selected jobs?'")
        for msg, want in ((expected, True), ("  Permanently   delete selected jobs?  ", True),
                          ("Permanently delete MCP Trash Test?", False), (None, False), ("", False),
                          ("Warning: could not permanently delete selected jobs?", False)):
            got = actions._is_expected_confirmation(msg, expected)
            if got is not want:
                failures.append(f"actions.py: _is_expected_confirmation({msg!r}) returned {got}, expected {want}")

    # open_library_editor positive root-AutomationId selection, non-blocking close and
    # prompt reporting - stateful mock where hwnd -> window + control tree.
    EDITOR_TITLE = "Missing Material Replacements"  # runtime Title of replacement_rules (b3 ctor)
    EDITOR_ROOT = actions._LIBRARY_EDITOR_ROOT_IDS["replacement_rules"]

    def win(hwnd: int, title: str, root_aid: str) -> dict:
        return {"hwnd": hwnd, "title": title, "root_aid": root_aid, "class": "HwndWrapper", "process": "Mozaik.exe"}

    editor = win(100, EDITOR_TITLE, EDITOR_ROOT)

    state = {"windows": [], "menu_add": [], "dirty": False, "next_hwnd": 500, "fail_probes": 0, "menu_raises": False}
    closed_posts: list[int] = []
    invoked_automation_ids: list[str] = []
    node_automation: dict[str, str] = {}
    orig = {name: getattr(actions, name) for name in
            ("windows", "other_windows", "find_elements", "menu_command", "_require_main", "get_tree", "invoke", "wreq")}
    real_time, real_sleep = actions.time.time, actions.time.sleep

    def _register_nodes(hwnd: int, root_aid: str) -> list[dict]:
        nodes = [{"id": f"root-{hwnd}", "automation_id": root_aid, "control_type": "Window", "name": ""}]
        node_automation[f"root-{hwnd}"] = root_aid
        if root_aid != "MyMessageBoxDialog":
            nodes.append({"id": f"ok-{hwnd}", "automation_id": "OK_Button", "control_type": "Button", "name": "OK", "enabled": True})
            node_automation[f"ok-{hwnd}"] = "OK_Button"
        else:
            nodes.append({"id": f"mtb-{hwnd}", "automation_id": "MessageTextBox", "control_type": "Edit", "name": ""})
            nodes.append({"id": f"yes-{hwnd}", "automation_id": "Yes_Button", "control_type": "Button", "name": "Yes"})
            node_automation[f"mtb-{hwnd}"] = "MessageTextBox"
            node_automation[f"yes-{hwnd}"] = "Yes_Button"
        return nodes

    def fake_wreq(_s, method, timeout=15, **params):
        if method == "list_windows":
            if state.get("fail_list_windows_count", 0) > 0:
                state["fail_list_windows_count"] -= 1
                raise RuntimeError("simulated pre-menu list_windows transient failure")
            if state.get("fail_list_windows"):
                raise RuntimeError("simulated list_windows failure")
            if state.get("fail_list_after_close") and closed_posts:
                raise RuntimeError("simulated post-close list_windows timeout")
            return {"windows": list(state["windows"])}
        if method == "get_tree":
            h = int(params.get("window_hwnd"))
            wobj = next((w for w in state["windows"] if w["hwnd"] == h), None)
            if wobj is None:
                raise RuntimeError("simulated RpcError: window gone")
            if params.get("max_depth") == 0:
                if state["fail_probes"] > 0:
                    state["fail_probes"] -= 1
                    raise RuntimeError("simulated RpcError(worker_timeout): probe timed out")
                return {"nodes": [{"id": f"root-{h}", "automation_id": wobj["root_aid"], "control_type": "Window", "name": wobj["title"]}]}
            return {"nodes": _register_nodes(h, wobj["root_aid"])}
        if method == "close_window":
            if not params.get("non_blocking"):
                failures.append("actions.py: open_library_editor used BLOCKING close_window (worker hangs on Save?)")
            h = int(params.get("window_hwnd"))
            closed_posts.append(h)
            if state["dirty"] and h == 100:
                state["next_hwnd"] += 1
                sp = win(state["next_hwnd"], "Save?", "MyMessageBoxDialog")
                if not any(w["title"] == "Save?" and w["root_aid"] == "MyMessageBoxDialog" for w in state["windows"]):
                    state["windows"].append(sp)
            else:
                state["windows"] = [w for w in state["windows"] if w["hwnd"] != h]
            return {"ok": True}
        return {}

    menu_kwargs_seen: list[dict] = []

    def fake_menu(_s, path, **kw):
        menu_kwargs_seen.append(dict(kw))
        state["windows"] = list(state["windows"]) + [w for w in state["menu_add"] if w not in state["windows"]] + [editor]
        return {"ok": True}

    def fake_invoke(_s, node_id, **kw):
        invoked_automation_ids.append(node_automation.get(node_id, node_id))
        return {}

    try:
        actions.windows = lambda _s: list(state["windows"])
        actions.other_windows = lambda _s, **kw: list(state["windows"])
        actions.menu_command = fake_menu
        actions._require_main = lambda _s: {"hwnd": 1}
        actions.get_tree = lambda _s, window_hwnd="", **kw: fake_wreq(_s, "get_tree", window_hwnd=window_hwnd, **kw)
        actions.wreq = fake_wreq
        actions.invoke = fake_invoke
        actions.find_elements = lambda _s, **kw: []
        menu_kwargs_seen.clear()
        state["windows"] = []
        state["menu_add"] = []
        state["dirty"] = False
        actions.open_library_editor(types.SimpleNamespace(mode="visible"), "replacement_rules", close=True)
        if not menu_kwargs_seen or menu_kwargs_seen[0].get("async_dispatch") is not True or not menu_kwargs_seen[0].get("window_hwnd"):
            failures.append(f"actions.py: open_library_editor must call menu_command with window_hwnd and async_dispatch=True, got {menu_kwargs_seen}")

        # A. Non-editor NEW windows without MessageTextBox (chooser, progress) must NEVER
        #    be adopted or closed - only the window with the matching root AutomationId.
        for decoy_title in ("Select Operation", "Initializing MultiPrint", "Some Tool Palette"):
            decoy = win(400, decoy_title, "MyChoiceDialog")
            state["windows"] = []
            state["menu_add"] = [decoy]
            state["dirty"] = False
            state["fail_probes"] = 0
            closed_posts.clear()
            res = actions.open_library_editor(types.SimpleNamespace(mode="visible"), "replacement_rules", close=True)
            if res.get("windowTitle") != EDITOR_TITLE or 400 in closed_posts:
                failures.append(f"actions.py: open_library_editor adopted or closed non-editor window {decoy_title!r}: res={res}, closed={closed_posts}")

        # B. Pre-existing prompt with unknown title is never adopted/closed, under both close flags.
        pre_prompt = win(600, "Unlisted Pre-existing Prompt 999", "MyMessageBoxDialog")
        for cf in (False, True):
            state["windows"] = [pre_prompt]
            state["menu_add"] = []
            state["dirty"] = False
            closed_posts.clear()
            res = actions.open_library_editor(types.SimpleNamespace(mode="visible"), "replacement_rules", close=cf)
            if res.get("windowTitle") != EDITOR_TITLE or 600 in closed_posts:
                failures.append(f"actions.py: open_library_editor mishandled pre-existing prompt (close={cf}): res={res}, closed={closed_posts}")

        # C. Dirty editor with close=True: non-blocking close reports savePromptLeft, no prompt buttons invoked.
        state["windows"] = []
        state["menu_add"] = []
        state["dirty"] = True
        closed_posts.clear()
        invoked_automation_ids.clear()
        res = actions.open_library_editor(types.SimpleNamespace(mode="visible"), "replacement_rules", close=True)
        if res.get("closed") is not False or res.get("savePromptLeft") is not True or res.get("editorStillOpen") is not True:
            failures.append(f"actions.py: dirty-editor close result wrong: {res}")
        if any(aid in ("Yes_Button", "No_Button", "OK_Button") for aid in invoked_automation_ids):
            failures.append(f"actions.py: open_library_editor invoked a prompt button: {invoked_automation_ids}")

        # D. A PRE-EXISTING unrelated "Save" window must NOT cause a false savePromptLeft.
        pre_save = win(700, "Save", "MyOtherDialog")
        state["windows"] = [pre_save]
        state["dirty"] = False
        closed_posts.clear()
        res = actions.open_library_editor(types.SimpleNamespace(mode="visible"), "replacement_rules", close=True)
        if res.get("closed") is not True or res.get("savePromptLeft"):
            failures.append(f"actions.py: pre-existing unrelated Save caused false savePromptLeft: {res}")
        if 700 in closed_posts:
            failures.append("actions.py: open_library_editor closed a pre-existing Save window")

        # E. Editor never opens because a NEW blocking prompt appears: code='action_required'.
        notice = win(800, "Notice", "MyMessageBoxDialog")
        state["windows"] = []
        state["dirty"] = False
        closed_posts.clear()
        clock = {"t": 1000.0}
        actions.menu_command = lambda _s, path, **kw: (state.__setitem__("windows", [notice]), {"ok": True})[1]
        actions.time.sleep = lambda _s: clock.__setitem__("t", clock["t"] + 1.0)
        actions.time.time = lambda: clock["t"]
        try:
            actions.open_library_editor(types.SimpleNamespace(mode="visible"), "materials", close=True)
            failures.append("actions.py: open_library_editor succeeded when editor never opened (prompt only)")
        except actions.AppError as ex:
            if ex.code != "action_required":
                failures.append(f"actions.py: blocking prompt gave code {ex.code!r}, expected 'action_required'")
        if 800 in closed_posts:
            failures.append("actions.py: open_library_editor closed the blocking prompt on failure")
        actions.time.time, actions.time.sleep = real_time, real_sleep

        # F. Transient probe failure on candidates must NOT abort the whole tool.
        state["windows"] = []
        state["menu_add"] = []
        state["dirty"] = False
        state["fail_probes"] = 1
        actions.menu_command = fake_menu
        res = actions.open_library_editor(types.SimpleNamespace(mode="visible"), "replacement_rules", close=True)
        if res.get("closed") is not True or res.get("windowTitle") != EDITOR_TITLE:
            failures.append(f"actions.py: open_library_editor failed after a transient probe error: {res}")

        # G. If list_windows FAILS during close polling, do NOT report closed=True.
        state["windows"] = []
        state["menu_add"] = []
        state["dirty"] = False
        state["fail_list_windows"] = False
        closed_posts.clear()  # so failure only triggers AFTER this test's close_window call
        state["fail_list_after_close"] = True
        clock = {"t": 2000.0}
        actions.time.time = lambda: clock["t"]
        actions.time.sleep = lambda _s: clock.__setitem__("t", clock["t"] + 1.0)
        try:
            res = actions.open_library_editor(types.SimpleNamespace(mode="visible"), "replacement_rules", close=True)
            if res.get("closed") is not False or not res.get("closeCheckError"):
                failures.append(f"actions.py: open_library_editor reported closed=True when post-close list_windows failed: {res}")
        finally:
            actions.time.time, actions.time.sleep = real_time, real_sleep
            state["fail_list_after_close"] = False
            state["fail_list_windows"] = False

        # H. Pre-menu snapshot transient failure (first 3 list_windows calls fail, then
        #    recovery) must fail CLOSED (raise window_snapshot_failed). If a broken impl
        #    fell back to before_hwnds=set() and proceeded, post-menu list_windows now
        #    SUCCEEDS so the broken impl really reaches adoption and close of window 100.
        pre_existing_editor = win(100, EDITOR_TITLE, EDITOR_ROOT)
        state["windows"] = [pre_existing_editor]
        state["menu_add"] = []
        state["fail_list_windows_count"] = getattr(actions, "_SNAPSHOT_ATTEMPTS", 3)
        state["dirty"] = False
        actions.menu_command = fake_menu  # explicit, not dependent on scenario F order
        closed_posts.clear()
        try:
            try:
                actions.open_library_editor(types.SimpleNamespace(mode="visible"), "replacement_rules", close=True)
                failures.append("actions.py: open_library_editor proceeded despite failing pre-menu snapshot (fail-open)")
            except actions.AppError as ex:
                if ex.code != "window_snapshot_failed":
                    failures.append(f"actions.py: snapshot failure raised wrong code {ex.code!r}")
            except Exception as ex:
                failures.append(f"actions.py: snapshot failure raised non-AppError {type(ex).__name__}: {ex}")
            if 100 in closed_posts:
                failures.append("actions.py: open_library_editor closed a pre-existing editor after snapshot failure")
        finally:
            state["fail_list_windows_count"] = 0
            state["fail_list_windows"] = False
    finally:
        actions.time.time, actions.time.sleep = real_time, real_sleep
        for name, value in orig.items():
            setattr(actions, name, value)
    return failures


def main() -> int:
    failures: list[str] = []
    for path in sorted(APP.glob("*.py")):
        names = code_names(path)
        for name in sorted(names & FORBIDDEN_CODE_NAMES):
            failures.append(f"{path.name}: forbidden code identifier {name!r}")
    worker = (APP / "worker.py").read_text(encoding="utf-8")
    m = re.search(r"^_KnownInfoTitles\s*=\s*(\{[^\n]*\})", worker, re.M)
    if not m:
        failures.append("worker.py: _KnownInfoTitles definition not found")
    elif "Warning" in m.group(1):
        failures.append("worker.py: Warning is auto-confirmed during close_app")
    server = (APP / "server_impl.py").read_text(encoding="utf-8")
    m = re.search(r"def ui_menu\(.*?\n(?:.*?\n){0,12}?    return (actions\.[^\n]+)", server, re.S)
    if not m or not m.group(1).startswith("actions.menu_command("):
        failures.append("server_impl.py: ui_menu must go through actions.menu_command for visible-session guard")
    actions = (APP / "actions.py").read_text(encoding="utf-8")
    if re.search(r"len\(boxes\)\s*==\s*1", actions):
        failures.append("actions.py: admin_center must not fall back to a single-checkbox heuristic")
    actions_tree = ast.parse(actions)

    def top_fn(name: str) -> ast.FunctionDef | None:
        for n in actions_tree.body:
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == name:
                return n
        return None

    def called_names(fn: ast.AST) -> set[str]:
        # Walk ONLY statements of this function (do not descend into nested defs/lambdas,
        # so a dead closure cannot satisfy or violate a top-level requirement).
        out: set[str] = set()

        class V(ast.NodeVisitor):
            def visit_FunctionDef(self, node):
                if node is fn:
                    for st in node.body:
                        self.visit(st)
                # nested function body is not this function's own code

            def visit_AsyncFunctionDef(self, node):
                self.visit_FunctionDef(node)

            def visit_Lambda(self, node):
                pass

        V().visit(fn)
        # Resolve simple local aliases like `h = handle_auto_prompts; h(session)`
        aliases: dict[str, str] = {}
        for n in ast.walk(fn):
            if isinstance(n, ast.FunctionDef) or isinstance(n, ast.AsyncFunctionDef) or isinstance(n, ast.Lambda):
                if n is not fn:
                    continue
            if isinstance(n, ast.Assign) and len(n.targets) == 1 and isinstance(n.targets[0], ast.Name):
                f = n.value
                src = f.id if isinstance(f, ast.Name) else (f.attr if isinstance(f, ast.Attribute) else None)
                if src:
                    aliases[n.targets[0].id] = src
        # Re-walk direct calls resolving aliases
        calls_found: list[str] = []

        class V2(ast.NodeVisitor):
            def visit_FunctionDef(self, node):
                if node is fn:
                    for st in node.body:
                        self.visit(st)

            def visit_AsyncFunctionDef(self, node):
                self.visit_FunctionDef(node)

            def visit_Lambda(self, node):
                pass

            def visit_Call(self, node):
                f = node.func
                nm = f.id if isinstance(f, ast.Name) else (f.attr if isinstance(f, ast.Attribute) else None)
                if nm:
                    calls_found.append(aliases.get(nm, nm))
                self.generic_visit(node)

        V2().visit(fn)
        return set(calls_found)

    for fn_name in ("set_units", "admin_center"):
        fn_node = top_fn(fn_name)
        if fn_node is None:
            failures.append(f"actions.py: {fn_name} not found")
            continue
        names = called_names(fn_node)
        if "handle_auto_prompts" in names:
            failures.append(f"actions.py: {fn_name} must not auto-answer Save prompts via handle_auto_prompts")
        if "handle_info_prompts" not in names:
            failures.append(f"actions.py: {fn_name} must dismiss informational prompts only")
        if "other_windows" in names:
            failures.append(f"actions.py: {fn_name} must include untitled dialogs via _dialog_candidates")
        if "_dialog_candidates" not in names:
            failures.append(f"actions.py: {fn_name} must discover dialogs by control ID via _dialog_candidates")
    auto_node = top_fn("handle_auto_prompts")
    if auto_node is None or "_handle_info_prompts_once" not in called_names(auto_node):
        failures.append("actions.py: handle_auto_prompts must track handled info prompts independent of message text")
    radio_node = top_fn("_radio_selected")
    toggle_node = top_fn("_toggle_is_on")
    if radio_node is None or "_toggle_is_on" not in called_names(radio_node):
        failures.append("actions.py: _radio_selected must treat only UIA ToggleState 1 as selected")
    toggle_src = ast.get_source_segment(actions, toggle_node) if toggle_node is not None else ""
    if not toggle_src or "value == 1" not in toggle_src or "return None" not in toggle_src:
        failures.append("actions.py: _toggle_is_on must map ToggleState 1->True, 0->False, other->None")
    for m in re.finditer(r"bool\(\s*\w+(?:\[[\"']toggle_state[\"']\]|\.get\([\"']toggle_state[\"']\))", actions):
        line = actions.count("\n", 0, m.start()) + 1
        failures.append(f"actions.py:{line}: bool(toggle_state) treats Indeterminate(2) as checked; use _toggle_is_on")
    # Class-level rule: every visible-only tool must not auto-answer Save/Warning prompts.
    # Uses ast instead of regexes: function boundaries are exact (nested defs included),
    # string literals containing ")" cannot truncate a call, and handle_notices=False is
    # matched as an AST keyword rather than a text substring.
    tree = ast.parse(actions)

    def call_name(node: ast.AST) -> str | None:
        if isinstance(node, ast.Name):
            return node.id
        if isinstance(node, ast.Attribute):
            return node.attr
        return None

    for fn in (n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))):
        calls = [c for c in ast.walk(fn) if isinstance(c, ast.Call)]
        guarded = any(call_name(c.func) == "require_visible_for_menu" for c in calls)
        if not guarded or fn.name == "menu_command":
            continue
        for c in calls:
            name = call_name(c.func)
            if name in ("handle_auto_prompts",):
                failures.append(f"actions.py:{c.lineno}: visible-only {fn.name} must not call {name} (auto-answers Save/Warning)")
            elif name == "_drain_prompts":
                kw = next((k for k in c.keywords if k.arg == "info_only"), None)
                if not (kw is not None and isinstance(kw.value, ast.Constant) and kw.value.value is True):
                    failures.append(f"actions.py:{c.lineno}: visible-only {fn.name} calls _drain_prompts without info_only=True")
            elif name == "_wait_tree_ready":
                # _wait_tree_ready calls handle_auto_prompts on every loop regardless of
                # handle_warning, so it has no "safe" form for a visible-only tool.
                failures.append(f"actions.py:{c.lineno}: visible-only {fn.name} calls _wait_tree_ready, which always auto-answers Save prompts")
            elif name == "wait_for_window":
                # Only a literal `handle_notices=False` is accepted. A dynamic expression
                # such as `handle_notices=bool(0)` would also work at runtime, but it is
                # rejected conservatively: a safety check should not have to evaluate code.
                kw = next((k for k in c.keywords if k.arg == "handle_notices"), None)
                if not (kw is not None and isinstance(kw.value, ast.Constant) and kw.value.value is False):
                    failures.append(f"actions.py:{c.lineno}: visible-only {fn.name} calls wait_for_window without handle_notices=False (auto-answers Save/Warning)")
    # No tool may adopt a window as a dialog just because other_windows() listed it
    # first (AST-based: comments/strings never match; catches both `other_windows(s)[0]`
    # and `w = other_windows(s); x = w[0]`).
    def _ow_call_name(n: ast.AST) -> str:
        if isinstance(n, ast.Name):
            return n.id
        if isinstance(n, ast.Attribute):
            return n.attr
        return ""

    for fn_node in actions_tree.body:
        if not isinstance(fn_node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        ow_vars = set()
        for n in ast.walk(fn_node):
            if isinstance(n, ast.Assign):
                for t in n.targets:
                    if isinstance(t, ast.Name) and isinstance(n.value, ast.Call) and _ow_call_name(n.value.func) == "other_windows":
                        ow_vars.add(t.id)
        # Positional adoption = ASSIGNING an unconfirmed other_windows()[0] to a variable.
        # Passing unknown[0] to `raise action_required(session, unknown[0])` is allowed
        # (it surfaces an unknown prompt to the caller instead of acting on it).
        bad_subscripts: list[ast.Subscript] = []
        for n in ast.walk(fn_node):
            if isinstance(n, ast.Subscript) and isinstance(n.slice, ast.Constant) and n.slice.value == 0:
                val = n.value
                direct = isinstance(val, ast.Call) and _ow_call_name(val.func) == "other_windows"
                via_var = isinstance(val, ast.Name) and val.id in ow_vars
                if direct or via_var:
                    bad_subscripts.append(n)
        for assign in (st for st in ast.walk(fn_node) if isinstance(st, ast.Assign)):
            for sub in ast.walk(assign.value):
                if sub in bad_subscripts:
                    failures.append(f"actions.py:{assign.lineno}: adopting other_windows()[0] ({fn_node.name}) is positional; confirm the window by a control ID or root AutomationId")
    # "Warning" must only ever be answered by code that reads the message first
    # (either verifies it, or records it as part of a modelled flow the caller opted into).
    # Check `== "Warning"` inside the exact AST function body (never borrowing a message
    # read from a neighbouring function's text window).
    warned_in: dict[int, tuple[int, str]] = {}
    for fn_node in actions_tree.body:
        if not isinstance(fn_node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        seg = ast.get_source_segment(actions, fn_node) or ""
        for n in ast.walk(fn_node):
            if isinstance(n, ast.Compare) and any(isinstance(op, ast.Eq) for op in n.ops):
                operands = [n.left] + list(n.comparators)
                if any(isinstance(o, ast.Constant) and o.value == "Warning" for o in operands):
                    reads_message = ("MessageTextBox" in seg or "_capture_gcode_dialog_message(" in seg
                                     or "_is_expected_confirmation(" in seg)
                    if not reads_message:
                        warned_in[n.lineno] = (n.lineno, fn_node.name)
    for ln, (_n, fname) in sorted(warned_in.items()):
        failures.append(f"actions.py:{ln}: a Warning title in {fname} is answered without reading its message")
    failures.extend(behavior_failures())
    if failures:
        for f in failures:
            print("FAIL", f)
        return 1
    print("PASS safety contract: no foreground/injection APIs, no dormant foreground RPC, Warning not auto-confirmed, "
          "ui_menu guarded, Admin Center/Units use info-only prompts, untitled dialog discovery, "
          "no single-checkbox fallback, explicit toggle-state parsing, account_session menu mapping, "
          "and prompt/dialog behavior checks")
    return 0


if __name__ == "__main__":
    sys.exit(main())

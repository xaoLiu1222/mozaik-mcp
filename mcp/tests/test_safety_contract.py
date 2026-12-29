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

    # _MESSAGE_BOX_TITLES is a PREFILTER only; editor safety must NOT depend on covering
    # every caption in the application. An earlier version of this test scanned a partial
    # .cs subset with a regex and claimed "every caption is covered" - a false assurance
    # (binary IL has ~1,900 aw.b call sites, the .cs regex saw <30%, and still missed real
    # captions such as "Save"). What we assert instead:
    # 1. the prefilter holds the common captions (Notice, Warning, Error, Save...); and
    # 2. open_library_editor enforces the TWO structural rules that do not need a caption
    #    list at all: (a) pre-existing hwnds (present before the menu click) are skipped,
    #    and (b) a candidate exposing MessageTextBox is never adopted.
    titles = getattr(actions, "_MESSAGE_BOX_TITLES", None)
    if not titles:
        failures.append("actions.py: _MESSAGE_BOX_TITLES is missing")
    else:
        for required in ("Notice", "Warning", "Error", "Save", "Save?", "Save Changes?", "Confirm"):
            if required not in titles:
                failures.append(f"actions.py: _MESSAGE_BOX_TITLES prefilter is missing {required!r}")
        if not hasattr(actions, "_is_message_box_title") or not actions._is_message_box_title("  Notice  "):
            failures.append("actions.py: _is_message_box_title must strip and match prefilter captions")

    olib_node = None
    for node in ast.parse((APP / "actions.py").read_text(encoding="utf-8")).body:
        if isinstance(node, ast.FunctionDef) and node.name == "open_library_editor":
            olib_node = node
            break
    if olib_node is None:
        failures.append("actions.py: open_library_editor not found in AST")
    else:
        assigns_before = []
        saw_menu_call = False
        for stmt in olib_node.body:
            text = ast.dump(stmt)
            if not saw_menu_call and "'menu_command'" in text:
                saw_menu_call = True
            if not saw_menu_call:
                assigns_before.append(text)
        if not saw_menu_call or not any("'before_hwnds'" in a for a in assigns_before):
            failures.append("actions.py: open_library_editor must assign before_hwnds BEFORE menu_command so pre-existing prompts are never adopted")
        if not any(isinstance(c, ast.Call) and isinstance(c.func, ast.Name) and c.func.id == "find_elements"
                   and any(k.arg == "automation_id" and isinstance(k.value, ast.Constant) and k.value.value == "MessageTextBox" for k in c.keywords)
                   for c in ast.walk(olib_node)):
            failures.append("actions.py: open_library_editor must exclude candidates exposing MessageTextBox (structural message-box check, works for unknown captions)")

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

    # open_library_editor must recognise a library editor WITHOUT relying on a caption
    # allowlist/blocklist being complete, and must never adopt or close an unrelated
    # message box - under the DEFAULT close=True (where closing actually runs).
    # Message-box forms (av / messageboxdialog.baml) expose MessageTextBox; all 15 library
    # editor BAMLs verified from DLL resources lack it (observed 15/15).
    EDITOR_TITLE = "Replacements"  # BAML root Title of replacementrulesdialog (DialogText.Replacements)

    def win(hwnd: int, title: str) -> dict:
        return {"hwnd": hwnd, "title": title, "class": "HwndWrapper", "process": "Mozaik.exe"}

    editor = win(100, EDITOR_TITLE)  # no Cancel_Button on purpose (b3 has OK only in some modes)
    msg_boxes = {
        200: win(200, "Notice"),
        201: win(201, "Save Changes?"),
        202: win(202, "Save"),
        203: win(203, "Login Failed"),
        204: win(204, "Unlisted Dynamic Caption 42"),  # NOT in _MESSAGE_BOX_TITLES on purpose
    }
    save_prompt = win(300, "Save?")
    msg_hwnds = set(msg_boxes)

    state = {"windows": [], "menu_add": [], "dirty": False}
    closed: list[int] = []
    invoked: list[str] = []
    orig = {name: getattr(actions, name) for name in
            ("windows", "other_windows", "find_elements", "menu_command", "_require_main", "get_tree", "invoke", "wreq")}
    real_time, real_sleep = actions.time.time, actions.time.sleep

    def fake_find(_s, window_hwnd="", automation_id="", max_results=1, **kw):
        h = int(window_hwnd) if str(window_hwnd).isdigit() else 0
        if automation_id == "MessageTextBox":
            return [{"id": f"mtb-{h}"}] if h in msg_hwnds else []
        if automation_id == "OK_Button" and h == 100:
            return [{"id": "ok-100"}]
        if automation_id == "Cancel_Button":
            return []  # editor has no Cancel_Button -> exercises close_window path
        return []

    def fake_menu(_s, path, **kw):
        # Opening the editor appends it AFTER anything already on screen; menu_add simulates
        # prompts that appear asynchronously as a result of the click.
        state["windows"] = list(state["windows"]) + list(state["menu_add"]) + [editor]
        return {"ok": True}

    def fake_wreq(_s, method, timeout=15, **params):
        if method == "close_window":
            h = int(params.get("window_hwnd"))
            closed.append(h)
            if state["dirty"] and h == 100:
                state["windows"] = [w for w in state["windows"] if w["hwnd"] != h] + [save_prompt]
            else:
                state["windows"] = [w for w in state["windows"] if w["hwnd"] != h]
        return {}

    try:
        actions.windows = lambda _s: list(state["windows"])
        actions.other_windows = lambda _s, **kw: list(state["windows"])
        actions.find_elements = fake_find
        actions.menu_command = fake_menu
        actions._require_main = lambda _s: {"hwnd": 1}
        actions.get_tree = lambda _s, window_hwnd="", **kw: {"nodes": []}
        actions.wreq = fake_wreq
        actions.invoke = lambda _s, node_id, **kw: invoked.append(node_id)

        # 1. Pre-existing message boxes (even with captions NOT in _MESSAGE_BOX_TITLES):
        #    for every close flag, none may be adopted, none may be closed.
        for close_flag in (False, True):
            for hwnd in sorted(msg_hwnds):
                stray = msg_boxes[hwnd]
                state["windows"] = [stray]
                state["menu_add"] = []
                state["dirty"] = False
                closed.clear()
                invoked.clear()
                try:
                    res = actions.open_library_editor(types.SimpleNamespace(mode="visible"), "replacement_rules", close=close_flag)
                except actions.AppError as ex:
                    failures.append(f"actions.py: open_library_editor failed with pre-existing {stray['title']!r} ({ex.code}, close={close_flag})")
                    continue
                if res.get("windowTitle") != EDITOR_TITLE:
                    failures.append(f"actions.py: open_library_editor adopted {res.get('windowTitle')!r} instead of the editor (pre-existing, close={close_flag})")
                if hwnd in closed or any(f"{hwnd}" in c for c in invoked):
                    failures.append(f"actions.py: open_library_editor closed pre-existing message box {stray['title']!r} (close={close_flag})")
                if not any(w["hwnd"] == hwnd for w in state["windows"]):
                    failures.append(f"actions.py: pre-existing message box {stray['title']!r} disappeared from windows (close={close_flag})")

        # 2. NEW prompts that appear AFTER the click (hwnd not in before_hwnds), including
        #    captions NOT in _MESSAGE_BOX_TITLES: excluded by MessageTextBox, never closed.
        for hwnd in (202, 204):
            state["windows"] = []
            state["menu_add"] = [msg_boxes[hwnd]]  # appears before the editor in Z-order
            state["dirty"] = False
            closed.clear()
            try:
                res = actions.open_library_editor(types.SimpleNamespace(mode="visible"), "replacement_rules", close=True)
                if res.get("windowTitle") != EDITOR_TITLE:
                    failures.append(f"actions.py: open_library_editor adopted async {msg_boxes[hwnd]['title']!r} (MessageTextBox not excluded)")
                if hwnd in closed:
                    failures.append(f"actions.py: open_library_editor closed async message box {msg_boxes[hwnd]['title']!r}")
            except actions.AppError as ex:
                failures.append(f"actions.py: open_library_editor failed with async {msg_boxes[hwnd]['title']!r} present ({ex.code})")

        # 3. Dirty editor: close=True must leave Save? prompt untouched (savePromptLeft).
        state["windows"] = []
        state["menu_add"] = []
        state["dirty"] = True
        closed.clear()
        invoked.clear()
        res = actions.open_library_editor(types.SimpleNamespace(mode="visible"), "replacement_rules", close=True)
        if res.get("savePromptLeft") is not True or res.get("closed") is not False:
            failures.append(f"actions.py: open_library_editor dirty-editor result wrong: {res}")
        if any(n in ("yes", "no") for n in invoked):
            failures.append("actions.py: open_library_editor answered the Save? prompt")

        # 4. Clean editor: closed=True, no savePromptLeft.
        state["windows"] = []
        state["dirty"] = False
        res = actions.open_library_editor(types.SimpleNamespace(mode="visible"), "replacement_rules", close=True)
        if res.get("closed") is not True or res.get("savePromptLeft"):
            failures.append(f"actions.py: open_library_editor clean-editor result wrong: {res}")

        # 5. Only a pre-existing prompt, no editor opens: must fail library_dialog_missing
        #    (fast-forward clock so the 15s wait does not run for real) and leave the prompt.
        clock = {"t": 1000.0}
        state["windows"] = [msg_boxes[204]]
        state["menu_add"] = []
        state["dirty"] = False
        closed.clear()
        # menu_command adds only nothing (editor never opens): temporarily override fake_menu
        actions.menu_command = lambda _s, path, **kw: {"ok": True}
        actions.time.sleep = lambda _s: clock.__setitem__("t", clock["t"] + 1.0)
        actions.time.time = lambda: clock["t"]
        try:
            actions.open_library_editor(types.SimpleNamespace(mode="visible"), "materials", close=True)
            failures.append("actions.py: open_library_editor adopted an unknown pre-existing message box")
        except actions.AppError as ex:
            if ex.code != "library_dialog_missing":
                failures.append(f"actions.py: open_library_editor no-editor code {ex.code!r}")
        if 204 in closed:
            failures.append("actions.py: open_library_editor closed an unknown pre-existing message box on failure")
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
        out: set[str] = set()
        for c in ast.walk(fn):
            if isinstance(c, ast.Call):
                f = c.func
                if isinstance(f, ast.Name):
                    out.add(f.id)
                elif isinstance(f, ast.Attribute):
                    out.add(f.attr)
        return out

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
    # first: that is the "only checkbox in the window" heuristic in another shape, and
    # the tool then acts on (and closes) whatever window happened to be on top.
    for m in re.finditer(r"=\s*other_windows\([^)\n]*\)\s*\[\s*0\s*\]", actions):
        line = actions.count("\n", 0, m.start()) + 1
        failures.append(f"actions.py:{line}: adopting other_windows()[0] as a dialog is positional; confirm the window by a control ID")
    # "Warning" must only ever be answered by code that reads the message first
    # (either verifies it, or records it as part of a modelled flow the caller opted into).
    for m in re.finditer(r"==\s*[\"']Warning[\"']", actions):
        line = actions.count("\n", 0, m.start()) + 1
        window = actions[max(0, m.start() - 120):m.start() + 700]
        reads_message = ("MessageTextBox" in window or "_capture_gcode_dialog_message(" in window
                         or "_is_expected_confirmation(" in window)
        if not reads_message:
            failures.append(f"actions.py:{line}: a Warning title is answered without reading its message")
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

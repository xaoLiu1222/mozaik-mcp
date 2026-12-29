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

    # _MESSAGE_BOX_TITLES must match what the application actually shows. Two checks:
    # (1) always on, no decompiled sources needed: the set exists and holds the captions
    #     that matter most, including the Save prompt's own caption - a Save Changes? box
    #     on top of an editor must never be adopted as (and closed as) the editor;
    # (2) when the decompiled tree is present: every caption passed to aw.b( must be
    #     covered. A set that is merely "plausible" passes (1); only (2) catches a
    #     partial set, which is the regression that happened twice here.
    titles = getattr(actions, "_MESSAGE_BOX_TITLES", None)
    if not titles:
        failures.append("actions.py: _MESSAGE_BOX_TITLES is missing; open_library_editor cannot exclude message boxes")
    else:
        for required in ("Notice", "Warning", "Confirm", "Error", "Save?", "Save Changes?",
                         "Validation Failed", "Are You Sure?", "Save Job", "Delete Rows"):
            if required not in titles:
                failures.append(f"actions.py: _MESSAGE_BOX_TITLES is missing the caption {required!r}")
        if not hasattr(actions, "_is_message_box_title") or not actions._is_message_box_title("  Notice  "):
            failures.append("actions.py: _is_message_box_title must strip and match message-box captions")
        else:
            # The _Error box (84 call sites) renders as "Error" (resource alias); an
            # earlier note here wrongly recorded it as an unresolvable gap.
            if not actions._is_message_box_title("Error"):
                failures.append("actions.py: the _Error message box (renders as 'Error') must be excluded")

    resx_dir = ROOT / "analysis" / "decompiled" / "MozaikDataFull"
    decompiled = ROOT / "analysis" / "decompiled"
    if titles and resx_dir.is_dir() and decompiled.is_dir():
        # Keep the two resource classes separate: Save/Refresh/Done exist in BOTH with
        # different values (MessageBoxText.Save = "Save?" is a message-box caption,
        # DialogText.Save = "Save" is a window title). A flat dict silently merges them.
        by_class: dict[str, dict[str, str]] = {}
        for cls, resx_name in (("MessageBoxText", "MozaikData.MessageBoxText.resx"),
                               ("DialogText", "MozaikData.DialogText.resx")):
            resx = resx_dir / resx_name
            table: dict[str, str] = {}
            if resx.is_file():
                for m in re.finditer(r'<data name="([^"]+)"[^>]*>\s*<value>([^<]*)</value>', resx.read_text(encoding="utf-8")):
                    table[m.group(1)] = m.group(2)
            by_class[cls] = table
        values: set[str] = {v for table in by_class.values() for v in table.values()}
        if values:
            literals = {"Deleting Tool Path", "Existing Machine"}  # string literals passed straight to aw.b(
            unknown = sorted(t for t in titles if t not in values and t not in literals)
            if unknown:
                failures.append(f"actions.py: _MESSAGE_BOX_TITLES has captions that are not resource values or known literals: {unknown}")
            # Coverage: resolve every aw.b(caption, ...) call site and require it to be excluded.
            alias = {"_Error": "Error", "_Continue": "Continue"}  # accessors load these keys
            used: dict[tuple[str, str], int] = {}
            call_re = re.compile(r'aw\.b\(\s*(MessageBoxText\.(\w+)|DialogText\.(\w+)|"([^"]*)")')
            for path in decompiled.rglob("*.cs"):
                try:
                    text = path.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    continue
                for m in call_re.finditer(text):
                    if m.group(2):
                        used_key = ("MessageBoxText", m.group(2))
                    elif m.group(3):
                        used_key = ("DialogText", m.group(3))
                    else:
                        used_key = ("", f'"{m.group(4)}"')
                    used[used_key] = used.get(used_key, 0) + 1
            uncovered: list[str] = []
            for (cls, key), count in used.items():
                text = key.strip('"') if key.startswith('"') else by_class.get(cls, {}).get(key)
                if key in alias:
                    text = alias[key]
                if text is not None and text not in titles:
                    uncovered.append(f"{key}->{text} (x{count})")
            if uncovered:
                failures.append(
                    "actions.py: _MESSAGE_BOX_TITLES does not cover captions the application passes to aw.b( "
                    f"({len(uncovered)} missing): {sorted(uncovered)}")
        else:
            print("SKIP _MESSAGE_BOX_TITLES resx/call-site coverage check: decompiled sources not present")
    elif titles:
        # Expected in the public CI and in a fresh clone (analysis/ is not shipped);
        # say so instead of passing silently.
        print("SKIP _MESSAGE_BOX_TITLES resx/call-site coverage check: decompiled sources not present")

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

    # open_library_editor must pick the editor by a control it exposes (Cancel_Button),
    # not the first titled window; a Notice on top must never be adopted (and closed).
    # The editor is recognised by NOT being a message box, not by a button: at least
    # replacementrulesdialog.baml has no Cancel_Button, and most editors' BAML is not
    # in the tree, so any "has button X" rule would be a guess about 13 of 15 kinds.
    notice = {"hwnd": 11, "title": "Notice", "class": "HwndWrapper", "process": "Mozaik.exe"}
    editor = {"hwnd": 12, "title": "Replacement Rules", "class": "HwndWrapper", "process": "Mozaik.exe"}
    save_prompt = {"hwnd": 13, "title": "Save?", "class": "HwndWrapper", "process": "Mozaik.exe"}
    # The Save prompt's own caption (MessageBoxText.SaveChanges, u5.cs:9298) was missing
    # from the exclusion set until 2026-12-28; on top of an editor it was adopted as the
    # editor and closed. Driven first so a regression cannot hide behind the Notice case.
    save_changes = {"hwnd": 14, "title": "Save Changes?", "class": "HwndWrapper", "process": "Mozaik.exe"}
    err_box = {"hwnd": 15, "title": "Error", "class": "HwndWrapper", "process": "Mozaik.exe"}
    state = {"windows": [notice, editor]}
    closed: list[str] = []
    invoked: list[str] = []
    orig = {name: getattr(actions, name) for name in
            ("windows", "other_windows", "find_elements", "menu_command", "_require_main", "get_tree", "invoke", "wreq")}
    real_time, real_sleep = actions.time.time, actions.time.sleep
    try:
        actions.windows = lambda _s: list(state["windows"])
        actions.other_windows = lambda _s, **kw: list(state["windows"])
        # This editor exposes no Cancel_Button on purpose.
        actions.find_elements = lambda _s, window_hwnd="", automation_id="", max_results=1, **kw: (
            [{"id": "ok"}] if (automation_id == "OK_Button" and window_hwnd == "12") else [])
        actions.menu_command = lambda _s, path, **kw: {"ok": True}
        actions._require_main = lambda _s: {"hwnd": 1}
        actions.get_tree = lambda _s, window_hwnd="", **kw: {"nodes": []}

        def fake_wreq(_s, method, timeout=15, **params):
            if method == "close_window":
                closed.append(str(params.get("window_hwnd")))
                if str(params.get("window_hwnd")) == "12":
                    # Closing a dirty editor raises Save? and leaves the editor open.
                    state["windows"] = [notice, editor, save_prompt]
            return {}

        actions.wreq = fake_wreq
        actions.invoke = lambda _s, node_id, **kw: invoked.append(node_id)
        # Real non-Notice captions that used to slip through: neither may be adopted or closed.
        for stray, tag in ((save_changes, "Save Changes?"), (err_box, "_Error")):
            state["windows"] = [stray, editor]
            try:
                res = actions.open_library_editor(types.SimpleNamespace(mode="visible"), "replacement_rules", close=False)
                if res.get("windowTitle") != "Replacement Rules":
                    failures.append(f"actions.py: open_library_editor adopted a {tag} box as the editor")
            except actions.AppError as ex:
                failures.append(f"actions.py: open_library_editor rejected the editor when a {tag} box was on top ({ex.code})")
            if str(stray["hwnd"]) in closed:
                failures.append(f"actions.py: open_library_editor closed a {tag} box")
        closed.clear()
        state["windows"] = [notice, editor]
        try:
            res = actions.open_library_editor(types.SimpleNamespace(mode="visible"), "replacement_rules", close=True)
        except actions.AppError as ex:
            # An editor without Cancel_Button must still be found; failing here means the
            # selection rule guesses about a button most editors' BAML cannot confirm.
            failures.append(f"actions.py: open_library_editor rejected an editor with no Cancel_Button ({ex.code})")
            res = {}
        if res and res.get("windowTitle") != "Replacement Rules":
            failures.append(f"actions.py: open_library_editor adopted {res.get('windowTitle')!r}, expected the editor window")
        if "11" in closed or "11" in invoked:
            failures.append("actions.py: open_library_editor closed/invoked a Notice")
        if res and (not res.get("savePromptLeft") or res.get("closed") is not False):
            failures.append(f"actions.py: open_library_editor did not report a leftover Save? prompt: {res}")
        if invoked and any(n in ("yes", "no") for n in invoked):
            failures.append("actions.py: open_library_editor answered the Save? prompt")
        # Clean editor: closes and reports closed=True.
        state["windows"] = [editor]
        actions.wreq = lambda _s, method, timeout=15, **params: (closed.append(str(params.get("window_hwnd"))) if method == "close_window" else None) or (state.__setitem__("windows", []) if method == "close_window" else None) or {}
        try:
            res = actions.open_library_editor(types.SimpleNamespace(mode="visible"), "replacement_rules", close=True)
            if res.get("closed") is not True or res.get("savePromptLeft"):
                failures.append(f"actions.py: open_library_editor clean editor result wrong: {res}")
        except actions.AppError as ex:
            failures.append(f"actions.py: open_library_editor rejected a clean editor with no Cancel_Button ({ex.code})")
        # With only a Notice present the tool must fail with library_dialog_missing, not adopt it.
        # Fast-forward the clock so the 15s wait does not run for real.
        clock = {"t": 1000.0}
        state["windows"] = [notice]
        actions.time.sleep = lambda _s: clock.__setitem__("t", clock["t"] + 1.0)
        actions.time.time = lambda: clock["t"]
        try:
            actions.open_library_editor(types.SimpleNamespace(mode="visible"), "materials", close=True)
            failures.append("actions.py: open_library_editor adopted a Notice as the editor")
        except actions.AppError as ex:
            if ex.code != "library_dialog_missing":
                failures.append(f"actions.py: open_library_editor notice-only code {ex.code!r}")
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
    for fn in ("set_units", "admin_center"):
        m = re.search(rf"^def {fn}\(.*?(?=^def |\Z)", actions, re.M | re.S)
        if not m:
            failures.append(f"actions.py: {fn} not found")
            continue
        body = m.group(0)
        if "handle_auto_prompts(" in body:
            failures.append(f"actions.py: {fn} must not auto-answer Save prompts via handle_auto_prompts")
        if "handle_info_prompts(" not in body:
            failures.append(f"actions.py: {fn} must dismiss informational prompts only")
        if "other_windows(" in body:
            failures.append(f"actions.py: {fn} must include untitled dialogs via _dialog_candidates")
        if "_dialog_candidates(" not in body:
            failures.append(f"actions.py: {fn} must discover dialogs by control ID via _dialog_candidates")
    auto = re.search(r"^def handle_auto_prompts\(.*?(?=^def |\Z)", actions, re.M | re.S)
    if not auto or "_handle_info_prompts_once(" not in auto.group(0):
        failures.append("actions.py: handle_auto_prompts must track handled info prompts independent of message text")
    radio = re.search(r"^def _radio_selected\(.*?(?=^def |\Z)", actions, re.M | re.S)
    toggle = re.search(r"^def _toggle_is_on\(.*?(?=^def |\Z)", actions, re.M | re.S)
    if not radio or "_toggle_is_on(" not in radio.group(0):
        failures.append("actions.py: _radio_selected must treat only UIA ToggleState 1 as selected")
    if not toggle or "value == 1" not in toggle.group(0) or "return None" not in toggle.group(0):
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

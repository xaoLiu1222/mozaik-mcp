"""Static safety contract checks for the MCP implementation.

The operator requires no global pointer/keyboard injection and no foreground
activation. The worker RPC surface must not re-introduce those capabilities.
"""

from __future__ import annotations

import io
import re
import sys
import tokenize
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
    if not radio or "toggle == 1" not in radio.group(0):
        failures.append("actions.py: _radio_selected must treat only UIA ToggleState 1 as selected")
    if failures:
        for f in failures:
            print("FAIL", f)
        return 1
    print("PASS safety contract: no foreground/injection APIs, no dormant foreground RPC, Warning not auto-confirmed, "
          "ui_menu guarded, Admin Center/Units use info-only prompts, untitled dialog discovery, "
          "no single-checkbox fallback, and explicit toggle-state parsing")
    return 0


if __name__ == "__main__":
    sys.exit(main())

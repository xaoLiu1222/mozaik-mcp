"""Unit checks for restart_owned_app's single startup-timeout recovery."""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "mcp"))
from mozaik_app import actions  # noqa: E402
from mozaik_app.contracts import AppError  # noqa: E402


def run_case(windows, launcher, fail_times=1):
    calls = {"close": 0, "launch": 0, "wait": 0}

    def close(session, wait_sec=30.0):
        calls["close"] += 1

    def launch(session, online=None):
        calls["launch"] += 1
        return {"launcherPid": 100 + calls["launch"]}

    def wait(session, timeout=180.0):
        calls["wait"] += 1
        if calls["wait"] <= fail_times:
            raise AppError("startup_timeout", "simulated", {"windows": windows, "launcher": launcher})
        return {"title": "Mozaik Enterprise"}

    orig = (actions.close_worker_app, actions.launch_worker_app, actions.wait_for_main)
    actions.close_worker_app, actions.launch_worker_app, actions.wait_for_main = close, launch, wait
    try:
        session = SimpleNamespace(attached=False, online=False)
        try:
            result = actions.restart_owned_app(session)
            return "OK", calls, bool(result.get("recovered"))
        except AppError as ex:
            return "ERR", ex.code, calls
    finally:
        actions.close_worker_app, actions.launch_worker_app, actions.wait_for_main = orig


def main() -> int:
    untitled = [{"process": "mozaik.exe", "title": "", "class": "HwndWrapper", "pid": 123}]
    cases = [
        ("untitled timeout then success", (untitled, {"running": True}), ("OK", {"close": 2, "launch": 2, "wait": 2}, True)),
        ("no window, launcher running", ([], {"running": True}), ("ERR", "startup_timeout", {"close": 1, "launch": 1, "wait": 1})),
        ("no window, launcher exited", ([], {"running": False}), ("OK", {"close": 2, "launch": 2, "wait": 2}, True)),
    ]
    failed = 0
    for name, args, expected in cases:
        got = run_case(*args)
        ok = got == expected
        print(("PASS" if ok else "FAIL"), name, got)
        failed += 0 if ok else 1
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())

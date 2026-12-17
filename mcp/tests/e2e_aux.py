"""Auxiliary domain checks: settings, render history, Room Viewer render controls."""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from mcp_test_client import McpTestClient, tool_result  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
SERVER = ROOT / "mcp" / "server.py"
LOGDIR = ROOT / "mcp" / "tests" / "logs"
LOGDIR.mkdir(parents=True, exist_ok=True)


def main() -> int:
    env = {"MOZAIK_MCP_DESKTOP_NAME": os.environ.get("MOZAIK_MCP_DESKTOP_NAME", "MozaikAuxE2E"), "MOZAIK_MCP_DISABLE_AUDIT": "0"}
    for key in ("MOZAIK_MCP_PACKAGE_DIR", "MOZAIK_MCP_APP_DIR", "MOZAIK_MCP_RUNTIME_ROOT", "MOZAIK_MCP_LAUNCHER_SCRIPT"):
        if os.environ.get(key):
            env[key] = os.environ[key]
    exe = os.environ.get("MOZAIK_MCP_EXE")
    client = McpTestClient(None, command=[exe], env=env, stderr_log=LOGDIR / "aux-e2e-stderr.log") if exe else McpTestClient(SERVER, env=env, stderr_log=LOGDIR / "aux-e2e-stderr.log")
    session_id = None
    ok = False
    try:
        err, data, text = tool_result(client.tool("start_session", {"mode": "hidden", "online": False, "startup_timeout_sec": 240}, timeout=300))
        print("START", err, data.get("sessionId") if isinstance(data, dict) else text[:300])
        if err:
            raise RuntimeError(f"start_session failed: {text}")
        session_id = data["sessionId"]
        err, data, text = tool_result(client.tool("open_job", {"session_id": session_id, "job_id": "Sample Kitchen"}, timeout=120))
        print("OPEN", err, data)
        if err:
            raise RuntimeError(f"open_job failed: {text}")

        err, data, text = tool_result(client.tool("get_settings", {"session_id": session_id}))
        print("SETTINGS", err, len(data.get("files", [])), [f["name"] for f in data.get("files", [])])
        if err or not data.get("files"):
            raise RuntimeError(f"get_settings failed: {text}")

        err, data, text = tool_result(client.tool("render_history", {"session_id": session_id}))
        print("RENDER_HISTORY", err, len(data.get("batches", [])), (data.get("batches") or [{}])[0].get("timestamp"))
        if err:
            raise RuntimeError(f"render_history failed: {text}")

        err, data, text = tool_result(client.tool("render_options", {"session_id": session_id}, timeout=120))
        print("RENDER_OPTIONS", err, data.get("renderTabSelected") if isinstance(data, dict) else text[:300])
        if not err:
            print("RENDER_BUTTONS", data.get("renderButtons"))
            print("RENDER_TOGGLES", data.get("toggles"))
            print("RENDER_AMOUNT_CONTROLS", len(data.get("interestingControls", [])))
        else:
            print("RENDER_OPTIONS_ERROR", text[:1500])
            raise RuntimeError("render_options failed")

        err, data, text = tool_result(client.tool("close_session", {"session_id": session_id}, timeout=120))
        print("CLOSE", err, data.get("closed") if isinstance(data, dict) else text[:300])
        if err:
            raise RuntimeError(f"close_session failed: {text}")
        session_id = None
        ok = True
    except Exception as ex:
        print("AUX_E2E_ERROR", type(ex).__name__, ex)
    finally:
        if session_id:
            try:
                c_r, c_d, c_t = tool_result(client.tool("close_session", {"session_id": session_id}, timeout=90))
                print("CLEANUP_CLOSE", c_r, c_d.get("closed") if isinstance(c_d, dict) else c_d)
            except Exception as ex:
                print("CLEANUP_CLOSE_ERROR", ex)
        client.close()
    print("RESULT", "PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())

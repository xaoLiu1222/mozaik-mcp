"""Save current Room Viewer view via Save Current View."""

from __future__ import annotations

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
    env = {"MOZAIK_MCP_DESKTOP_NAME": os.environ.get("MOZAIK_MCP_DESKTOP_NAME", "MozaikSavedViewE2E"), "MOZAIK_MCP_DISABLE_AUDIT": "0"}
    for key in ("MOZAIK_MCP_PACKAGE_DIR", "MOZAIK_MCP_APP_DIR", "MOZAIK_MCP_RUNTIME_ROOT", "MOZAIK_MCP_LAUNCHER_SCRIPT"):
        if os.environ.get(key):
            env[key] = os.environ[key]
    exe = os.environ.get("MOZAIK_MCP_EXE")
    client = McpTestClient(None, command=[exe], env=env, stderr_log=LOGDIR / "saved-view-e2e-stderr.log") if exe else McpTestClient(SERVER, env=env, stderr_log=LOGDIR / "saved-view-e2e-stderr.log")
    session_id = None
    ok = False
    view_name = f"MCP Saved View {int(time.time())}"
    try:
        tools = [t["name"] for t in client._request("tools/list", {}, timeout=30)["result"]["tools"]]
        print("TOOLS", len(tools), "save_current_view" in tools)
        err, data, text = tool_result(client.tool("start_session", {"mode": "hidden", "online": False, "startup_timeout_sec": 240}, timeout=300))
        print("START", err, data.get("sessionId") if isinstance(data, dict) else text[:300])
        if err:
            raise RuntimeError(f"start_session failed: {text}")
        session_id = data["sessionId"]
        err, data, text = tool_result(client.tool("open_job", {"session_id": session_id, "job_id": "Sample Kitchen"}, timeout=120))
        print("OPEN", err, data)
        if err:
            raise RuntimeError(f"open_job failed: {text}")

        err, before, text = tool_result(client.tool("get_saved_views", {"session_id": session_id, "job_id": "Sample Kitchen", "room": "Room 1"}))
        print("VIEWS_BEFORE", err, before.get("total"))
        if err:
            raise RuntimeError(f"get_saved_views failed: {text[:800]}")

        err, data, text = tool_result(client.tool("save_current_view", {"session_id": session_id, "name": view_name, "room": "Room 1", "save": True}, timeout=300))
        print("SAVE_VIEW", err, data if isinstance(data, dict) else text[:900])
        if err or not data.get("created") or not data.get("persisted"):
            raise RuntimeError(f"save_current_view failed: {text[:1800]}")

        err, after, text = tool_result(client.tool("get_saved_views", {"session_id": session_id, "job_id": "Sample Kitchen", "room": "Room 1"}))
        names = [v.get("name") for v in after.get("views", [])]
        print("VIEWS_AFTER", err, after.get("total"), view_name in names)
        if err or view_name not in names:
            raise RuntimeError(f"saved view missing from SavedViews.xml: {text[:1000]}")

        err, data, text = tool_result(client.tool("close_session", {"session_id": session_id}, timeout=120))
        print("CLOSE", err, data.get("closed") if isinstance(data, dict) else text[:300])
        if err:
            raise RuntimeError(f"close_session failed: {text}")
        session_id = None
        ok = True
    except Exception as ex:
        print("SAVED_VIEW_E2E_ERROR", type(ex).__name__, ex)
    finally:
        if session_id:
            try:
                c_r, c_d, c_t = tool_result(client.tool("close_session", {"session_id": session_id}, timeout=90))
                print("CLEANUP_CLOSE", c_r, c_d.get("closed") if isinstance(c_d, dict) else c_d)
            except Exception as ex:
                print("CLEANUP_CLOSE_ERROR", ex)
        client.close()
    print("RESULT", "PASS" if ok else "FAIL")
    print("VIEW_NAME", view_name)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())

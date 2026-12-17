"""Autobuild Tops / Automatic Molding design checks."""

from __future__ import annotations

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from mcp_test_client import McpTestClient, tool_result  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
SERVER = ROOT / "mcp" / "server.py"
LOGDIR = ROOT / "mcp" / "tests" / "logs"
LOGDIR.mkdir(parents=True, exist_ok=True)


def main() -> int:
    env = {"MOZAIK_MCP_DESKTOP_NAME": os.environ.get("MOZAIK_MCP_DESKTOP_NAME", "MozaikDesignAutoE2E"), "MOZAIK_MCP_DISABLE_AUDIT": "0"}
    for key in ("MOZAIK_MCP_PACKAGE_DIR", "MOZAIK_MCP_APP_DIR", "MOZAIK_MCP_RUNTIME_ROOT", "MOZAIK_MCP_LAUNCHER_SCRIPT"):
        if os.environ.get(key):
            env[key] = os.environ[key]
    exe = os.environ.get("MOZAIK_MCP_EXE")
    client = McpTestClient(None, command=[exe], env=env, stderr_log=LOGDIR / "design-auto-e2e-stderr.log") if exe else McpTestClient(SERVER, env=env, stderr_log=LOGDIR / "design-auto-e2e-stderr.log")
    session_id = None
    ok = False
    try:
        tools = [t["name"] for t in client._request("tools/list", {}, timeout=30)["result"]["tools"]]
        print("TOOLS", len(tools), [n for n in ("autobuild_tops", "autobuild_molding") if n in tools])
        err, data, text = tool_result(client.tool("start_session", {"mode": "hidden", "online": False, "startup_timeout_sec": 240}, timeout=300))
        print("START", err, data.get("sessionId") if isinstance(data, dict) else text[:300])
        if err:
            raise RuntimeError(f"start_session failed: {text}")
        session_id = data["sessionId"]
        err, data, text = tool_result(client.tool("open_job", {"session_id": session_id, "job_id": "Sample Kitchen"}, timeout=120))
        print("OPEN", err, data)
        if err:
            raise RuntimeError(f"open_job failed: {text}")

        err, data, text = tool_result(client.tool("autobuild_tops", {"session_id": session_id, "room": "Room 1", "save": True}, timeout=300))
        print("AUTOBUILD_TOPS", err, data if isinstance(data, dict) else text[:700])
        if err or not data.get("persisted") or not data.get("countsAfter"):
            raise RuntimeError(f"autobuild_tops failed: {text[:1500]}")

        err, data, text = tool_result(client.tool("autobuild_molding", {"session_id": session_id, "room": "Room 1", "selections": {"baseboards": True}, "save": True}, timeout=300))
        print("AUTOBUILD_MOLDING", err, data if isinstance(data, dict) else text[:900])
        if err or not data.get("persisted") or not (data.get("selections") or {}).get("AMBase_CheckBox"):
            raise RuntimeError(f"autobuild_molding failed: {text[:1800]}")

        err, rooms, text = tool_result(client.tool("get_rooms", {"session_id": session_id, "job_id": "Sample Kitchen"}))
        room = next((r for r in rooms.get("rooms", []) if r.get("name") == "Room 1"), None)
        print("ROOM1_COUNTS", room.get("counts") if room else None)
        if err or not room:
            raise RuntimeError(f"get_rooms failed: {text[:800]}")

        err, data, text = tool_result(client.tool("close_session", {"session_id": session_id}, timeout=120))
        print("CLOSE", err, data.get("closed") if isinstance(data, dict) else text[:300])
        if err:
            raise RuntimeError(f"close_session failed: {text}")
        session_id = None
        ok = True
    except Exception as ex:
        print("DESIGN_AUTO_E2E_ERROR", type(ex).__name__, ex)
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

"""Room selection, Room Viewer tabs, and room rename MCP checks (isolated app copy)."""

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
    env = {"MOZAIK_MCP_DESKTOP_NAME": os.environ.get("MOZAIK_MCP_DESKTOP_NAME", "MozaikRoomsE2E"), "MOZAIK_MCP_DISABLE_AUDIT": "0"}
    for key in ("MOZAIK_MCP_PACKAGE_DIR", "MOZAIK_MCP_APP_DIR", "MOZAIK_MCP_RUNTIME_ROOT", "MOZAIK_MCP_LAUNCHER_SCRIPT"):
        if os.environ.get(key):
            env[key] = os.environ[key]
    exe = os.environ.get("MOZAIK_MCP_EXE")
    client = McpTestClient(None, command=[exe], env=env, stderr_log=LOGDIR / "rooms-e2e-stderr.log") if exe else McpTestClient(SERVER, env=env, stderr_log=LOGDIR / "rooms-e2e-stderr.log")
    session_id = None
    ok = False
    try:
        tools = [t["name"] for t in client._request("tools/list", {}, timeout=30)["result"]["tools"]]
        print("TOOLS", len(tools), [n for n in ("select_room", "room_viewer", "rename_room") if n in tools])
        err, data, text = tool_result(client.tool("start_session", {"mode": "hidden", "online": False, "startup_timeout_sec": 240}, timeout=300))
        print("START", err, data.get("sessionId") if isinstance(data, dict) else text[:300])
        if err:
            raise RuntimeError(f"start_session failed: {text}")
        session_id = data["sessionId"]
        err, data, text = tool_result(client.tool("open_job", {"session_id": session_id, "job_id": "Sample Kitchen"}, timeout=120))
        print("OPEN", err, data)
        if err:
            raise RuntimeError(f"open_job failed: {text}")

        err, data, text = tool_result(client.tool("select_room", {"session_id": session_id, "room": "Room 1"}, timeout=120))
        print("SELECT_ROOM", err, data)
        if err or data.get("room") != "Room 1":
            raise RuntimeError(f"select_room failed: {text}")

        err, data, text = tool_result(client.tool("room_viewer", {"session_id": session_id, "tab": "3d", "room": "Room 1"}, timeout=120))
        print("ROOM_VIEWER_3D", err, data)
        if err or not data.get("tabSelected"):
            raise RuntimeError(f"room_viewer(3d) failed: {text}")

        err, data, text = tool_result(client.tool("room_viewer", {"session_id": session_id, "tab": "render"}, timeout=120))
        print("ROOM_VIEWER_RENDER", err, data.get("tabSelected") if isinstance(data, dict) else text[:300])
        if err:
            raise RuntimeError(f"room_viewer(render) failed: {text}")

        err, data, text = tool_result(client.tool("product_viewer", {"session_id": session_id, "product": "3 Drawer Bank 1-2", "tab": "3d"}, timeout=120))
        print("PRODUCT_VIEWER", err, data.get("viewerTitle") if isinstance(data, dict) else text[:300], data.get("tabSelected") if isinstance(data, dict) else None)
        if err or "Product Viewer" not in (data.get("viewerTitle") or "") or not data.get("tabSelected"):
            raise RuntimeError(f"product_viewer failed: {text[:1200]}")

        err, data, text = tool_result(client.tool("rename_room", {"session_id": session_id, "room": "Office", "new_name": "MCP Room", "save": True}, timeout=300))
        print("RENAME", err, data if isinstance(data, dict) else text[:500])
        if err or not data.get("persisted"):
            raise RuntimeError(f"rename_room failed: {text}")
        err, rooms, text = tool_result(client.tool("get_rooms", {"session_id": session_id, "job_id": "Sample Kitchen"}))
        names = [r.get("name") for r in rooms.get("rooms", [])]
        print("ROOMS_AFTER_RENAME", names)
        if "MCP Room" not in names or "Office" in names:
            raise RuntimeError(f"get_rooms did not show renamed room: {text[:800]}")

        err, data, text = tool_result(client.tool("rename_room", {"session_id": session_id, "room": "MCP Room", "new_name": "Office", "save": True}, timeout=300))
        print("RENAME_BACK", err, data if isinstance(data, dict) else text[:500])
        if err or not data.get("persisted"):
            raise RuntimeError(f"rename_room back failed: {text}")
        err, rooms, text = tool_result(client.tool("get_rooms", {"session_id": session_id, "job_id": "Sample Kitchen"}))
        names = [r.get("name") for r in rooms.get("rooms", [])]
        print("ROOMS_RESTORED", names)
        if "Office" not in names or "MCP Room" in names:
            raise RuntimeError(f"get_rooms did not restore Office: {text[:800]}")

        err, data, text = tool_result(client.tool("close_session", {"session_id": session_id}, timeout=120))
        print("CLOSE", err, data.get("closed") if isinstance(data, dict) else text[:300])
        if err:
            raise RuntimeError(f"close_session failed: {text}")
        session_id = None
        ok = True
    except Exception as ex:
        print("ROOMS_E2E_ERROR", type(ex).__name__, ex)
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

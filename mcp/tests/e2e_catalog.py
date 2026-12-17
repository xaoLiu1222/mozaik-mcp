"""Read-only catalog MCP tool checks: rooms, views, templates, libraries, exports."""

from __future__ import annotations

import json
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
    env = {"MOZAIK_MCP_DESKTOP_NAME": os.environ.get("MOZAIK_MCP_DESKTOP_NAME", "MozaikCatalogE2E"), "MOZAIK_MCP_DISABLE_AUDIT": "0"}
    for key in ("MOZAIK_MCP_PACKAGE_DIR", "MOZAIK_MCP_APP_DIR", "MOZAIK_MCP_RUNTIME_ROOT", "MOZAIK_MCP_LAUNCHER_SCRIPT"):
        if os.environ.get(key):
            env[key] = os.environ[key]
    exe = os.environ.get("MOZAIK_MCP_EXE")
    client = McpTestClient(None, command=[exe], env=env, stderr_log=LOGDIR / "catalog-e2e-stderr.log") if exe else McpTestClient(SERVER, env=env, stderr_log=LOGDIR / "catalog-e2e-stderr.log")
    session_id = None
    ok = False
    try:
        tools = [t["name"] for t in client._request("tools/list", {}, timeout=30)["result"]["tools"]]
        print("TOOLS", len(tools), [n for n in ("get_rooms", "get_saved_views", "list_room_templates", "list_product_library", "list_libraries", "get_library_item", "get_exports") if n in tools])
        err, data, text = tool_result(client.tool("start_session", {"mode": "hidden", "online": False, "startup_timeout_sec": 240}, timeout=300))
        print("START", err, data.get("sessionId") if isinstance(data, dict) else text[:300], (data.get("startupRecovery") if isinstance(data, dict) else None))
        if err:
            raise RuntimeError(f"start_session failed: {text}")
        session_id = data["sessionId"]

        err, rooms, text = tool_result(client.tool("get_rooms", {"session_id": session_id, "job_id": "Sample Kitchen"}))
        print("ROOMS", err, rooms.get("roomCount"), [r.get("name") for r in rooms.get("rooms", [])])
        if err or rooms.get("roomCount") != 3 or [r.get("name") for r in rooms.get("rooms", [])] != ["Order Entry", "Room 1", "Office"]:
            raise RuntimeError(f"get_rooms unexpected: {text[:1200]}")

        err, views, text = tool_result(client.tool("get_saved_views", {"session_id": session_id, "job_id": "Sample Kitchen"}))
        print("VIEWS", err, views.get("total"))
        if err or views.get("total") != 11:
            raise RuntimeError(f"get_saved_views unexpected: {text[:1200]}")

        err, tpl, text = tool_result(client.tool("list_room_templates", {"session_id": session_id}))
        print("ROOM_TEMPLATES", err, tpl.get("counts"))
        if err or not tpl.get("counts"):
            raise RuntimeError(f"list_room_templates unexpected: {text[:1200]}")

        err, pl, text = tool_result(client.tool("list_product_library", {"session_id": session_id, "max_nodes": 10}))
        print("PRODUCT_LIBRARY", err, pl.get("libraryCount"), [l.get("name") for l in pl.get("libraries", [])][:7])
        if err or pl.get("libraryCount") != 7:
            raise RuntimeError(f"list_product_library unexpected: {text[:1200]}")

        err, libs, text = tool_result(client.tool("list_libraries", {"session_id": session_id, "limit": 5}))
        counts = libs.get("counts") if isinstance(libs, dict) else None
        print("LIBRARIES", err, counts)
        if err or not counts or counts.get("materials") != 56 or counts.get("material_templates") != 48 or counts.get("products") != 2049:
            raise RuntimeError(f"list_libraries unexpected: {text[:1500]}")

        err, item, text = tool_result(client.tool("get_library_item", {"session_id": session_id, "kind": "materials", "name_or_id": "1"}))
        print("LIBRARY_ITEM", err, item.get("name"), item.get("id"))
        if err or item.get("name") != "16mm Black HMR":
            raise RuntimeError(f"get_library_item unexpected: {text[:1200]}")

        err, exports, text = tool_result(client.tool("get_exports", {"session_id": session_id, "job_id": "Sample Kitchen"}))
        print("EXPORTS", err, list(exports.keys())[:10] if isinstance(exports, dict) else None,
              (exports.get("templates", {}).get("reportTemplates") if isinstance(exports, dict) else None))
        if err or not isinstance(exports, dict) or "templates" not in exports:
            raise RuntimeError(f"get_exports unexpected: {text[:1200]}")

        err, closer, text = tool_result(client.tool("close_session", {"session_id": session_id}, timeout=120))
        print("CLOSE", err, closer.get("closed") if isinstance(closer, dict) else text[:300])
        if err:
            raise RuntimeError(f"close_session failed: {text}")
        session_id = None
        ok = True
    except Exception as ex:
        print("CATALOG_E2E_ERROR", type(ex).__name__, ex)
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

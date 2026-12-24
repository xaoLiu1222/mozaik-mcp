"""Visible-only export tools return requires_visible_session in hidden sessions."""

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
    env = {"MOZAIK_MCP_DESKTOP_NAME": os.environ.get("MOZAIK_MCP_DESKTOP_NAME", "MozaikVisibleExportsE2E"), "MOZAIK_MCP_DISABLE_AUDIT": "0"}
    for key in ("MOZAIK_MCP_PACKAGE_DIR", "MOZAIK_MCP_APP_DIR", "MOZAIK_MCP_RUNTIME_ROOT", "MOZAIK_MCP_LAUNCHER_SCRIPT"):
        if os.environ.get(key):
            env[key] = os.environ[key]
    exe = os.environ.get("MOZAIK_MCP_EXE")
    client = McpTestClient(None, command=[exe], env=env, stderr_log=LOGDIR / "visible-exports-e2e-stderr.log") if exe else McpTestClient(SERVER, env=env, stderr_log=LOGDIR / "visible-exports-e2e-stderr.log")
    session_id = None
    ok = False
    try:
        tools = [t["name"] for t in client._request("tools/list", {}, timeout=30)["result"]["tools"]]
        print("TOOLS", len(tools), [n for n in ("export_cutlist", "export_html_report", "export_dxf_sheets", "manage_licenses", "paperless_configure", "paperless_export", "open_library_editor", "account_session", "check_for_updates", "cnc_request_post", "install_update", "ui_menu") if n in tools])
        err, data, text = tool_result(client.tool("start_session", {"mode": "hidden", "online": False, "startup_timeout_sec": 240}, timeout=300))
        print("START", err, data.get("sessionId") if isinstance(data, dict) else text[:300])
        if err:
            raise RuntimeError(f"start_session failed: {text}")
        session_id = data["sessionId"]
        dest = ROOT / "work" / f"visible-export-guard-{int(__import__('time').time())}"
        err, data, text = tool_result(client.tool("export_cutlist", {"session_id": session_id, "dest_dir": str(dest)}, timeout=60))
        print("CUTLIST_GUARD", err, (data.get("error") or {}).get("code") if isinstance(data, dict) else text[:300])
        if not err or (data.get("error") or {}).get("code") != "requires_visible_session":
            raise RuntimeError(f"export_cutlist did not require visible: {text[:800]}")
        err, data, text = tool_result(client.tool("export_html_report", {"session_id": session_id, "tab": "cutlist"}, timeout=60))
        print("HTML_GUARD", err, (data.get("error") or {}).get("code") if isinstance(data, dict) else text[:300])
        if not err or (data.get("error") or {}).get("code") != "requires_visible_session":
            raise RuntimeError(f"export_html_report did not require visible: {text[:800]}")
        err, data, text = tool_result(client.tool("export_dxf_sheets", {"session_id": session_id}, timeout=60))
        print("DXF_GUARD", err, (data.get("error") or {}).get("code") if isinstance(data, dict) else text[:300])
        if not err or (data.get("error") or {}).get("code") != "requires_visible_session":
            raise RuntimeError(f"export_dxf_sheets did not require visible: {text[:800]}")
        err, data, text = tool_result(client.tool("manage_licenses", {"session_id": session_id}, timeout=60))
        print("LICENSE_GUARD", err, (data.get("error") or {}).get("code") if isinstance(data, dict) else text[:300])
        if not err or (data.get("error") or {}).get("code") != "requires_visible_session":
            raise RuntimeError(f"manage_licenses did not require visible: {text[:800]}")
        err, data, text = tool_result(client.tool("paperless_configure", {"session_id": session_id, "dest_dir": str(dest)}, timeout=60))
        print("PAPERLESS_CONFIGURE_GUARD", err, (data.get("error") or {}).get("code") if isinstance(data, dict) else text[:300])
        if not err or (data.get("error") or {}).get("code") != "requires_visible_session":
            raise RuntimeError(f"paperless_configure did not require visible: {text[:800]}")
        err, data, text = tool_result(client.tool("paperless_export", {"session_id": session_id}, timeout=60))
        print("PAPERLESS_EXPORT_GUARD", err, (data.get("error") or {}).get("code") if isinstance(data, dict) else text[:300])
        if not err or (data.get("error") or {}).get("code") != "requires_visible_session":
            raise RuntimeError(f"paperless_export did not require visible: {text[:800]}")
        err, data, text = tool_result(client.tool("open_library_editor", {"session_id": session_id, "kind": "notes"}, timeout=60))
        print("LIBRARY_EDITOR_GUARD", err, (data.get("error") or {}).get("code") if isinstance(data, dict) else text[:300])
        if not err or (data.get("error") or {}).get("code") != "requires_visible_session":
            raise RuntimeError(f"open_library_editor did not require visible: {text[:800]}")
        err, data, text = tool_result(client.tool("account_session", {"session_id": session_id, "action": "login"}, timeout=60))
        print("ACCOUNT_SESSION_GUARD", err, (data.get("error") or {}).get("code") if isinstance(data, dict) else text[:300])
        if not err or (data.get("error") or {}).get("code") != "requires_visible_session":
            raise RuntimeError(f"account_session did not require visible: {text[:800]}")
        err, data, text = tool_result(client.tool("check_for_updates", {"session_id": session_id}, timeout=60))
        print("UPDATES_GUARD", err, (data.get("error") or {}).get("code") if isinstance(data, dict) else text[:300])
        if not err or (data.get("error") or {}).get("code") != "requires_visible_session":
            raise RuntimeError(f"check_for_updates did not require visible: {text[:800]}")
        err, data, text = tool_result(client.tool("install_update", {"session_id": session_id}, timeout=60))
        print("INSTALL_UPDATE_BOUNDARY", err, (data.get("error") or {}).get("code") if isinstance(data, dict) else text[:300])
        if not err or (data.get("error") or {}).get("code") != "external_boundary":
            raise RuntimeError(f"install_update did not return external_boundary: {text[:800]}")
        err, data, text = tool_result(client.tool("ui_menu", {"session_id": session_id, "path": ["File"]}, timeout=60))
        print("UI_MENU_GUARD", err, (data.get("error") or {}).get("code") if isinstance(data, dict) else text[:300])
        if not err or (data.get("error") or {}).get("code") != "requires_visible_session":
            raise RuntimeError(f"ui_menu did not require visible: {text[:800]}")
        # cnc_request_post is visible-only via actions.menu_command; it had no hidden guard test.
        err, data, text = tool_result(client.tool("cnc_request_post", {"session_id": session_id}, timeout=60))
        print("CNC_REQUEST_POST_GUARD", err, (data.get("error") or {}).get("code") if isinstance(data, dict) else text[:300])
        if not err or (data.get("error") or {}).get("code") != "requires_visible_session":
            raise RuntimeError(f"cnc_request_post did not require visible: {text[:800]}")
        err, data, text = tool_result(client.tool("close_session", {"session_id": session_id}, timeout=120))
        print("CLOSE", err, data.get("closed") if isinstance(data, dict) else text[:300])
        if err:
            raise RuntimeError(f"close_session failed: {text}")
        session_id = None
        ok = True
    except Exception as ex:
        print("VISIBLE_EXPORTS_E2E_ERROR", type(ex).__name__, ex)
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

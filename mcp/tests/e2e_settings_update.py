"""Job Manager Settings read/update and restart persistence checks."""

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
    env = {"MOZAIK_MCP_DESKTOP_NAME": os.environ.get("MOZAIK_MCP_DESKTOP_NAME", "MozaikSettingsE2E"), "MOZAIK_MCP_DISABLE_AUDIT": "0"}
    for key in ("MOZAIK_MCP_PACKAGE_DIR", "MOZAIK_MCP_APP_DIR", "MOZAIK_MCP_RUNTIME_ROOT", "MOZAIK_MCP_LAUNCHER_SCRIPT"):
        if os.environ.get(key):
            env[key] = os.environ[key]
    exe = os.environ.get("MOZAIK_MCP_EXE")
    client = McpTestClient(None, command=[exe], env=env, stderr_log=LOGDIR / "settings-e2e-stderr.log") if exe else McpTestClient(SERVER, env=env, stderr_log=LOGDIR / "settings-e2e-stderr.log")
    session_id = None
    ok = False
    try:
        tools = [t["name"] for t in client._request("tools/list", {}, timeout=30)["result"]["tools"]]
        print("TOOLS", len(tools), [n for n in ("update_settings", "get_job_manager_settings") if n in tools])
        err, data, text = tool_result(client.tool("start_session", {"mode": "hidden", "online": False, "startup_timeout_sec": 240}, timeout=300))
        print("START", err, data.get("sessionId") if isinstance(data, dict) else text[:300])
        if err:
            raise RuntimeError(f"start_session failed: {text}")
        session_id = data["sessionId"]

        err, data, text = tool_result(client.tool("get_job_manager_settings", {"session_id": session_id}, timeout=90))
        print("BEFORE", err, data.get("columns") if isinstance(data, dict) else text[:500])
        if err or not isinstance(data.get("columns"), dict) or "Phone" not in data["columns"]:
            raise RuntimeError(f"get_job_manager_settings failed: {text[:800]}")
        initial_phone = data["columns"]["Phone"]

        err, data, text = tool_result(client.tool("update_settings", {"session_id": session_id, "columns": {"Phone": not initial_phone}}, timeout=120))
        print("UPDATE", err, {k: data.get(k) for k in ("updatedColumns", "verifiedByDialogReopen")} if isinstance(data, dict) else text[:500], data.get("backup") if isinstance(data, dict) else None)
        if err or not data.get("verifiedByDialogReopen"):
            raise RuntimeError(f"update_settings failed: {text[:1500]}")

        err, data, text = tool_result(client.tool("get_job_manager_settings", {"session_id": session_id}, timeout=90))
        print("AFTER", err, (data.get("columns") or {}).get("Phone") if isinstance(data, dict) else text[:500])
        if err or data["columns"]["Phone"] != (not initial_phone):
            raise RuntimeError(f"settings not retained: {text[:800]}")

        err, data, text = tool_result(client.tool("restart_session", {"session_id": session_id}, timeout=300))
        print("RESTART", err, data.get("restarted") if isinstance(data, dict) else text[:500])
        if err:
            raise RuntimeError(f"restart_session failed: {text[:1000]}")
        err, data, text = tool_result(client.tool("get_job_manager_settings", {"session_id": session_id}, timeout=90))
        print("AFTER_RESTART", err, (data.get("columns") or {}).get("Phone") if isinstance(data, dict) else text[:400])
        if err or data["columns"]["Phone"] != (not initial_phone):
            raise RuntimeError(f"settings not persisted across restart: {text[:800]}")

        err, data, text = tool_result(client.tool("update_settings", {"session_id": session_id, "columns": {"Phone": initial_phone}}, timeout=120))
        print("RESTORE", err, data.get("verifiedByDialogReopen") if isinstance(data, dict) else text[:400])
        if err:
            raise RuntimeError(f"restore update_settings failed: {text[:1000]}")

        err, data, text = tool_result(client.tool("close_session", {"session_id": session_id}, timeout=120))
        print("CLOSE", err, data.get("closed") if isinstance(data, dict) else text[:300])
        if err:
            raise RuntimeError(f"close_session failed: {text}")
        session_id = None
        ok = True
    except Exception as ex:
        print("SETTINGS_E2E_ERROR", type(ex).__name__, ex)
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

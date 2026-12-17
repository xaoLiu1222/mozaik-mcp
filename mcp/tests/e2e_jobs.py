"""Job lifecycle checks: create, copy, rename, validation, Home list."""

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
    env = {"MOZAIK_MCP_DESKTOP_NAME": os.environ.get("MOZAIK_MCP_DESKTOP_NAME", "MozaikJobsE2E"), "MOZAIK_MCP_DISABLE_AUDIT": "0"}
    for key in ("MOZAIK_MCP_PACKAGE_DIR", "MOZAIK_MCP_APP_DIR", "MOZAIK_MCP_RUNTIME_ROOT", "MOZAIK_MCP_LAUNCHER_SCRIPT"):
        if os.environ.get(key):
            env[key] = os.environ[key]
    exe = os.environ.get("MOZAIK_MCP_EXE")
    client = McpTestClient(None, command=[exe], env=env, stderr_log=LOGDIR / "jobs-e2e-stderr.log") if exe else McpTestClient(SERVER, env=env, stderr_log=LOGDIR / "jobs-e2e-stderr.log")
    session_id = None
    ok = False
    test_names = ["MCP Job A", "MCP Copied Kitchen", "MCP Renamed Kitchen"]
    try:
        tools = [t["name"] for t in client._request("tools/list", {}, timeout=30)["result"]["tools"]]
        print("TOOLS", len(tools), [n for n in ("create_job", "copy_job", "rename_job") if n in tools])
        err, data, text = tool_result(client.tool("start_session", {"mode": "hidden", "online": False, "startup_timeout_sec": 240}, timeout=300))
        print("START", err, data.get("sessionId") if isinstance(data, dict) else text[:300])
        if err:
            raise RuntimeError(f"start_session failed: {text}")
        session_id = data["sessionId"]
        # validation before any UI writes
        err, data, text = tool_result(client.tool("create_job", {"session_id": session_id, "name": "../evil"}, timeout=30))
        print("INVALID_NAME", err, (data.get("error", {}) if isinstance(data, dict) else text[:200]))
        if not err:
            raise RuntimeError("invalid name should have failed")

        err, data, text = tool_result(client.tool("create_job", {"session_id": session_id, "name": "MCP Job A"}, timeout=120))
        print("CREATE", err, data)
        if err:
            raise RuntimeError(f"create_job failed: {text}")
        time.sleep(1.0)
        err, data, text = tool_result(client.tool("list_jobs", {"session_id": session_id}))
        names = [j["name"] for j in data.get("jobs", [])]
        print("JOBS_AFTER_CREATE", names)
        if "MCP Job A" not in names:
            raise RuntimeError("created job missing from list_jobs")
        # duplicate must be rejected without UI side effects
        err, data, text = tool_result(client.tool("create_job", {"session_id": session_id, "name": "MCP Job A"}, timeout=30))
        print("DUPLICATE_NAME", err, (data.get("error", {}) if isinstance(data, dict) else text[:200]))
        if not err:
            raise RuntimeError("duplicate job name should have failed")

        err, data, text = tool_result(client.tool("copy_job", {"session_id": session_id, "job_id": "Sample Kitchen", "new_name": "MCP Copied Kitchen"}, timeout=180))
        print("COPY", err, data)
        if err:
            raise RuntimeError(f"copy_job failed: {text}")
        time.sleep(1.0)
        err, data, text = tool_result(client.tool("list_jobs", {"session_id": session_id}))
        names = [j["name"] for j in data.get("jobs", [])]
        print("JOBS_AFTER_COPY", names)
        if "MCP Copied Kitchen" not in names:
            raise RuntimeError("copied job missing from list_jobs")

        err, data, text = tool_result(client.tool("rename_job", {"session_id": session_id, "job_id": "MCP Copied Kitchen", "new_name": "MCP Renamed Kitchen"}, timeout=180))
        print("RENAME", err, data)
        if err:
            raise RuntimeError(f"rename_job failed: {text}")
        time.sleep(1.0)
        err, data, text = tool_result(client.tool("list_jobs", {"session_id": session_id}))
        names = [j["name"] for j in data.get("jobs", [])]
        print("JOBS_AFTER_RENAME", names)
        if "MCP Renamed Kitchen" not in names or "MCP Copied Kitchen" in names:
            raise RuntimeError("rename did not update job list")

        err, data, text = tool_result(client.tool("close_session", {"session_id": session_id}, timeout=120))
        print("CLOSE", err, data.get("closed") if isinstance(data, dict) else text[:300])
        if err:
            raise RuntimeError(f"close_session failed: {text}")
        session_id = None
        ok = True
    except Exception as ex:
        print("JOBS_E2E_ERROR", type(ex).__name__, ex)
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

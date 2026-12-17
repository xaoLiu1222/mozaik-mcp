"""Stage-1 end-to-end acceptance for the Mozaik MCP server."""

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
    env = {
        "MOZAIK_MCP_DESKTOP_NAME": os.environ.get("MOZAIK_MCP_DESKTOP_NAME", "MozaikAppMcpE2E"),
        "MOZAIK_MCP_DISABLE_AUDIT": os.environ.get("MOZAIK_MCP_DISABLE_AUDIT", "0"),
    }
    if os.environ.get("MOZAIK_MCP_PACKAGE_DIR"):
        env["MOZAIK_MCP_PACKAGE_DIR"] = os.environ["MOZAIK_MCP_PACKAGE_DIR"]
    for key in ("MOZAIK_MCP_APP_DIR", "MOZAIK_MCP_RUNTIME_ROOT", "MOZAIK_MCP_LAUNCHER_SCRIPT"):
        if os.environ.get(key):
            env[key] = os.environ[key]
    exe = os.environ.get("MOZAIK_MCP_EXE")
    if exe:
        client = McpTestClient(None, command=[exe], env=env, stderr_log=LOGDIR / "e2e-server-stderr.log")
    else:
        client = McpTestClient(SERVER, env=env, stderr_log=LOGDIR / "e2e-server-stderr.log")
    session_id = None
    ok = False
    try:
        tools = client._request("tools/list", {}, timeout=30)["result"]["tools"]
        names = [t["name"] for t in tools]
        print("TOOLS", len(names), " ".join(names[:12]), "...")
        for required in ("start_session", "open_job", "get_cutlist", "get_pricing", "optimize_start", "get_task", "close_session"):
            if required not in names:
                raise RuntimeError(f"missing tool {required}")

        err, data, text = tool_result(client.tool("start_session", {"mode": "hidden", "online": False, "startup_timeout_sec": 180}, timeout=240))
        print("START", err, data.get("sessionId"), data.get("mode"), (data.get("mainWindow") or {}).get("title"))
        if err:
            raise RuntimeError(f"start_session failed: {text}")
        session_id = data["sessionId"]

        err, data, text = tool_result(client.tool("list_jobs", {"session_id": session_id}))
        print("JOBS", err, [j["name"] for j in data.get("jobs", [])])
        if err or not any(j["name"] == "Sample Kitchen" for j in data.get("jobs", [])):
            raise RuntimeError(f"list_jobs failed: {text}")

        err, data, text = tool_result(client.tool("open_job", {"session_id": session_id, "job_id": "Sample Kitchen"}, timeout=120))
        print("OPEN", err, data)
        if err or not data.get("opened"):
            raise RuntimeError(f"open_job failed: {text}")

        err, data, text = tool_result(client.tool("get_job", {"session_id": session_id}))
        print("JOB", err, data.get("jobId"), data.get("isCurrent"), len(data.get("files", [])))
        if err or data.get("jobId") != "Sample Kitchen" or not data.get("isCurrent"):
            raise RuntimeError(f"get_job failed: {text}")

        err, data, text = tool_result(client.tool("get_cutlist", {"session_id": session_id, "max_rows": 500}, timeout=120))
        print("CUTLIST", err, data.get("rowCount"), data.get("columns"))
        if err or not data.get("rowCount"):
            raise RuntimeError(f"get_cutlist failed: {text}")

        err, data, text = tool_result(client.tool("get_pricing", {"session_id": session_id}))
        print("PRICING", err, len(data.get("runs", [])), (data.get("latestRun") or {}).get("name"))
        if err or not data.get("runs"):
            raise RuntimeError(f"get_pricing failed: {text}")

        err, data, text = tool_result(client.tool("optimize_start", {"session_id": session_id, "max_wait_sec": 240}))
        print("OPTIMIZE_START", err, data.get("taskId"), data.get("status"))
        if err:
            raise RuntimeError(f"optimize_start failed: {text}")
        task_id = data["taskId"]
        task = None
        deadline = time.time() + 300
        while time.time() < deadline:
            err, task, text = tool_result(client.tool("wait_task", {"session_id": session_id, "task_id": task_id, "timeout_sec": 45}, timeout=70))
            if err:
                raise RuntimeError(f"wait_task failed: {text}")
            print("TASK", task.get("status"), task.get("progress"), task.get("message"))
            if task.get("status") != "running":
                break
        if not task or task.get("status") != "succeeded":
            raise RuntimeError(f"optimize task did not succeed: {json.dumps(task, ensure_ascii=False)}")
        patterns = task.get("result", {}).get("patterns", [])
        print("PATTERNS", patterns)
        if not patterns:
            raise RuntimeError("optimize task returned no patterns")

        err, data, text = tool_result(client.tool("get_session", {"session_id": session_id}))
        print("SESSION_AFTER", err, (data.get("optimizeWindow") or {}).get("title"))

        err, data, text = tool_result(client.tool("close_session", {"session_id": session_id}, timeout=120))
        print("CLOSE", err, data)
        if err or not data.get("closed"):
            raise RuntimeError(f"close_session failed: {text}")
        session_id = None
        ok = True
    except Exception as ex:
        print("E2E_ERROR", type(ex).__name__, ex)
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

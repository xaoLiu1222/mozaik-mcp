"""Job category / Trash / restore / permanent-delete checks."""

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
    env = {"MOZAIK_MCP_DESKTOP_NAME": os.environ.get("MOZAIK_MCP_DESKTOP_NAME", "MozaikCategoryE2E"), "MOZAIK_MCP_DISABLE_AUDIT": "0"}
    for key in ("MOZAIK_MCP_PACKAGE_DIR", "MOZAIK_MCP_APP_DIR", "MOZAIK_MCP_RUNTIME_ROOT", "MOZAIK_MCP_LAUNCHER_SCRIPT"):
        if os.environ.get(key):
            env[key] = os.environ[key]
    exe = os.environ.get("MOZAIK_MCP_EXE")
    client = McpTestClient(None, command=[exe], env=env, stderr_log=LOGDIR / "category-e2e-stderr.log") if exe else McpTestClient(SERVER, env=env, stderr_log=LOGDIR / "category-e2e-stderr.log")
    session_id = None
    ok = False
    try:
        tools = [t["name"] for t in client._request("tools/list", {}, timeout=30)["result"]["tools"]]
        print("TOOLS", len(tools), [n for n in ("restore_job", "move_job_to_category", "delete_job") if n in tools])
        err, data, text = tool_result(client.tool("start_session", {"mode": "hidden", "online": False, "startup_timeout_sec": 240}, timeout=300))
        print("START", err, data.get("sessionId") if isinstance(data, dict) else text[:300])
        if err:
            raise RuntimeError(f"start_session failed: {text}")
        session_id = data["sessionId"]

        def job_cat(job_id):
            r_e, r_d, r_t = tool_result(client.tool("list_jobs", {"session_id": session_id}))
            if r_e:
                raise RuntimeError(f"list_jobs failed: {r_t}")
            return next((j.get("category") for j in r_d.get("jobs", []) if j["name"] == job_id), None), r_d.get("jobs", [])

        cat, jobs = job_cat("Sample Job")
        print("INITIAL_SAMPLE_JOB_CATEGORY", cat, [(j["name"], j["category"]) for j in jobs])
        if cat == "Trash":
            err, data, text = tool_result(client.tool("restore_job", {"session_id": session_id, "job_id": "Sample Job", "category": "Active"}, timeout=120))
            print("RESTORE_INITIAL", err, data)
            if err:
                raise RuntimeError(f"restore_job failed: {text}")
        for target in ("Completed", "Lost", "Active"):
            err, data, text = tool_result(client.tool("move_job_to_category", {"session_id": session_id, "job_id": "Sample Job", "category": target}, timeout=120))
            print("MOVE", target, err, data)
            if err:
                raise RuntimeError(f"move_job_to_category {target} failed: {text}")
            cat, _ = job_cat("Sample Job")
            if cat != target:
                raise RuntimeError(f"expected category {target}, got {cat}")
        # filtered list
        err, data, text = tool_result(client.tool("list_jobs", {"session_id": session_id, "category": "Active"}))
        print("FILTER_ACTIVE", err, len(data.get("jobs", [])), [j["name"] for j in data.get("jobs", [])])
        if err:
            raise RuntimeError(f"list_jobs filtered failed: {text}")

        err, data, text = tool_result(client.tool("create_job", {"session_id": session_id, "name": "MCP Trash Test"}, timeout=120))
        print("CREATE", err, data)
        if err:
            raise RuntimeError(f"create_job failed: {text}")
        err, data, text = tool_result(client.tool("delete_job", {"session_id": session_id, "job_id": "MCP Trash Test"}, timeout=180))
        print("DELETE_TO_TRASH", err, data)
        if err:
            raise RuntimeError(f"delete_job failed: {text}")
        cat, _ = job_cat("MCP Trash Test")
        print("CATEGORY_AFTER_DELETE", cat)
        if cat != "Trash":
            raise RuntimeError(f"job not in Trash after delete: {cat}")
        err, data, text = tool_result(client.tool("restore_job", {"session_id": session_id, "job_id": "MCP Trash Test", "category": "Active"}, timeout=120))
        print("RESTORE", err, data)
        if err:
            raise RuntimeError(f"restore_job failed: {text}")
        cat, _ = job_cat("MCP Trash Test")
        if cat != "Active":
            raise RuntimeError(f"job not restored: {cat}")
        err, data, text = tool_result(client.tool("delete_job", {"session_id": session_id, "job_id": "MCP Trash Test", "permanent": True}, timeout=180))
        print("DELETE_PERMANENT", err, data if not err else text[:1500])
        if err:
            raise RuntimeError(f"permanent delete failed: {text}")
        cat, jobs = job_cat("MCP Trash Test")
        if cat is not None:
            raise RuntimeError("permanently deleted job still listed")
        print("PERMANENT_GONE", cat)

        err, data, text = tool_result(client.tool("close_session", {"session_id": session_id}, timeout=120))
        print("CLOSE", err, data.get("closed") if isinstance(data, dict) else text[:300])
        if err:
            raise RuntimeError(f"close_session failed: {text}")
        session_id = None
        ok = True
    except Exception as ex:
        print("CATEGORY_E2E_ERROR", type(ex).__name__, ex)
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

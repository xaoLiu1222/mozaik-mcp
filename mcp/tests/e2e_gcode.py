"""GCode/AutoLabel domain acceptance against a Mozaik app with a test post fixture."""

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
        "MOZAIK_MCP_DESKTOP_NAME": os.environ.get("MOZAIK_MCP_DESKTOP_NAME", "MozaikGCodeE2E"),
        "MOZAIK_MCP_DISABLE_AUDIT": os.environ.get("MOZAIK_MCP_DISABLE_AUDIT", "0"),
    }
    for key in ("MOZAIK_MCP_PACKAGE_DIR", "MOZAIK_MCP_APP_DIR", "MOZAIK_MCP_RUNTIME_ROOT", "MOZAIK_MCP_LAUNCHER_SCRIPT"):
        if os.environ.get(key):
            env[key] = os.environ[key]
    exe = os.environ.get("MOZAIK_MCP_EXE")
    client = McpTestClient(None, command=[exe], env=env, stderr_log=LOGDIR / "gcode-e2e-stderr.log") if exe else McpTestClient(SERVER, env=env, stderr_log=LOGDIR / "gcode-e2e-stderr.log")
    session_id = None
    ok = False
    try:
        tools = [t["name"] for t in client._request("tools/list", {}, timeout=30)["result"]["tools"]]
        print("TOOLS", len(tools), "gcode_start" in tools, "cnc_list_posts" in tools)
        err, data, text = tool_result(client.tool("start_session", {"mode": "hidden", "online": False, "startup_timeout_sec": 240}, timeout=300))
        print("START", err, data.get("sessionId") if isinstance(data, dict) else text[:300])
        if err:
            raise RuntimeError(f"start_session failed: {text}")
        session_id = data["sessionId"]
        err, data, text = tool_result(client.tool("open_job", {"session_id": session_id, "job_id": "Sample Kitchen"}, timeout=120))
        print("OPEN", err, data)
        if err:
            raise RuntimeError(f"open_job failed: {text}")
        err, posts, text = tool_result(client.tool("cnc_list_posts", {"session_id": session_id}))
        print("POSTS", err, posts.get("count"), [p["name"] for p in posts.get("posts", [])])
        if err:
            raise RuntimeError(f"cnc_list_posts failed: {text}")
        err, data, text = tool_result(client.tool("optimize_start", {"session_id": session_id, "max_wait_sec": 240}, timeout=60))
        print("OPTIMIZE_START", err, data.get("taskId"))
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
            raise RuntimeError(f"optimize task failed: {json.dumps(task, ensure_ascii=False)}")
        print("PATTERNS", task.get("result", {}).get("patterns"))
        err, data, text = tool_result(client.tool("gcode_start", {
            "session_id": session_id,
            "material": "16mm Painted Natural Oak Grain",
            "create_labels": True,
            "max_wait_sec": 180,
        }, timeout=60))
        print("GCODE_START", err, data.get("taskId"))
        if err:
            raise RuntimeError(f"gcode_start failed: {text}")
        gtask_id = data["taskId"]
        gtask = None
        deadline = time.time() + 300
        while time.time() < deadline:
            err, gtask, text = tool_result(client.tool("wait_task", {"session_id": session_id, "task_id": gtask_id, "timeout_sec": 45}, timeout=70))
            if err:
                raise RuntimeError(f"gcode wait_task failed: {text}")
            print("GCODE_TASK", gtask.get("status"), gtask.get("progress"), gtask.get("message"))
            if gtask.get("status") != "running":
                break
        if not gtask or gtask.get("status") != "succeeded":
            raise RuntimeError(f"gcode task failed: {json.dumps(gtask, ensure_ascii=False)}")
        outputs = gtask.get("result", {}).get("outputs", [])
        print("GCODE_OUTPUTS", len(outputs), [Path(o["path"]).name for o in outputs[:10]])
        if not any(str(o["path"]).lower().endswith((".tap", ".nc", ".ngc", ".gcode")) for o in outputs):
            raise RuntimeError("no CNC program output produced")
        err, data, text = tool_result(client.tool("close_session", {"session_id": session_id}, timeout=120))
        print("CLOSE", err, data.get("closed") if isinstance(data, dict) else text[:300])
        if err:
            raise RuntimeError(f"close_session failed: {text}")
        session_id = None
        ok = True
    except Exception as ex:
        print("GCODE_E2E_ERROR", type(ex).__name__, ex)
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

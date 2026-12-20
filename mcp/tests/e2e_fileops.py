"""Job export/import via Home folder-picker tools."""

from __future__ import annotations

import os
import shutil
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
    env = {"MOZAIK_MCP_DESKTOP_NAME": os.environ.get("MOZAIK_MCP_DESKTOP_NAME", "MozaikFileOpsE2E"), "MOZAIK_MCP_DISABLE_AUDIT": "0"}
    for key in ("MOZAIK_MCP_PACKAGE_DIR", "MOZAIK_MCP_APP_DIR", "MOZAIK_MCP_RUNTIME_ROOT", "MOZAIK_MCP_LAUNCHER_SCRIPT"):
        if os.environ.get(key):
            env[key] = os.environ[key]
    exe = os.environ.get("MOZAIK_MCP_EXE")
    client = McpTestClient(None, command=[exe], env=env, stderr_log=LOGDIR / "fileops-e2e-stderr.log") if exe else McpTestClient(SERVER, env=env, stderr_log=LOGDIR / "fileops-e2e-stderr.log")
    session_id = None
    ok = False
    stamp = str(int(time.time()))
    base = ROOT / "work" / f"job-io-{stamp}"
    dest_dir = base / "export"
    import_name = f"MCP Imported Job {stamp}"
    try:
        base.mkdir(parents=True, exist_ok=True)
        dest_dir.mkdir(parents=True, exist_ok=True)
        tools = [t["name"] for t in client._request("tools/list", {}, timeout=30)["result"]["tools"]]
        print("TOOLS", len(tools), [n for n in ("import_job", "export_job") if n in tools])
        err, data, text = tool_result(client.tool("start_session", {"mode": "hidden", "online": False, "startup_timeout_sec": 240}, timeout=300))
        print("START", err, data.get("sessionId") if isinstance(data, dict) else text[:300])
        if err:
            raise RuntimeError(f"start_session failed: {text}")
        session_id = data["sessionId"]

        err, data, text = tool_result(client.tool("export_job", {"session_id": session_id, "job_id": "Sample Kitchen", "dest_dir": str(dest_dir)}, timeout=180))
        print("EXPORT", err, {k: data.get(k) for k in ("jobId", "destination", "exported", "backup")} if isinstance(data, dict) else text[:500],
              (data.get("contents", {}) if isinstance(data, dict) else {}).get("fileCount"))
        if err or not data.get("exported"):
            raise RuntimeError(f"export_job failed: {text[:1500]}")
        exported_job = Path(data["destination"])
        if not (exported_job / "JobDat.dat").is_file() or (data.get("contents", {}).get("fileCount") or 0) < 30:
            raise RuntimeError(f"export incomplete: {data.get('contents')}")

        # overwrite guard
        err, data, text = tool_result(client.tool("export_job", {"session_id": session_id, "job_id": "Sample Kitchen", "dest_dir": str(dest_dir)}, timeout=60))
        print("EXPORT_NO_OVERWRITE", err, (data.get("error", {}) if isinstance(data, dict) else text[:200]))
        if not err or (data.get("error", {}).get("code") != "destination_exists"):
            raise RuntimeError(f"export should require overwrite: {text[:800]}")
        err, data, text = tool_result(client.tool("export_job", {"session_id": session_id, "job_id": "Sample Kitchen", "dest_dir": str(dest_dir), "overwrite": True}, timeout=180))
        print("EXPORT_OVERWRITE", err, data.get("exported") if isinstance(data, dict) else text[:500], data.get("backup") if isinstance(data, dict) else None)
        if err or not data.get("exported") or not data.get("backup"):
            raise RuntimeError(f"overwrite export failed: {text[:1200]}")

        # prepare an import source directory with a fresh job name
        src_job = base / import_name
        shutil.copytree(exported_job, src_job)
        err, data, text = tool_result(client.tool("import_job", {"session_id": session_id, "source_path": str(src_job)}, timeout=240))
        print("IMPORT", err, {k: data.get(k) for k in ("jobId", "imported", "opened", "replacedExisting")} if isinstance(data, dict) else text[:500])
        if err or not data.get("imported"):
            raise RuntimeError(f"import_job failed: {text[:1500]}")
        err, jobs, text = tool_result(client.tool("list_jobs", {"session_id": session_id}))
        names = [j["name"] for j in jobs.get("jobs", [])]
        print("JOBS_AFTER_IMPORT", [n for n in names if n.startswith("MCP Imported")])
        if import_name not in names:
            raise RuntimeError(f"imported job missing from list_jobs: {text[:800]}")

        err, data, text = tool_result(client.tool("delete_job", {"session_id": session_id, "job_id": import_name, "permanent": True}, timeout=180))
        print("CLEANUP_IMPORTED", err, data.get("deleted") if isinstance(data, dict) else text[:400])
        if err:
            raise RuntimeError(f"cleanup delete_job failed: {text[:1000]}")

        err, data, text = tool_result(client.tool("close_session", {"session_id": session_id}, timeout=120))
        print("CLOSE", err, data.get("closed") if isinstance(data, dict) else text[:300])
        if err:
            raise RuntimeError(f"close_session failed: {text}")
        session_id = None
        ok = True
    except Exception as ex:
        print("FILEOPS_E2E_ERROR", type(ex).__name__, ex)
    finally:
        if session_id:
            try:
                c_r, c_d, c_t = tool_result(client.tool("close_session", {"session_id": session_id}, timeout=90))
                print("CLEANUP_CLOSE", c_r, c_d.get("closed") if isinstance(c_d, dict) else c_d)
            except Exception as ex:
                print("CLEANUP_CLOSE_ERROR", ex)
        client.close()
        # Remove scratch output only on success; a failed run keeps it for diagnosis.
        if ok:
            from run_regression import remove_tree
            if not remove_tree(base):
                print("WORKDIR_CLEANUP_FAILED", base)
    print("RESULT", "PASS" if ok else "FAIL")
    if not ok:
        print("WORKDIR", base)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())

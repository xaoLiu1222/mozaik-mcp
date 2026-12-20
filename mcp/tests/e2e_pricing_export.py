"""Pricing CSV export via Pricing > Export Save File dialog."""

from __future__ import annotations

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
    env = {"MOZAIK_MCP_DESKTOP_NAME": os.environ.get("MOZAIK_MCP_DESKTOP_NAME", "MozaikPricingExportE2E"), "MOZAIK_MCP_DISABLE_AUDIT": "0"}
    for key in ("MOZAIK_MCP_PACKAGE_DIR", "MOZAIK_MCP_APP_DIR", "MOZAIK_MCP_RUNTIME_ROOT", "MOZAIK_MCP_LAUNCHER_SCRIPT"):
        if os.environ.get(key):
            env[key] = os.environ[key]
    exe = os.environ.get("MOZAIK_MCP_EXE")
    client = McpTestClient(None, command=[exe], env=env, stderr_log=LOGDIR / "pricing-export-e2e-stderr.log") if exe else McpTestClient(SERVER, env=env, stderr_log=LOGDIR / "pricing-export-e2e-stderr.log")
    session_id = None
    ok = False
    stamp = str(int(time.time()))
    base = ROOT / "work" / f"pricing-export-{stamp}"
    out = base / "pricing.csv"
    try:
        base.mkdir(parents=True, exist_ok=True)
        tools = [t["name"] for t in client._request("tools/list", {}, timeout=30)["result"]["tools"]]
        print("TOOLS", len(tools), "export_pricing_csv" in tools)
        err, data, text = tool_result(client.tool("start_session", {"mode": "hidden", "online": False, "startup_timeout_sec": 240}, timeout=300))
        print("START", err, data.get("sessionId") if isinstance(data, dict) else text[:300])
        if err:
            raise RuntimeError(f"start_session failed: {text}")
        session_id = data["sessionId"]
        err, data, text = tool_result(client.tool("open_job", {"session_id": session_id, "job_id": "Sample Kitchen"}, timeout=120))
        print("OPEN", err, data)
        if err:
            raise RuntimeError(f"open_job failed: {text}")
        err, pricing, text = tool_result(client.tool("get_pricing", {"session_id": session_id}))
        run_name = (pricing.get("latestRun") or {}).get("name")
        print("PRICING", err, len(pricing.get("runs", [])), run_name)
        if err or not run_name:
            raise RuntimeError(f"get_pricing failed: {text[:800]}")

        err, data, text = tool_result(client.tool("export_pricing_csv", {"session_id": session_id, "dest_path": str(out), "run_name": run_name}, timeout=180))
        print("EXPORT", err, {k: data.get(k) for k in ("runName", "path", "bytes", "lineCount", "overwritten", "backup")} if isinstance(data, dict) else text[:600])
        if isinstance(data, dict):
            print("PREVIEW", data.get("preview"))
        if err or not out.is_file() or out.stat().st_size <= 0:
            raise RuntimeError(f"export_pricing_csv failed: {text[:1800]}")

        err, data, text = tool_result(client.tool("export_pricing_csv", {"session_id": session_id, "dest_path": str(out), "run_name": run_name}, timeout=60))
        print("NO_OVERWRITE", err, data.get("error") if isinstance(data, dict) else text[:300])
        if not err or (data.get("error", {}) or {}).get("code") != "output_exists":
            raise RuntimeError(f"expected output_exists: {text[:800]}")

        err, data, text = tool_result(client.tool("export_pricing_csv", {"session_id": session_id, "dest_path": str(out), "run_name": run_name, "overwrite": True}, timeout=180))
        print("OVERWRITE", err, data.get("overwritten") if isinstance(data, dict) else text[:500], data.get("backup") if isinstance(data, dict) else None)
        if err or not data.get("overwritten") or not data.get("backup"):
            raise RuntimeError(f"overwrite export failed: {text[:1500]}")

        err, data, text = tool_result(client.tool("close_session", {"session_id": session_id}, timeout=120))
        print("CLOSE", err, data.get("closed") if isinstance(data, dict) else text[:300])
        if err:
            raise RuntimeError(f"close_session failed: {text}")
        session_id = None
        ok = True
    except Exception as ex:
        print("PRICING_EXPORT_E2E_ERROR", type(ex).__name__, ex)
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

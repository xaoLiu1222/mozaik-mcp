"""Small stdio MCP test client used by the Mozaik MCP acceptance tests."""

from __future__ import annotations

import json
import os
import queue
import subprocess
import sys
import threading
import time
from pathlib import Path


class McpTestClient:
    # A PyInstaller one-file exe unpacks and scans itself before serving the
    # first request; a cold first launch has been observed at 26-40s (E-075,
    # E-077), just past a 30s initialize timeout. `python server.py` has no such
    # step, so it keeps the tight default.
    INITIALIZE_TIMEOUT_PY = 30
    INITIALIZE_TIMEOUT_EXE = float(os.environ.get("MOZAIK_MCP_TEST_INITIALIZE_TIMEOUT", "120"))

    def __init__(self, server: str | Path | None, *, env: dict | None = None, stderr_log: str | Path | None = None,
                 protocol: str = "2024-11-05", command: list[str] | None = None, cwd: str | Path | None = None):
        self.server = str(server) if server else None
        self.stderr_log = str(stderr_log) if stderr_log else None
        self._stderr_file = open(self.stderr_log, "ab", buffering=0) if self.stderr_log else subprocess.DEVNULL
        child_env = os.environ.copy()
        if env:
            child_env.update({k: str(v) for k, v in env.items()})
        cmd = list(command) if command else [sys.executable, str(self.server)]
        workdir = str(cwd) if cwd else (str(Path(self.server).resolve().parent) if self.server else os.getcwd())
        initialize_timeout = self.INITIALIZE_TIMEOUT_EXE if command else self.INITIALIZE_TIMEOUT_PY
        self.proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=self._stderr_file,
            cwd=workdir,
            env=child_env,
            bufsize=0,
        )
        self.q: queue.Queue = queue.Queue()
        self.err = []
        self._id = 0
        threading.Thread(target=self._reader, daemon=True).start()
        self._request("initialize", {
            "protocolVersion": protocol,
            "capabilities": {},
            "clientInfo": {"name": "mozaik-mcp-acceptance", "version": "1.0"},
        }, timeout=initialize_timeout)
        self._notify("notifications/initialized")

    def _reader(self):
        while True:
            line = self.proc.stdout.readline()
            if not line:
                self.q.put(None)
                break
            try:
                self.q.put(json.loads(line.decode("utf-8")))
            except Exception as ex:
                self.q.put({"parse_error": str(ex), "raw": line.decode("utf-8", "replace")})

    def _send(self, obj):
        self.proc.stdin.write((json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8"))
        self.proc.stdin.flush()

    def _request(self, method, params=None, timeout=120):
        self._id += 1
        rid = self._id
        self._send({"jsonrpc": "2.0", "id": rid, "method": method, "params": params or {}})
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                msg = self.q.get(timeout=min(1.0, max(0.05, deadline - time.time())))
            except queue.Empty:
                continue
            if msg is None:
                raise RuntimeError(f"MCP server exited while waiting for {method}")
            if msg.get("id") == rid:
                return msg
        raise TimeoutError(f"MCP request timed out: {method}")

    def _notify(self, method, params=None):
        self._send({"jsonrpc": "2.0", "method": method, "params": params or {}})

    def tool(self, name, arguments=None, timeout=150):
        return self._request("tools/call", {"name": name, "arguments": arguments or {}}, timeout=timeout)

    def close(self):
        try:
            if self.proc.stdin:
                self.proc.stdin.close()
        except Exception:
            pass
        try:
            self.proc.wait(timeout=30)
        except Exception:
            try:
                self.proc.terminate()
                self.proc.wait(timeout=5)
            except Exception:
                try:
                    self.proc.kill()
                except Exception:
                    pass
        try:
            if self._stderr_file not in (None, subprocess.DEVNULL):
                self._stderr_file.close()
        except Exception:
            pass


def tool_result(resp):
    """Return (is_error, structured_content, text)."""
    result = resp.get("result") or {}
    structured = result.get("structuredContent")
    text = ""
    for block in result.get("content") or []:
        if block.get("type") == "text":
            text += block.get("text", "")
    if result.get("isError"):
        return True, structured, text
    if structured is None:
        try:
            structured = json.loads(text)
        except Exception:
            structured = {"raw": text}
    return False, structured, text

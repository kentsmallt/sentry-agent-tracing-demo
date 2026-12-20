"""Unit tests for ToolSuite, CLI commands, and Web Demo HTTP handler."""

from __future__ import annotations

import json
import subprocess
import sys
import threading
import urllib.request
from http.server import HTTPServer

import pytest

from chainguard_agent.tools import InvalidChainAliasError, ToolSuite
from chainguard_agent.web_demo import DemoHandler


def test_fetch_rpc_metrics_alias_bug_vs_fix() -> None:
    buggy = ToolSuite(profile="buggy", time_scale=0.0)
    with pytest.raises(InvalidChainAliasError):
        buggy.fetch_rpc_metrics(chain="bsc-mainnet")

    fixed = ToolSuite(profile="fixed", time_scale=0.0)
    res = fixed.fetch_rpc_metrics(chain="bsc-mainnet")
    assert res["chain"] == "bsc"
    assert res["error_rate_pct"] == 18.4


def test_query_recent_logs_compaction_reduces_payload_by_over_90_pct() -> None:
    buggy_payload = json.dumps(ToolSuite(profile="buggy", time_scale=0.0).query_recent_logs("bsc-rpc-gateway"))
    fixed_payload = json.dumps(ToolSuite(profile="fixed", time_scale=0.0).query_recent_logs("bsc-rpc-gateway"))
    assert len(fixed_payload) < len(buggy_payload) * 0.10


def test_cli_compare_json_runs_cleanly() -> None:
    proc = subprocess.run(
        [sys.executable, "-m", "chainguard_agent", "compare", "--time-scale", "0.02", "--json"],
        capture_output=True,
        text=True,
        check=True,
    )
    payload = json.loads(proc.stdout)
    assert payload["buggy"]["tool_errors"] == 3
    assert payload["fixed"]["tool_errors"] == 0
    assert payload["deltas"]["token_reduction_pct"] > 75.0


def test_web_demo_health_and_compare_endpoints() -> None:
    DemoHandler.time_scale = 0.02
    server = HTTPServer(("127.0.0.1", 0), DemoHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/health") as r:
            assert json.loads(r.read())["status"] == "ok"
        req = urllib.request.Request(f"http://127.0.0.1:{port}/api/compare", method="POST")
        with urllib.request.urlopen(req) as r:
            data = json.loads(r.read())
            assert data["buggy"]["tool_errors"] == 3
            assert data["fixed"]["tool_errors"] == 0
            assert len(data["fixed_spans"]) > 0
    finally:
        server.shutdown()
        server.server_close()

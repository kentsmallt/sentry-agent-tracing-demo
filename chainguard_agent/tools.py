"""SRE & RPC diagnostic tools for ChainGuard Agent.

Demonstrates two real-world tool failure modes that Sentry Agent Tracing exposes:
1. Unnormalized parameter alias causing silent retry loops (InvalidChainAliasError).
2. Unbounded raw log payloads causing multi-turn token bloat.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from typing import Any


class InvalidChainAliasError(ValueError):
    """Raised when a caller passes a non-canonical chain identifier."""


CHAIN_ALIASES: dict[str, str] = {
    "bsc": "bsc",
    "bsc-mainnet": "bsc",
    "bnb": "bsc",
    "bnb-smart-chain": "bsc",
    "eth": "ethereum",
    "eth-mainnet": "ethereum",
    "ethereum": "ethereum",
    "sol": "solana",
    "sol-mainnet": "solana",
    "solana": "solana",
}

TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "name": "fetch_rpc_metrics",
        "description": "Fetch p95 latency, error rate, and block lag for a blockchain RPC cluster.",
        "parameters": {
            "type": "object",
            "properties": {
                "chain": {"type": "string", "description": "Canonical chain name: bsc, ethereum, or solana"},
                "window_minutes": {"type": "integer", "default": 15},
            },
            "required": ["chain"],
        },
    },
    {
        "name": "query_recent_logs",
        "description": "Query recent gateway error logs for an RPC cluster.",
        "parameters": {
            "type": "object",
            "properties": {
                "service": {"type": "string"},
                "limit": {"type": "integer", "default": 80},
            },
            "required": ["service"],
        },
    },
    {
        "name": "check_mempool_backlog",
        "description": "Inspect pending transaction queue depth and gas-oracle staleness.",
        "parameters": {
            "type": "object",
            "properties": {"chain": {"type": "string"}},
            "required": ["chain"],
        },
    },
    {
        "name": "lookup_runbook",
        "description": "Look up internal SRE failover runbook steps for an error signature.",
        "parameters": {
            "type": "object",
            "properties": {"error_code": {"type": "string"}},
            "required": ["error_code"],
        },
    },
    {
        "name": "verify_failover_plan",
        "description": "Validate that proposed RPC failover weights meet quorum and SLO guardrails.",
        "parameters": {
            "type": "object",
            "properties": {
                "primary_pool": {"type": "string"},
                "fallback_pool": {"type": "string"},
                "traffic_shift_pct": {"type": "integer"},
            },
            "required": ["primary_pool", "fallback_pool", "traffic_shift_pct"],
        },
    },
]


@dataclass
class ToolSuite:
    """Configurable tool suite supporting buggy vs. fixed behavior."""

    profile: str = "fixed"  # "buggy" or "fixed"
    time_scale: float = 1.0  # Use 0.05 in fast unit tests; 1.0 for realistic Sentry waterfalls

    def _sleep(self, seconds: float) -> None:
        if self.time_scale > 0:
            time.sleep(seconds * self.time_scale)

    def execute(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        dispatch = {
            "fetch_rpc_metrics": self.fetch_rpc_metrics,
            "query_recent_logs": self.query_recent_logs,
            "check_mempool_backlog": self.check_mempool_backlog,
            "lookup_runbook": self.lookup_runbook,
            "verify_failover_plan": self.verify_failover_plan,
        }
        if name not in dispatch:
            raise KeyError(f"Unknown tool: {name}")
        return dispatch[name](**arguments)

    def fetch_rpc_metrics(self, chain: str, window_minutes: int = 15) -> dict[str, Any]:
        self._sleep(0.28)
        raw_chain = chain.strip().lower()
        if self.profile == "buggy":
            if raw_chain not in {"bsc", "ethereum", "solana"}:
                raise InvalidChainAliasError(
                    f"Unsupported chain '{chain}'. Expected canonical slug in {{bsc, ethereum, solana}}."
                )
            canonical = raw_chain
        else:
            canonical = CHAIN_ALIASES.get(raw_chain)
            if not canonical:
                raise InvalidChainAliasError(f"Unknown chain alias '{chain}'.")

        return {
            "chain": canonical,
            "window_minutes": window_minutes,
            "primary_pool": f"{canonical}-archive-ap-east-1",
            "fallback_pool": f"{canonical}-archive-eu-central-1",
            "p95_latency_ms": 2840,
            "error_rate_pct": 18.4,
            "block_lag_blocks": 19,
            "healthy_nodes": "2/5",
        }

    def query_recent_logs(self, service: str, limit: int = 80) -> dict[str, Any]:
        self._sleep(0.32)
        if self.profile == "buggy":
            # Anti-pattern: returns 80 verbose raw JSON log records (~4,800 tokens!)
            records = []
            for idx in range(limit):
                code = "RPC_UPSTREAM_504" if idx % 3 != 0 else "WS_SUBSCRIPTION_RESET"
                node = f"bsc-node-0{(idx % 3) + 1}.ap-east-1.internal"
                records.append(
                    {
                        "seq": idx + 1,
                        "timestamp": f"2026-12-20T05:{idx % 60:02d}:12.419Z",
                        "service": service,
                        "node": node,
                        "level": "ERROR",
                        "error_code": code,
                        "upstream_uri": f"https://{node}:8545/v2/jsonrpc",
                        "request_id": f"req_9f8a7c{idx:04d}e21b",
                        "message": (
                            f"Upstream JSON-RPC eth_call timed out after 3000ms on {node}; "
                            f"connection pool exhausted (active=256, waiting=94, retry_attempt=2)"
                        ),
                        "stack_excerpt": (
                            "gateway/proxy.py:214 -> pool/http2.py:118 -> "
                            "transport/tls.py:89: UpstreamReadTimeout"
                        ),
                    }
                )
            return {
                "service": service,
                "mode": "raw_uncompacted",
                "total_records": len(records),
                "records": records,
            }

        # Fixed: tool-side deduplication & structured signature aggregation (~240 tokens)
        return {
            "service": service,
            "mode": "aggregated_signatures",
            "window_records_scanned": limit,
            "top_signatures": [
                {
                    "error_code": "RPC_UPSTREAM_504",
                    "count": 53,
                    "affected_nodes": ["bsc-node-01", "bsc-node-02", "bsc-node-03"],
                    "summary": "eth_call timed out after 3000ms; HTTP/2 connection pool exhausted (256/256 active).",
                    "sample_request_id": "req_9f8a7c0001e21b",
                },
                {
                    "error_code": "WS_SUBSCRIPTION_RESET",
                    "count": 27,
                    "affected_nodes": ["bsc-node-01", "bsc-node-03"],
                    "summary": "WebSocket head subscription reset during 19-block sync lag.",
                    "sample_request_id": "req_9f8a7c0000e21b",
                },
            ],
        }

    def check_mempool_backlog(self, chain: str) -> dict[str, Any]:
        self._sleep(0.24)
        canonical = CHAIN_ALIASES.get(chain.strip().lower(), chain)
        return {
            "chain": canonical,
            "pending_tx_count": 4820,
            "stuck_nonces": 17,
            "gas_oracle_age_sec": 44,
            "severity": "elevated",
        }

    def lookup_runbook(self, error_code: str) -> dict[str, Any]:
        self._sleep(0.22)
        return {
            "runbook_id": "RB-RPC-504-FAILOVER",
            "error_code": error_code,
            "steps": [
                "Shift 80% of read traffic from ap-east-1 archive pool to eu-central-1 fallback pool.",
                "Drain and recycle HTTP/2 connection pools on bsc-node-01..03.",
                "Keep 20% canary traffic until block_lag_blocks <= 2 for 5 consecutive minutes.",
            ],
            "max_safe_shift_pct": 85,
        }

    def verify_failover_plan(
        self,
        primary_pool: str,
        fallback_pool: str,
        traffic_shift_pct: int,
    ) -> dict[str, Any]:
        self._sleep(0.18)
        approved = 50 <= traffic_shift_pct <= 85 and primary_pool != fallback_pool
        return {
            "approved": approved,
            "primary_pool": primary_pool,
            "fallback_pool": fallback_pool,
            "traffic_shift_pct": traffic_shift_pct,
            "estimated_p95_after_ms": 145 if approved else 2400,
            "guardrail_check": "PASS (quorum healthy, eu-central-1 headroom 62%)" if approved else "FAIL",
        }


def serialize_tool_result(result: dict[str, Any]) -> str:
    return json.dumps(result, separators=(",", ":"))

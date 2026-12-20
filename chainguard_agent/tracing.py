"""Sentry 3.x Agent Tracing helpers and in-memory span capture transport.

Implements Sentry's official Python SDK 3.x manual instrumentation spec:
- Span hierarchy: gen_ai.invoke_agent -> sibling gen_ai.chat & gen_ai.execute_tool
- Message schema: [{"role": ..., "parts": [{"type": "text"|"reasoning"|"tool_call"|"tool_call_response", ...}]}]
- Conversations: sentry_sdk.ai.set_conversation_id() + sentry_sdk.set_user()
- Tool errors: span.status = "error", error.type, sentry.status.message
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from typing import Any

import sentry_sdk
import sentry_sdk.ai
from sentry_sdk.transport import Transport


# Indicative per-1M token pricing (USD) for cost attribution comparisons.
# Matches Sentry's model cost model for gpt-4o-mini / Qwen-2.5-72B class models.
MODEL_PRICING_PER_1M: dict[str, dict[str, float]] = {
    "gpt-4o-mini": {"input": 0.15, "cached_input": 0.075, "output": 0.60},
    "gpt-4o": {"input": 2.50, "cached_input": 1.25, "output": 10.00},
    "qwen/qwen-2.5-72b-instruct": {"input": 0.35, "cached_input": 0.175, "output": 0.40},
    "deepseek/deepseek-r1": {"input": 0.55, "cached_input": 0.14, "output": 2.19},
}


def estimate_cost_usd(
    model: str,
    input_tokens: int,
    output_tokens: int,
    cached_input_tokens: int = 0,
) -> float:
    """Estimate USD cost accounting for prompt-cache discounts."""
    rates = MODEL_PRICING_PER_1M.get(
        model,
        {"input": 0.35, "cached_input": 0.175, "output": 0.40},
    )
    uncached = max(0, input_tokens - cached_input_tokens)
    cost = (
        (uncached / 1_000_000) * rates["input"]
        + (cached_input_tokens / 1_000_000) * rates["cached_input"]
        + (output_tokens / 1_000_000) * rates["output"]
    )
    return round(cost, 6)


@dataclass
class CapturedSpan:
    """Normalized representation of a Sentry 3.x streamed span item."""

    span_id: str
    trace_id: str
    parent_span_id: str | None
    name: str
    status: str
    start_timestamp: float
    end_timestamp: float
    attributes: dict[str, Any] = field(default_factory=dict)

    @property
    def op(self) -> str:
        return str(self.attributes.get("sentry.op", ""))

    @property
    def duration_ms(self) -> float:
        return round(max(0.0, (self.end_timestamp - self.start_timestamp) * 1000.0), 2)


class InMemorySpanTransport(Transport):
    """Sentry Transport that captures real 3.x span envelopes in memory.

    Used by automated tests and offline demos so every emitted span can be
    inspected and validated without requiring network access.
    """

    def __init__(self) -> None:
        self.spans: list[CapturedSpan] = []
        self.envelope_count: int = 0

    def capture_envelope(self, envelope: Any) -> None:
        self.envelope_count += 1
        for item in envelope:
            if item.headers.get("type") != "span":
                continue
            payload = json.loads(item.get_bytes().decode("utf-8", "replace"))
            raw_items = payload.get("items", [payload])
            for raw in raw_items:
                attrs: dict[str, Any] = {}
                for k, v in (raw.get("attributes") or {}).items():
                    attrs[k] = v.get("value") if isinstance(v, dict) and "value" in v else v
                self.spans.append(
                    CapturedSpan(
                        span_id=str(raw.get("span_id", "")),
                        trace_id=str(raw.get("trace_id", "")),
                        parent_span_id=raw.get("parent_span_id"),
                        name=str(raw.get("name", "")),
                        status=str(raw.get("status", "ok")),
                        start_timestamp=float(raw.get("start_timestamp", 0.0)),
                        end_timestamp=float(raw.get("end_timestamp", 0.0)),
                        attributes=attrs,
                    )
                )

    def flush(self, timeout: float, callback: Any = None) -> None:
        return None

    def kill(self) -> None:
        return None


def init_sentry_tracing(
    dsn: str | None = None,
    *,
    environment: str | None = None,
    transport: Transport | None = None,
    release: str = "chainguard-sre@1.0.0",
) -> InMemorySpanTransport | None:
    """Initialize Sentry SDK 3.x for Agent Tracing.

    If no DSN is provided and no custom transport is passed, attaches an
    InMemorySpanTransport with a synthetic DSN so real Sentry 3.x span
    envelopes are still constructed and verifiable locally.
    """
    resolved_dsn = dsn if dsn is not None else os.getenv("SENTRY_DSN", "").strip()
    env = environment or os.getenv("SENTRY_ENVIRONMENT", "development")

    local_capture: InMemorySpanTransport | None = None
    active_transport = transport
    if active_transport is None and not resolved_dsn:
        local_capture = InMemorySpanTransport()
        active_transport = local_capture
        resolved_dsn = "https://public@local.ingest.sentry.io/1"

    sentry_sdk.init(
        dsn=resolved_dsn,
        environment=env,
        release=release,
        traces_sample_rate=1.0,
        data_collection={"gen_ai": {"inputs": True, "outputs": True}},
        transport=active_transport,
    )
    return local_capture


def set_conversation_context(
    conversation_id: str,
    *,
    user_id: str = "oncall-sre-01",
    username: str = "kent-sre",
) -> None:
    """Bind conversation ID and user identity for Sentry's Conversations view."""
    sentry_sdk.set_user({"id": user_id, "username": username})
    sentry_sdk.ai.set_conversation_id(conversation_id)

"""Automated verification of Sentry 3.1.0 Agent Tracing spans and Before/After gains."""

from __future__ import annotations

import json

from chainguard_agent.agent import ChainGuardRunner
from chainguard_agent.benchmark import run_comparison
from chainguard_agent.tracing import InMemorySpanTransport, init_sentry_tracing


def test_buggy_profile_emits_valid_sentry_spans_and_captures_tool_errors() -> None:
    transport = InMemorySpanTransport()
    init_sentry_tracing(dsn="https://public@test.ingest.sentry.io/1", transport=transport)

    report = ChainGuardRunner(profile="buggy", mode="replay", time_scale=0.02).run_incident(
        conversation_id="conv_test_buggy_001"
    )

    assert report.tool_errors == 3
    assert report.llm_calls == 7
    assert report.cached_input_tokens == 0

    ops = [s.op for s in transport.spans]
    assert ops.count("gen_ai.invoke_agent") == 2
    assert len(set(report.trace_ids)) == 2
    assert ops.count("gen_ai.chat") == 7
    assert ops.count("gen_ai.execute_tool") == 8

    # Every AI span must share the exact conversation ID for Sentry Conversations view
    for span in transport.spans:
        assert span.attributes.get("gen_ai.conversation.id") == "conv_test_buggy_001"
        assert span.attributes.get("user.id") == "oncall-sre-01"

    # Verify failed tool spans carry status="error", error.type, and arguments
    error_tools = [s for s in transport.spans if s.op == "gen_ai.execute_tool" and s.status == "error"]
    assert len(error_tools) == 3
    for err_span in error_tools:
        assert err_span.name == "execute_tool fetch_rpc_metrics"
        assert err_span.attributes.get("error.type") == "InvalidChainAliasError"
        assert "bsc-mainnet" in str(err_span.attributes.get("gen_ai.tool.call.arguments"))

    # Verify chat spans follow Sentry {role, parts} schema with reasoning + usage attributes
    chat_spans = [s for s in transport.spans if s.op == "gen_ai.chat"]
    for cs in chat_spans:
        assert cs.attributes.get("gen_ai.operation.name") == "chat"
        assert cs.attributes.get("gen_ai.usage.input_tokens", 0) > 0
        assert cs.attributes.get("gen_ai.usage.output_tokens", 0) > 0
        out_msgs = json.loads(cs.attributes["gen_ai.output.messages"])
        assert out_msgs[0]["role"] == "assistant"
        assert isinstance(out_msgs[0]["parts"], list)


def test_fixed_profile_eliminates_errors_bloat_and_enables_parallel_spans() -> None:
    transport = InMemorySpanTransport()
    init_sentry_tracing(dsn="https://public@test.ingest.sentry.io/1", transport=transport)

    report = ChainGuardRunner(profile="fixed", mode="replay", time_scale=0.05).run_incident(
        conversation_id="conv_test_fixed_001"
    )

    assert report.tool_errors == 0
    assert report.llm_calls == 4
    assert report.cached_input_tokens > 0
    assert report.cache_hit_rate_pct > 15.0

    agent_spans = [s for s in transport.spans if s.op == "gen_ai.invoke_agent"]
    assert len(agent_spans) == 2
    triage_agent = next(s for s in agent_spans if s.attributes.get("gen_ai.agent.name") == "Triage Coordinator")

    # All 4 parallel tool spans under Triage Coordinator must attach to the agent span as children
    triage_tools = [
        s for s in transport.spans
        if s.op == "gen_ai.execute_tool" and s.parent_span_id == triage_agent.span_id
    ]
    assert len(triage_tools) == 4
    assert all(t.status == "ok" for t in triage_tools)

    # Confirm concurrency: parallel tools overlap in time (wall span < sum of individual durations)
    total_tool_dur = sum(t.duration_ms for t in triage_tools)
    wall_start = min(t.start_timestamp for t in triage_tools)
    wall_end = max(t.end_timestamp for t in triage_tools)
    wall_ms = (wall_end - wall_start) * 1000.0
    assert wall_ms < total_tool_dur * 0.75


def test_before_vs_after_comparison_metrics() -> None:
    comp = run_comparison(dsn=None, mode="replay", time_scale=0.05)
    deltas = comp.summary_deltas()

    assert deltas["tool_errors_before"] == 3
    assert deltas["tool_errors_after"] == 0
    assert deltas["token_reduction_pct"] > 75.0
    assert deltas["cost_reduction_pct"] > 70.0
    assert deltas["latency_reduction_pct"] > 45.0
    assert deltas["cache_hit_before_pct"] == 0.0
    assert deltas["cache_hit_after_pct"] > 15.0

    md = comp.to_markdown_table()
    assert "| End-to-End Latency |" in md
    assert "100% errors eliminated" in md

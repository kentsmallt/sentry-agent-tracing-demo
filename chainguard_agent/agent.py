"""ChainGuard SRE Multi-Agent Runner instrumented with Sentry 3.x Agent Tracing.

Executes a two-turn on-call Conversation across two specialized agents:
  Turn 1 -> "Triage Coordinator"   (diagnoses BSC RPC 504 incident via 4 tools)
  Turn 2 -> "Remediation Verifier" (validates the 80% traffic failover plan)

Both turns share one Sentry conversation ID (gen_ai.conversation.id) so the
entire multi-agent session replays cleanly in Explore -> Agents -> Conversations.
"""

from __future__ import annotations

import json
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

import sentry_sdk

from .llm import LiveOpenAIClient, ModelTurnResult, ReplayLLMClient
from .tools import TOOL_DEFINITIONS, ToolSuite, serialize_tool_result
from .tracing import estimate_cost_usd, set_conversation_context


PIPELINE_NAME = "chainguard-sre-incident-triage"

STATIC_TRIAGE_SYSTEM_PROMPT = (
    "You are ChainGuard Triage Coordinator, an on-call Web3 & RPC SRE agent. "
    "Investigate elevated JSON-RPC 504 errors by gathering cluster metrics, recent error logs, "
    "mempool backlog, and the official failover runbook. Always cite concrete metrics, "
    "root-cause hypotheses, and a safe traffic-shift recommendation."
)

STATIC_VERIFIER_SYSTEM_PROMPT = (
    "You are ChainGuard Remediation Verifier. Validate the proposed RPC failover plan "
    "against quorum and SLO guardrails using verify_failover_plan before issuing final sign-off."
)


@dataclass
class AgentRunReport:
    profile: str
    mode: str
    model: str
    conversation_id: str
    trace_ids: list[str] = field(default_factory=list)
    total_latency_ms: float = 0.0
    llm_calls: int = 0
    tool_calls: int = 0
    tool_errors: int = 0
    input_tokens: int = 0
    cached_input_tokens: int = 0
    output_tokens: int = 0
    reasoning_tokens: int = 0
    total_tokens: int = 0
    estimated_cost_usd: float = 0.0
    triage_summary: str = ""
    verification_summary: str = ""

    @property
    def cache_hit_rate_pct(self) -> float:
        if self.input_tokens <= 0:
            return 0.0
        return round((self.cached_input_tokens / self.input_tokens) * 100.0, 1)

    @property
    def tool_error_rate_pct(self) -> float:
        if self.tool_calls <= 0:
            return 0.0
        return round((self.tool_errors / self.tool_calls) * 100.0, 1)

    def to_dict(self) -> dict[str, Any]:
        return {
            "profile": self.profile,
            "mode": self.mode,
            "model": self.model,
            "conversation_id": self.conversation_id,
            "trace_ids": self.trace_ids,
            "total_latency_ms": self.total_latency_ms,
            "llm_calls": self.llm_calls,
            "tool_calls": self.tool_calls,
            "tool_errors": self.tool_errors,
            "tool_error_rate_pct": self.tool_error_rate_pct,
            "input_tokens": self.input_tokens,
            "cached_input_tokens": self.cached_input_tokens,
            "cache_hit_rate_pct": self.cache_hit_rate_pct,
            "output_tokens": self.output_tokens,
            "reasoning_tokens": self.reasoning_tokens,
            "total_tokens": self.total_tokens,
            "estimated_cost_usd": self.estimated_cost_usd,
            "triage_summary": self.triage_summary,
            "verification_summary": self.verification_summary,
        }


class ChainGuardRunner:
    """Runs the ChainGuard multi-agent incident triage workflow with Sentry spans."""

    def __init__(
        self,
        *,
        profile: str = "fixed",
        mode: str = "replay",
        model: str = "qwen/qwen-2.5-72b-instruct",
        time_scale: float = 1.0,
    ) -> None:
        if profile not in {"buggy", "fixed"}:
            raise ValueError("profile must be 'buggy' or 'fixed'")
        if mode not in {"replay", "live"}:
            raise ValueError("mode must be 'replay' or 'live'")
        self.profile = profile
        self.mode = mode
        self.model = model
        self.tools = ToolSuite(profile=profile, time_scale=time_scale)
        self.llm = (
            ReplayLLMClient(model=model, time_scale=time_scale)
            if mode == "replay"
            else LiveOpenAIClient(model=model)
        )

    def _system_prompt(self, base: str, step_idx: int) -> str:
        if self.profile == "buggy":
            # Bug #3: Injecting a per-call ISO timestamp into system instructions busts prompt caching!
            ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
            return f"{base} [request_ts={ts} step={step_idx}]"
        return base

    def _traced_chat(
        self,
        *,
        agent_name: str,
        system_instructions: str,
        messages: list[dict[str, Any]],
        step_plan: dict[str, Any],
        report: AgentRunReport,
    ) -> tuple[ModelTurnResult, dict[str, Any]]:
        """Execute one LLM request inside a Sentry gen_ai.chat span."""
        with sentry_sdk.start_span(
            name=f"chat {self.llm.model}",
            attributes={
                "sentry.op": "gen_ai.chat",
                "gen_ai.operation.name": "chat",
                "gen_ai.provider.name": self.llm.provider,
                "gen_ai.request.model": self.llm.model,
                "gen_ai.agent.name": agent_name,
                "gen_ai.pipeline.name": PIPELINE_NAME,
                "gen_ai.system_instructions": system_instructions,
                "gen_ai.tool.definitions": json.dumps(TOOL_DEFINITIONS),
                "gen_ai.input.messages": json.dumps(messages),
                "gen_ai.request.temperature": 0.1,
            },
        ) as span:
            res = self.llm.complete(
                system_instructions=system_instructions,
                messages=messages,
                tools=TOOL_DEFINITIONS,
                step_plan=step_plan,
            )

            parts: list[dict[str, Any]] = []
            if res.reasoning:
                parts.append({"type": "reasoning", "content": res.reasoning})
            if res.text:
                parts.append({"type": "text", "content": res.text})
            for tc in res.tool_calls:
                parts.append(
                    {
                        "type": "tool_call",
                        "id": tc["id"],
                        "name": tc["name"],
                        "arguments": tc["arguments"],
                    }
                )
            assistant_msg = {"role": "assistant", "parts": parts}

            span.set_attribute("gen_ai.response.model", res.model_responded)
            span.set_attribute("gen_ai.response.id", res.response_id)
            span.set_attribute("gen_ai.output.messages", json.dumps([assistant_msg]))
            span.set_attribute("gen_ai.response.finish_reasons", json.dumps([res.finish_reason]))
            span.set_attribute("gen_ai.usage.input_tokens", res.input_tokens)
            if res.cached_input_tokens > 0:
                span.set_attribute("gen_ai.usage.cache_read.input_tokens", res.cached_input_tokens)
            span.set_attribute("gen_ai.usage.output_tokens", res.output_tokens)
            if res.reasoning_tokens > 0:
                span.set_attribute("gen_ai.usage.reasoning.output_tokens", res.reasoning_tokens)
            span.set_attribute("gen_ai.usage.total_tokens", res.input_tokens + res.output_tokens)

            report.llm_calls += 1
            report.input_tokens += res.input_tokens
            report.cached_input_tokens += res.cached_input_tokens
            report.output_tokens += res.output_tokens
            report.reasoning_tokens += res.reasoning_tokens
            report.total_tokens += res.input_tokens + res.output_tokens
            report.estimated_cost_usd = round(
                report.estimated_cost_usd
                + estimate_cost_usd(
                    self.llm.model,
                    res.input_tokens,
                    res.output_tokens,
                    res.cached_input_tokens,
                ),
                6,
            )
            return res, assistant_msg

    def _traced_tool(
        self,
        *,
        agent_name: str,
        tool_call: dict[str, Any],
        report: AgentRunReport,
    ) -> dict[str, Any]:
        """Execute one tool call inside a Sentry gen_ai.execute_tool span."""
        name = tool_call["name"]
        args = tool_call["arguments"]
        call_id = tool_call["id"]
        desc = next((t["description"] for t in TOOL_DEFINITIONS if t["name"] == name), "")

        report.tool_calls += 1
        with sentry_sdk.start_span(
            name=f"execute_tool {name}",
            attributes={
                "sentry.op": "gen_ai.execute_tool",
                "gen_ai.operation.name": "execute_tool",
                "gen_ai.agent.name": agent_name,
                "gen_ai.pipeline.name": PIPELINE_NAME,
                "gen_ai.tool.name": name,
                "gen_ai.tool.description": desc,
                "gen_ai.tool.call.arguments": json.dumps(args),
            },
        ) as span:
            try:
                output = self.tools.execute(name, args)
                serialized = serialize_tool_result(output)
                span.set_attribute("gen_ai.tool.call.result", serialized)
            except Exception as exc:
                report.tool_errors += 1
                span.status = "error"
                span.set_attribute("error.type", type(exc).__name__)
                span.set_attribute("sentry.status.message", repr(exc))
                # In buggy mode, the agent swallows the structured error into a vague string
                # that causes blind retries instead of fixing the parameter!
                err_payload = (
                    {"error": "tool_execution_failed"}
                    if self.profile == "buggy"
                    else {"error": type(exc).__name__, "detail": str(exc)}
                )
                serialized = serialize_tool_result(err_payload)
                span.set_attribute("gen_ai.tool.call.result", serialized)

        return {
            "role": "tool",
            "parts": [
                {
                    "type": "tool_call_response",
                    "id": call_id,
                    "name": name,
                    "content": serialized,
                }
            ],
        }

    def _run_tools_parallel(
        self,
        *,
        agent_name: str,
        tool_calls: list[dict[str, Any]],
        report: AgentRunReport,
    ) -> list[dict[str, Any]]:
        """Run independent tools concurrently while preserving Sentry span context."""
        def _invoke(tc: dict[str, Any]) -> dict[str, Any]:
            # Fork the current scope per worker thread so sibling tool spans all attach
            # cleanly to the parent gen_ai.invoke_agent span in parallel.
            with sentry_sdk.new_scope():
                return self._traced_tool(agent_name=agent_name, tool_call=tc, report=report)

        with ThreadPoolExecutor(max_workers=len(tool_calls)) as pool:
            futures = [pool.submit(_invoke, tc) for tc in tool_calls]
            return [f.result() for f in futures]

    def _run_triage_turn(
        self,
        *,
        incident_prompt: str,
        conversation_history: list[dict[str, Any]],
        report: AgentRunReport,
    ) -> str:
        agent_name = "Triage Coordinator"
        user_msg = {"role": "user", "parts": [{"type": "text", "content": incident_prompt}]}
        conversation_history.append(user_msg)

        triage_in_start = report.input_tokens
        triage_out_start = report.output_tokens
        # Start a fresh Sentry trace ID for each agent turn while preserving conversation_id
        sentry_sdk.get_isolation_scope().set_new_propagation_context()

        with sentry_sdk.start_span(
            name=f"invoke_agent {agent_name}",
            attributes={
                "sentry.op": "gen_ai.invoke_agent",
                "gen_ai.operation.name": "invoke_agent",
                "gen_ai.agent.name": agent_name,
                "gen_ai.pipeline.name": PIPELINE_NAME,
                "gen_ai.system_instructions": STATIC_TRIAGE_SYSTEM_PROMPT,
                "gen_ai.tool.definitions": json.dumps(TOOL_DEFINITIONS),
                "gen_ai.input.messages": json.dumps([user_msg]),
            },
        ) as agent_span:
            if getattr(agent_span, "trace_id", None):
                report.trace_ids.append(agent_span.trace_id)

            if self.profile == "buggy":
                steps = [
                    {
                        "reasoning": "Incident mentions bsc-mainnet 504 spike. Querying RPC metrics and recent logs first.",
                        "tool_calls": [
                            {"id": "call_b1", "name": "fetch_rpc_metrics", "arguments": {"chain": "bsc-mainnet", "window_minutes": 15}},
                            {"id": "call_b2", "name": "query_recent_logs", "arguments": {"service": "bsc-rpc-gateway", "limit": 80}},
                        ],
                    },
                    {
                        "reasoning": "fetch_rpc_metrics returned vague tool_execution_failed. Retrying with same bsc-mainnet slug in case of transient flake.",
                        "tool_calls": [
                            {"id": "call_b3", "name": "fetch_rpc_metrics", "arguments": {"chain": "bsc-mainnet", "window_minutes": 15}},
                        ],
                    },
                    {
                        "reasoning": "Still failing. Retrying bsc-mainnet once more and checking mempool backlog serially.",
                        "tool_calls": [
                            {"id": "call_b4", "name": "fetch_rpc_metrics", "arguments": {"chain": "bsc-mainnet", "window_minutes": 15}},
                            {"id": "call_b5", "name": "check_mempool_backlog", "arguments": {"chain": "bsc"}},
                        ],
                    },
                    {
                        "reasoning": "Switching chain parameter from bsc-mainnet to canonical 'bsc' and looking up runbook.",
                        "tool_calls": [
                            {"id": "call_b6", "name": "fetch_rpc_metrics", "arguments": {"chain": "bsc", "window_minutes": 15}},
                            {"id": "call_b7", "name": "lookup_runbook", "arguments": {"error_code": "RPC_UPSTREAM_504"}},
                        ],
                    },
                    {
                        "reasoning": "All diagnostics collected after 3 failed retries. Synthesizing root cause and 80% eu-central-1 failover plan.",
                        "text": (
                            "Root cause: bsc-archive-ap-east-1 HTTP/2 connection pool exhaustion (256/256 active) "
                            "driving 18.4% error rate, 2,840ms p95 latency, and 19-block lag. "
                            "Recommendation: Execute RB-RPC-504-FAILOVER — shift 80% read traffic to "
                            "bsc-archive-eu-central-1 and recycle ap-east-1 pools."
                        ),
                    },
                ]
                final_text = ""
                for idx, plan in enumerate(steps, start=1):
                    res, assistant_msg = self._traced_chat(
                        agent_name=agent_name,
                        system_instructions=self._system_prompt(STATIC_TRIAGE_SYSTEM_PROMPT, idx),
                        messages=conversation_history,
                        step_plan=plan,
                        report=report,
                    )
                    conversation_history.append(assistant_msg)
                    if res.tool_calls:
                        # Buggy: executes tools strictly serially
                        for tc in res.tool_calls:
                            tool_msg = self._traced_tool(agent_name=agent_name, tool_call=tc, report=report)
                            conversation_history.append(tool_msg)
                    else:
                        final_text = res.text
                        break
            else:
                # Fixed: single parallel diagnostic fan-out with alias canonicalization & compacted logs
                steps = [
                    {
                        "reasoning": "Fan out all four independent read diagnostics in parallel; fetch_rpc_metrics now canonicalizes bsc-mainnet -> bsc.",
                        "tool_calls": [
                            {"id": "call_f1", "name": "fetch_rpc_metrics", "arguments": {"chain": "bsc-mainnet", "window_minutes": 15}},
                            {"id": "call_f2", "name": "query_recent_logs", "arguments": {"service": "bsc-rpc-gateway", "limit": 80}},
                            {"id": "call_f3", "name": "check_mempool_backlog", "arguments": {"chain": "bsc"}},
                            {"id": "call_f4", "name": "lookup_runbook", "arguments": {"error_code": "RPC_UPSTREAM_504"}},
                        ],
                    },
                    {
                        "reasoning": "Zero tool errors and compact aggregated logs received in 1 round-trip. Ready to issue triage report.",
                        "text": (
                            "Root cause: bsc-archive-ap-east-1 HTTP/2 connection pool exhaustion (256/256 active) "
                            "causing 18.4% 504 rate, 2,840ms p95 latency, and 19-block lag (4,820 pending txs). "
                            "Recommendation: Execute RB-RPC-504-FAILOVER — shift 80% read traffic to "
                            "bsc-archive-eu-central-1 and recycle ap-east-1 pools."
                        ),
                    },
                ]
                final_text = ""
                for idx, plan in enumerate(steps, start=1):
                    res, assistant_msg = self._traced_chat(
                        agent_name=agent_name,
                        system_instructions=self._system_prompt(STATIC_TRIAGE_SYSTEM_PROMPT, idx),
                        messages=conversation_history,
                        step_plan=plan,
                        report=report,
                    )
                    conversation_history.append(assistant_msg)
                    if res.tool_calls:
                        tool_msgs = self._run_tools_parallel(
                            agent_name=agent_name,
                            tool_calls=res.tool_calls,
                            report=report,
                        )
                        conversation_history.extend(tool_msgs)
                    else:
                        final_text = res.text
                        break

            agent_span.set_attribute(
                "gen_ai.output.messages",
                json.dumps([{"role": "assistant", "parts": [{"type": "text", "content": final_text}]}]),
            )
            agent_span.set_attribute("gen_ai.usage.input_tokens", report.input_tokens - triage_in_start)
            agent_span.set_attribute("gen_ai.usage.output_tokens", report.output_tokens - triage_out_start)
            agent_span.set_attribute(
                "gen_ai.usage.total_tokens",
                (report.input_tokens - triage_in_start) + (report.output_tokens - triage_out_start),
            )
            return final_text

    def _run_verifier_turn(
        self,
        *,
        triage_summary: str,
        conversation_history: list[dict[str, Any]],
        report: AgentRunReport,
    ) -> str:
        agent_name = "Remediation Verifier"
        followup_prompt = (
            "Verify the proposed 80% traffic shift from bsc-archive-ap-east-1 to "
            "bsc-archive-eu-central-1 against SLO guardrails and confirm sign-off."
        )
        user_msg = {"role": "user", "parts": [{"type": "text", "content": followup_prompt}]}

        # In fixed mode, hand off only the compact triage summary instead of raw tool history!
        verifier_messages = (
            list(conversation_history) + [user_msg]
            if self.profile == "buggy"
            else [
                {"role": "user", "parts": [{"type": "text", "content": f"Triage summary: {triage_summary}"}]},
                user_msg,
            ]
        )

        ver_in_start = report.input_tokens
        ver_out_start = report.output_tokens
        # Separate trace for Turn 2, still linked in Conversations via gen_ai.conversation.id
        sentry_sdk.get_isolation_scope().set_new_propagation_context()

        with sentry_sdk.start_span(
            name=f"invoke_agent {agent_name}",
            attributes={
                "sentry.op": "gen_ai.invoke_agent",
                "gen_ai.operation.name": "invoke_agent",
                "gen_ai.agent.name": agent_name,
                "gen_ai.pipeline.name": PIPELINE_NAME,
                "gen_ai.system_instructions": STATIC_VERIFIER_SYSTEM_PROMPT,
                "gen_ai.tool.definitions": json.dumps(TOOL_DEFINITIONS),
                "gen_ai.input.messages": json.dumps([user_msg]),
            },
        ) as agent_span:
            if getattr(agent_span, "trace_id", None):
                report.trace_ids.append(agent_span.trace_id)

            steps = [
                {
                    "reasoning": "Validating 80% failover weight against quorum and headroom guardrails.",
                    "tool_calls": [
                        {
                            "id": "call_v1",
                            "name": "verify_failover_plan",
                            "arguments": {
                                "primary_pool": "bsc-archive-ap-east-1",
                                "fallback_pool": "bsc-archive-eu-central-1",
                                "traffic_shift_pct": 80,
                            },
                        }
                    ],
                },
                {
                    "reasoning": "Guardrails passed with 62% fallback headroom and projected 145ms p95.",
                    "text": (
                        "APPROVED: 80% shift to bsc-archive-eu-central-1 passes quorum & SLO guardrails "
                        "(projected p95: 145ms, fallback headroom: 62%). Ready for on-call execution."
                    ),
                },
            ]

            final_text = ""
            for idx, plan in enumerate(steps, start=10):
                res, assistant_msg = self._traced_chat(
                    agent_name=agent_name,
                    system_instructions=self._system_prompt(STATIC_VERIFIER_SYSTEM_PROMPT, idx),
                    messages=verifier_messages,
                    step_plan=plan,
                    report=report,
                )
                verifier_messages.append(assistant_msg)
                if res.tool_calls:
                    for tc in res.tool_calls:
                        tool_msg = self._traced_tool(agent_name=agent_name, tool_call=tc, report=report)
                        verifier_messages.append(tool_msg)
                else:
                    final_text = res.text
                    break

            agent_span.set_attribute(
                "gen_ai.output.messages",
                json.dumps([{"role": "assistant", "parts": [{"type": "text", "content": final_text}]}]),
            )
            agent_span.set_attribute("gen_ai.usage.input_tokens", report.input_tokens - ver_in_start)
            agent_span.set_attribute("gen_ai.usage.output_tokens", report.output_tokens - ver_out_start)
            agent_span.set_attribute(
                "gen_ai.usage.total_tokens",
                (report.input_tokens - ver_in_start) + (report.output_tokens - ver_out_start),
            )
            return final_text

    def run_incident(
        self,
        *,
        incident_prompt: str = (
            "Alert INC-2026-8841: bsc-mainnet JSON-RPC 504 rate spiked to 18.4% in ap-east-1. "
            "Diagnose the root cause and propose a safe failover plan."
        ),
        conversation_id: str | None = None,
    ) -> AgentRunReport:
        conv_id = conversation_id or f"conv_inc8841_{self.profile}_{uuid.uuid4().hex[:8]}"
        set_conversation_context(conv_id)

        report = AgentRunReport(
            profile=self.profile,
            mode=self.mode,
            model=self.llm.model,
            conversation_id=conv_id,
        )
        t0 = time.perf_counter()
        history: list[dict[str, Any]] = []

        report.triage_summary = self._run_triage_turn(
            incident_prompt=incident_prompt,
            conversation_history=history,
            report=report,
        )
        report.verification_summary = self._run_verifier_turn(
            triage_summary=report.triage_summary,
            conversation_history=history,
            report=report,
        )

        report.total_latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        sentry_sdk.flush(timeout=5.0)
        return report

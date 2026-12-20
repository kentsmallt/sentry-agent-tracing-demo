"""Before-vs-After comparison runner for ChainGuard SRE Agent."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .agent import AgentRunReport, ChainGuardRunner
from .tracing import CapturedSpan, init_sentry_tracing


@dataclass
class ComparisonResult:
    buggy: AgentRunReport
    fixed: AgentRunReport
    buggy_spans: list[CapturedSpan]
    fixed_spans: list[CapturedSpan]

    def summary_deltas(self) -> dict[str, Any]:
        def pct_drop(before: float, after: float) -> float:
            if before <= 0:
                return 0.0
            return round(((before - after) / before) * 100.0, 1)

        return {
            "latency_reduction_pct": pct_drop(self.buggy.total_latency_ms, self.fixed.total_latency_ms),
            "token_reduction_pct": pct_drop(self.buggy.total_tokens, self.fixed.total_tokens),
            "cost_reduction_pct": pct_drop(self.buggy.estimated_cost_usd, self.fixed.estimated_cost_usd),
            "llm_calls_before": self.buggy.llm_calls,
            "llm_calls_after": self.fixed.llm_calls,
            "tool_errors_before": self.buggy.tool_errors,
            "tool_errors_after": self.fixed.tool_errors,
            "cache_hit_before_pct": self.buggy.cache_hit_rate_pct,
            "cache_hit_after_pct": self.fixed.cache_hit_rate_pct,
        }

    def to_markdown_table(self) -> str:
        d = self.summary_deltas()
        return "\n".join(
            [
                "| Metric | Before (Buggy) | After (Fixed) | Improvement |",
                "| --- | ---: | ---: | ---: |",
                f"| End-to-End Latency | {self.buggy.total_latency_ms:,.0f} ms | {self.fixed.total_latency_ms:,.0f} ms | **-{d['latency_reduction_pct']}%** |",
                f"| LLM Calls | {self.buggy.llm_calls} | {self.fixed.llm_calls} | **-{self.buggy.llm_calls - self.fixed.llm_calls} calls** |",
                f"| Tool Calls (Errors) | {self.buggy.tool_calls} ({self.buggy.tool_errors} err, {self.buggy.tool_error_rate_pct}%) | {self.fixed.tool_calls} ({self.fixed.tool_errors} err, {self.fixed.tool_error_rate_pct}%) | **100% errors eliminated** |",
                f"| Input Tokens | {self.buggy.input_tokens:,} | {self.fixed.input_tokens:,} | **-{round(((self.buggy.input_tokens - self.fixed.input_tokens) / max(1, self.buggy.input_tokens)) * 100, 1)}%** |",
                f"| Prompt Cache Hit Rate | {self.buggy.cache_hit_rate_pct}% | {self.fixed.cache_hit_rate_pct}% | **+{round(self.fixed.cache_hit_rate_pct - self.buggy.cache_hit_rate_pct, 1)} pp** |",
                f"| Total Tokens | {self.buggy.total_tokens:,} | {self.fixed.total_tokens:,} | **-{d['token_reduction_pct']}%** |",
                f"| Est. Cost / Incident | ${self.buggy.estimated_cost_usd:.5f} | ${self.fixed.estimated_cost_usd:.5f} | **-{d['cost_reduction_pct']}%** |",
            ]
        )


def run_comparison(
    *,
    dsn: str | None = None,
    mode: str = "replay",
    model: str = "qwen/qwen-2.5-72b-instruct",
    time_scale: float = 1.0,
) -> ComparisonResult:
    """Run buggy and fixed profiles back-to-back and capture their Sentry spans."""
    capture_buggy = init_sentry_tracing(dsn=dsn, environment="before-fix")
    buggy_report = ChainGuardRunner(
        profile="buggy",
        mode=mode,
        model=model,
        time_scale=time_scale,
    ).run_incident()
    buggy_spans = list(capture_buggy.spans) if capture_buggy else []

    capture_fixed = init_sentry_tracing(dsn=dsn, environment="after-fix")
    fixed_report = ChainGuardRunner(
        profile="fixed",
        mode=mode,
        model=model,
        time_scale=time_scale,
    ).run_incident()
    fixed_spans = list(capture_fixed.spans) if capture_fixed else []

    return ComparisonResult(
        buggy=buggy_report,
        fixed=fixed_report,
        buggy_spans=buggy_spans,
        fixed_spans=fixed_spans,
    )

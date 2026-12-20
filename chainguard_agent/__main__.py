"""CLI entry point for ChainGuard SRE Agent Tracing Demo."""

from __future__ import annotations

import argparse
import json
import os
import sys

from .agent import ChainGuardRunner
from .benchmark import run_comparison
from .tracing import init_sentry_tracing
from .web_demo import serve_web_demo


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="chainguard",
        description="ChainGuard SRE — Multi-Agent Incident Triage with Sentry 3.x Agent Tracing",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    run_p = sub.add_parser("run", help="Run a single incident triage conversation (buggy or fixed)")
    run_p.add_argument("--profile", choices=["buggy", "fixed"], default="fixed")
    run_p.add_argument("--mode", choices=["replay", "live"], default="replay")
    run_p.add_argument("--model", default=os.getenv("LLM_MODEL", "qwen/qwen-2.5-72b-instruct"))
    run_p.add_argument("--time-scale", type=float, default=1.0)
    run_p.add_argument("--json", action="store_true", dest="as_json")

    cmp_p = sub.add_parser("compare", help="Run buggy vs. fixed side-by-side and print delta table")
    cmp_p.add_argument("--mode", choices=["replay", "live"], default="replay")
    cmp_p.add_argument("--model", default=os.getenv("LLM_MODEL", "qwen/qwen-2.5-72b-instruct"))
    cmp_p.add_argument("--time-scale", type=float, default=1.0)
    cmp_p.add_argument("--json", action="store_true", dest="as_json")

    web_p = sub.add_parser("web", help="Launch interactive local web demo UI")
    web_p.add_argument("--host", default="127.0.0.1")
    web_p.add_argument("--port", type=int, default=8765)

    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    dsn = os.getenv("SENTRY_DSN", "").strip() or None

    if args.command == "run":
        capture = init_sentry_tracing(dsn=dsn, environment=f"cli-{args.profile}")
        report = ChainGuardRunner(
            profile=args.profile,
            mode=args.mode,
            model=args.model,
            time_scale=args.time_scale,
        ).run_incident()
        if args.as_json:
            print(json.dumps(report.to_dict(), indent=2))
        else:
            target = "LIVE Sentry DSN" if dsn else f"local InMemorySpanTransport ({len(capture.spans) if capture else 0} spans)"
            print(f"[ChainGuard SRE] profile={report.profile} mode={report.mode} model={report.model}")
            print(f"Tracing target : {target}")
            print(f"Conversation ID: {report.conversation_id}")
            print(f"Latency        : {report.total_latency_ms:,.1f} ms")
            print(f"LLM calls      : {report.llm_calls} | Tool calls: {report.tool_calls} (errors: {report.tool_errors})")
            print(f"Tokens         : in={report.input_tokens:,} (cached={report.cached_input_tokens:,}, {report.cache_hit_rate_pct}%) out={report.output_tokens:,} total={report.total_tokens:,}")
            print(f"Est. cost      : ${report.estimated_cost_usd:.5f}")
            print(f"Triage         : {report.triage_summary}")
            print(f"Verifier       : {report.verification_summary}")
        return 0

    if args.command == "compare":
        comp = run_comparison(dsn=dsn, mode=args.mode, model=args.model, time_scale=args.time_scale)
        if args.as_json:
            print(
                json.dumps(
                    {
                        "buggy": comp.buggy.to_dict(),
                        "fixed": comp.fixed.to_dict(),
                        "deltas": comp.summary_deltas(),
                    },
                    indent=2,
                )
            )
        else:
            print(comp.to_markdown_table())
            print()
            print(f"Buggy conversation : {comp.buggy.conversation_id} (traces: {', '.join(comp.buggy.trace_ids)})")
            print(f"Fixed conversation : {comp.fixed.conversation_id} (traces: {', '.join(comp.fixed.trace_ids)})")
        return 0

    if args.command == "web":
        serve_web_demo(host=args.host, port=args.port)
        return 0

    return 1


if __name__ == "__main__":
    sys.exit(main())

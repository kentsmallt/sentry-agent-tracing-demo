---
title: "How Sentry Agent Tracing Caught a 96% Token Leak and 3 Silent Tool Failures in My On-Call SRE Agent"
published: true
tags: devchallenge, sentrychallenge, ai, observability
---

*This is a submission for the [Sentry Agent Tracing Challenge](https://dev.to/challenges/sentry-2026-12-02)*

## What I Built

**ChainGuard SRE** is a two-agent on-call incident triage system built for Web3 & blockchain RPC infrastructure teams. When an alert fires (for example, `INC-2026-8841: bsc-mainnet JSON-RPC 504 rate spiked to 18.4% in ap-east-1`), ChainGuard runs a two-turn, multi-agent workflow:

1. **Triage Coordinator** — investigates cluster metrics (`fetch_rpc_metrics`), gateway error logs (`query_recent_logs`), pending transaction queues (`check_mempool_backlog`), and internal failover procedures (`lookup_runbook`), then drafts a concrete root-cause summary and traffic-shift recommendation.
2. **Remediation Verifier** — receives the triage handoff in Turn 2, validates the proposed 80% traffic shift against quorum and SLO guardrails (`verify_failover_plan`), and issues final sign-off.

It runs on an open-source Python harness targeting an open-weight model (**`qwen/qwen-2.5-72b-instruct`** via any OpenAI-compatible endpoint such as OpenRouter, Ollama, or vLLM) and ships with a **deterministic replay mode** (`--mode replay`) plus a local interactive Web UI so anyone can reproduce both the buggy and fixed Sentry traces in 5 seconds with zero API spend.

## Demo

Live traces were streamed directly to our Sentry project (`chainguard-sre.sentry.io`) across two multi-turn conversations:
- **Before (Buggy)**: `conv_inc8841_buggy_b1660f73` (Traces `657cbab407644966815f6db069cfb9fc`, `c08f10173f0841b9b12fbcc057121f65`) — **8,377 ms**, **81,186 tokens**, **3 tool errors**
- **After (Fixed)**: `conv_inc8841_fixed_2704d17f` (Traces `0f3de3b0a9d94be0923eb9158e693591`, `64ff9e5b83694149b8900359d9af82ca`) — **1,728 ms (-79.4%)**, **3,183 tokens (-96.1%)**, **0 tool errors**

Quick local demo (no login required, works with any free Sentry Developer DSN):

```bash
git clone https://github.com/kentsmallt/sentry-agent-tracing-demo.git
cd sentry-agent-tracing-demo
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

# Stream both Before (buggy) and After (fixed) traces to Sentry
export SENTRY_DSN="https://<your-key>@o<org>.ingest.sentry.io/<project>"
python -m chainguard_agent compare

# Or launch the interactive local dashboard at http://localhost:8765
python -m chainguard_agent web --port 8765
```

## Code

{% github kentsmallt/sentry-agent-tracing-demo %}

Every Sentry span assertion is backed by an automated test suite (`pytest` — **7/7 passing**) that inspects real `sentry-sdk==3.1.0` streamed span envelopes via a custom `InMemorySpanTransport`.

## How I Traced My Agent with Sentry

I used **Sentry Python SDK `3.1.0`** and instrumented the full agent lifecycle following Sentry's 3.x Agent Tracing span hierarchy:

```text
invoke_agent Triage Coordinator          (gen_ai.invoke_agent)   [Trace 1]
├── chat qwen/qwen-2.5-72b-instruct      (gen_ai.chat)
├── execute_tool fetch_rpc_metrics       (gen_ai.execute_tool)   <-- sibling, not nested under chat
├── execute_tool query_recent_logs       (gen_ai.execute_tool)
├── execute_tool check_mempool_backlog   (gen_ai.execute_tool)
├── execute_tool lookup_runbook          (gen_ai.execute_tool)
└── chat qwen/qwen-2.5-72b-instruct      (gen_ai.chat)

invoke_agent Remediation Verifier        (gen_ai.invoke_agent)   [Trace 2 — same conversation ID]
├── chat qwen/qwen-2.5-72b-instruct      (gen_ai.chat)
├── execute_tool verify_failover_plan    (gen_ai.execute_tool)
└── chat qwen/qwen-2.5-72b-instruct      (gen_ai.chat)
```

### Key Instrumentation Decisions

1. **SDK 3.1.0 `data_collection` & Streamed Spans** (`chainguard_agent/tracing.py`):
   In `sentry-sdk 3.x`, `send_default_pii` is replaced by granular `data_collection`, and all `gen_ai.*` spans are streamed as standalone envelope items:
   ```python
   sentry_sdk.init(
       dsn=resolved_dsn,
       environment=env,
       release="chainguard-sre@1.0.0",
       traces_sample_rate=1.0,
       data_collection={"gen_ai": {"inputs": True, "outputs": True}},
   )
   ```
2. **Multi-Turn Conversations Across Separate Traces**:
   Before Turn 1 starts, we bind a shared session ID with `sentry_sdk.ai.set_conversation_id(conv_id)` and `sentry_sdk.set_user({"id": "oncall-sre-01", "username": "kent-sre"})`, then call `sentry_sdk.get_isolation_scope().set_new_propagation_context()` between turns. That gives each agent turn its own clean trace in **Explore → Agents → Traces** while grouping both turns into a single transcript replay in **Conversations**.
3. **Structured `{role, parts}` Messages, Reasoning & Token Usage**:
   Every `gen_ai.chat` span records `gen_ai.system_instructions`, `gen_ai.input.messages`, `gen_ai.output.messages` (with separate `reasoning`, `text`, and `tool_call` parts), plus `gen_ai.usage.input_tokens`, `gen_ai.usage.cache_read.input_tokens`, `gen_ai.usage.output_tokens`, and `gen_ai.usage.reasoning.output_tokens`.
4. **Explicit Tool Error Tagging**:
   When a tool raises, we mark `span.status = "error"`, `error.type = type(exc).__name__`, and `sentry.status.message = repr(exc)` so Sentry's **Tools** dashboard and **Tool Errors** widget surface it immediately — even when the agent catches the exception and still returns `200 OK`.
5. **Thread-Safe Parallel Tool Spans**:
   When we refactored tools to run concurrently with `ThreadPoolExecutor`, our automated span-parenting test caught a subtle bug: worker threads sharing a mutable scope raced on `parent_span_id`. Wrapping each worker call in `with sentry_sdk.new_scope():` forks the scope cleanly so all four parallel `execute_tool` spans attach directly to `invoke_agent Triage Coordinator` and render as overlapping waterfall bars.

## What the Traces Showed

On the surface, the baseline (`before-fix`) agent **worked**: it returned the right root cause (HTTP/2 connection pool exhaustion on `bsc-archive-ap-east-1`) and the right 80% failover plan. Standard application logs showed `200 OK` and zero unhandled exceptions.

Opening the trace in **Sentry → Explore → Agents** told a completely different story.

### 1. Performance Baseline vs. After Fix

| Metric | Before (Buggy) | After (Fixed) | Improvement |
| --- | ---: | ---: | ---: |
| End-to-End Latency | 8,377 ms | 1,728 ms | **-79.4%** |
| LLM Calls | 7 | 4 | **-3 calls** |
| Tool Calls (Errors) | 8 (3 err, 37.5%) | 5 (0 err, 0.0%) | **100% errors eliminated** |
| Input Tokens | 80,698 | 2,835 | **-96.5%** |
| Prompt Cache Hit Rate | 0.0% | 26.0% | **+26.0 pp** |
| Total Tokens | 81,186 | 3,183 | **-96.1%** |
| Est. Cost / Incident | $0.02844 | $0.00100 | **-96.5%** |

### 2. What Went Wrong (3 Silent Bugs Exposed by the Waterfall)

- **Bug #1 — Broken Tool Call & Blind Retry Loop (`InvalidChainAliasError`)**:
  In the **AI Spans** waterfall and **Tools** dashboard, `execute_tool fetch_rpc_metrics` lit up red **3 consecutive times** (a **37.5% tool error rate**). Inspecting `gen_ai.tool.call.arguments` showed the model extracted `"bsc-mainnet"` from the alert text, while the tool strictly demanded `"bsc"`. Worse, the agent's error handler swallowed the exception into `{"error": "tool_execution_failed"}`, starving the model of any hint and triggering two identical wasted retries before it finally guessed `"bsc"`.
- **Bug #2 — Context-Stuffing Token Explosion (80,698 Input Tokens!)**:
  In Sentry's **LLM Calls** view, `gen_ai.usage.input_tokens` jumped from ~500 on Call 1 to **10,000+ on every single subsequent call** — and then carried the entire raw history into the Turn 2 **Remediation Verifier** agent! Clicking into `execute_tool query_recent_logs` revealed the culprit: it returned **80 verbose raw JSON log objects** (~4,800 tokens), which were re-sent across 6 remaining LLM turns. Over 95% of our token spend was paying the model to re-read duplicate stack traces.
- **Bug #3 — Serial Tool Execution & 0% Prompt Cache Hits**:
  The waterfall showed 4 independent read-only tools executing one after another in a staircase pattern, and `gen_ai.usage.cache_read.input_tokens` was **0** on every call. Inspecting `gen_ai.system_instructions` across spans revealed a dynamic `[request_ts=2026-12-20T...]` string injected into the system prompt on every step, busting prefix caching on every turn.

### 3. How I Fixed It

1. **Canonicalize tool inputs + return structured errors**: Added `CHAIN_ALIASES` normalization (`"bsc-mainnet" -> "bsc"`, `"eth-mainnet" -> "ethereum"`, `"sol-mainnet" -> "solana"`) inside `fetch_rpc_metrics` and returned structured `{error, detail}` payloads on failure. **Tool errors dropped from 3 → 0.**
2. **Tool-side log aggregation + compact multi-agent handoff**: Replaced the 80-line raw dump in `query_recent_logs` with deduplicated error signatures (`RPC_UPSTREAM_504: 53x`, `WS_SUBSCRIPTION_RESET: 27x`), shrinking the tool payload by **>90%**, and passed only the concise triage summary into Turn 2's **Remediation Verifier**. **Total tokens dropped from 81,186 → 3,183 (-96.1%).**
3. **Parallel tool fan-out + static cacheable system prompts**: Executed all 4 read-only diagnostics concurrently via `ThreadPoolExecutor` (with per-thread `sentry_sdk.new_scope()`) and removed the per-request timestamp from `gen_ai.system_instructions`. **End-to-end latency dropped from 8,377 ms → 1,728 ms (-79.4%)** and prompt cache hit rate rose from **0% → 26.0%**.

## Traces and Screenshots

### 1. Explore → Agents → Conversations Overview (`before-fix` vs `after-fix`)
Side-by-side comparison of the two live conversations streamed to Sentry (`4` agent runs, `13` tool calls): `conv_inc8841_buggy_b1660f73` (`7.00s`, `7` messages, `3` errors) vs. `conv_inc8841_fixed_2704d17f` (`2.00s`, `4` messages, `0` errors).

![Sentry AI Agents Conversations Overview](https://raw.githubusercontent.com/kentsmallt/sentry-agent-tracing-demo/main/docs/screenshots/01-ai-agents-overview.png)

### 2. Before Fix — Buggy Trace Waterfall (`657cbab407644966815f6db069cfb9fc`)
The `before-fix` `Triage Coordinator` trace (`6.17s`, `13` spans) shows sequential staircase execution with `execute_tool fetch_rpc_metrics` retried 4 times because of the swallowed `InvalidChainAliasError` and uncompacted log dumps driving token inflation.

![Sentry Buggy Trace Waterfall](https://raw.githubusercontent.com/kentsmallt/sentry-agent-tracing-demo/main/docs/screenshots/02-buggy-trace-waterfall.png)

### 3. After Fix — Parallel Clean Trace Waterfall (`0f3de3b0a9d94be0923eb9158e693591`)
The `after-fix` `Triage Coordinator` trace (`1.00s`, `7` spans, `0` issues) shows all four read-only diagnostic tools executing concurrently in parallel under `invoke_agent Triage Coordinator` via `sentry_sdk.new_scope()`.

![Sentry Fixed Trace Waterfall](https://raw.githubusercontent.com/kentsmallt/sentry-agent-tracing-demo/main/docs/screenshots/03-fixed-trace-waterfall.png)

### 4. Multi-Turn Conversation Replay (`conv_inc8841_buggy_b1660f73`)
Sentry's Conversations view links both separate agent traces (`657cbab4` and `c08f1017`) under one conversation ID, surfacing `7` LLM calls, `81K` tokens, and `3` tool errors across the full incident transcript.

![Sentry Multi-Turn Conversation Replay](https://raw.githubusercontent.com/kentsmallt/sentry-agent-tracing-demo/main/docs/screenshots/04-conversations-view.png)

## Bonus

We hit all three bonus goals in this project:

- **Conversations**: Used `sentry_sdk.ai.set_conversation_id()` + `sentry_sdk.set_user()` across two separate agent traces (`Triage Coordinator` and `Remediation Verifier`), complete with collapsible `reasoning` parts and linked `tool_call` / `tool_call_response` IDs so on-call engineers can replay the entire incident decision chain in one view.
- **Broken Tool Calls**: Caught a silent `37.5%` tool failure rate (`InvalidChainAliasError`) that standard HTTP logs completely hid because the agent swallowed exceptions and kept retrying until it got lucky.
- **Wasted Tokens**: Uncovered **77,863 wasted input tokens per incident (96.5% reduction)** caused by uncompacted 80-line log dumps and cache-busting timestamps inside `gen_ai.system_instructions`, plus documented a real `sentry-sdk 3.1.0` threading gotcha (`sentry_sdk.new_scope()`) for parallel tool calls.

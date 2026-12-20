# ChainGuard SRE — Multi-Agent Incident Triage with Sentry Agent Tracing

[![Python 3.11+](https://img.shields.io/badge/python-3.11+-blue.svg)](https://www.python.org/)
[![Sentry SDK 3.1.0](https://img.shields.io/badge/sentry--sdk-3.1.0-362D59.svg)](https://docs.sentry.io/platforms/python/agent-tracing/)

**ChainGuard SRE** is a multi-agent on-call RPC & Web3 infrastructure triage harness built for the [Sentry Agent Tracing Challenge](https://dev.to/challenges/sentry-2026-12-02). It instruments two collaborating agents (**Triage Coordinator** → **Remediation Verifier**) using **Sentry Python SDK 3.1.0** native `gen_ai.*` spans and **Conversations**, and lets you reproduce — and fix — three silent production agent bugs side by side.

## What Sentry Agent Tracing Catches

| Metric | Before (Buggy) | After (Fixed) | Improvement |
| --- | ---: | ---: | ---: |
| End-to-End Latency | 8,376 ms | 1,730 ms | **-79.3%** |
| LLM Calls | 7 | 4 | **-3 calls** |
| Tool Calls (Errors) | 8 (3 err, 37.5%) | 5 (0 err, 0.0%) | **100% errors eliminated** |
| Input Tokens | 80,698 | 2,835 | **-96.5%** |
| Prompt Cache Hit Rate | 0.0% | 26.0% | **+26.0 pp** |
| Total Tokens | 81,186 | 3,183 | **-96.1%** |
| Est. Cost / Incident | $0.02844 | $0.00100 | **-96.5%** |

### The 3 Bugs Exposed by Sentry Traces
1. **Silent Tool Error & Retry Spiral (`InvalidChainAliasError`)**: `fetch_rpc_metrics` rejected `"bsc-mainnet"` while the agent swallowed the error into `{"error": "tool_execution_failed"}` and blindly retried the exact same bad parameter 3 times. Sentry's **Tool Errors** widget and red `execute_tool` spans expose it immediately.
2. **Context-Stuffing Token Bloat**: `query_recent_logs` dumped 80 raw JSON error records (~4,800 tokens) into conversation history, which snowballed across 7 LLM turns (**80,698 input tokens**). Tool-side signature aggregation + compact agent handoff cut tokens by **96.1%**.
3. **Serial Tools & Cache-Busting System Prompt**: Sequential tool calls and a dynamic timestamp inside `gen_ai.system_instructions` caused **0% prompt cache hits** and **8.38s** latency. Forking per-thread Sentry scopes (`sentry_sdk.new_scope()`) for parallel tool execution + static system instructions cut latency by **79.3%**.

## Quick Start (5 Seconds, Zero API Cost)

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

# 1. Run automated tests (verifies real Sentry 3.1.0 span envelopes offline)
pytest

# 2. Run side-by-side Before vs. After benchmark
python -m chainguard_agent compare

# 3. Launch interactive local Web Demo UI
python -m chainguard_agent web --port 8765
```

## Stream Real Traces to Your Sentry Project

```bash
export SENTRY_DSN="https://<key>@o<org>.ingest.sentry.io/<project>"
python -m chainguard_agent compare
```

Then open **Explore → Agents** in Sentry:
- **Traces (AI Spans)**: Compare the `before-fix` (7 LLM calls, 3 red `execute_tool` errors) and `after-fix` (parallel tool waterfall, 0 errors) traces.
- **Conversations**: Replay the full 2-turn multi-agent handoff grouped by `gen_ai.conversation.id`.
- **LLM Calls / Models / Tools**: Inspect token snowballing, prompt cache reads, and `InvalidChainAliasError` counts.

## Live LLM Mode (Open-Weight or OpenAI-Compatible)

ChainGuard works with **Ollama, vLLM, OpenRouter, or OpenAI** out of the box:

```bash
export SENTRY_DSN="https://<key>@o<org>.ingest.sentry.io/<project>"
export LLM_BASE_URL="https://openrouter.ai/api/v1"   # or http://localhost:11434/v1 for Ollama
export LLM_API_KEY="your-key"
export LLM_MODEL="qwen/qwen-2.5-72b-instruct"

python -m chainguard_agent run --profile fixed --mode live
```

## Repository Layout

```
chainguard_agent/
├── tracing.py     # Sentry 3.1.0 init, Conversations context, InMemorySpanTransport
├── tools.py       # SRE/RPC diagnostic tools (buggy vs. fixed behaviors)
├── llm.py         # OpenAI-compatible live client + deterministic Qwen-2.5-72B replay harness
├── agent.py       # Triage Coordinator + Remediation Verifier multi-agent runner
├── benchmark.py   # Before vs. After runner & Markdown delta reporter
├── web_demo.py    # Zero-dependency local Web Demo UI (http://localhost:8765)
└── __main__.py    # CLI (run | compare | web)
tests/
├── test_agent_tracing.py  # Validates Sentry 3.1.0 span hierarchy, attributes, Conversations, concurrency
└── test_tools_and_cli.py  # Validates tool fixes, CLI JSON output, and Web Demo HTTP endpoints
DEV-ARTICLE.md             # Publication-ready DEV challenge submission article
```

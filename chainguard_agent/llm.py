"""LLM provider abstraction supporting both live OpenAI-compatible endpoints
(OpenAI, OpenRouter, Ollama, vLLM) and a deterministic replay engine.

Token counts in replay mode are computed directly from the actual serialized
system instructions and conversation messages (~3.8 chars/token) so context bloat
and prompt-cache hits reflect real payload sizes accurately.
"""

from __future__ import annotations

import json
import os
import time
import uuid
from dataclasses import dataclass, field
from typing import Any


def estimate_tokens(text: str) -> int:
    """Approximate BPE token count (~3.8 chars/token for mixed JSON/English)."""
    return max(1, int(len(text) / 3.8))


@dataclass
class ModelTurnResult:
    model_requested: str
    model_responded: str
    provider: str
    response_id: str
    reasoning: str
    text: str
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    finish_reason: str = "stop"
    input_tokens: int = 0
    cached_input_tokens: int = 0
    output_tokens: int = 0
    reasoning_tokens: int = 0
    latency_ms: float = 0.0


class ReplayLLMClient:
    """Deterministic open-weight model harness (Qwen 2.5 72B Instruct).

    Produces realistic reasoning traces, tool-call plans, latencies, and
    payload-accurate token counts without requiring paid API credits.
    """

    def __init__(
        self,
        model: str = "qwen/qwen-2.5-72b-instruct",
        provider: str = "openrouter",
        time_scale: float = 1.0,
    ) -> None:
        self.model = model
        self.provider = provider
        self.time_scale = time_scale
        self._seen_system_prompts: set[str] = set()

    def complete(
        self,
        *,
        system_instructions: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        step_plan: dict[str, Any],
    ) -> ModelTurnResult:
        t0 = time.perf_counter()
        serialized_input = json.dumps(messages, separators=(",", ":"))
        serialized_tools = json.dumps(tools, separators=(",", ":"))

        sys_tokens = estimate_tokens(system_instructions)
        tools_tokens = estimate_tokens(serialized_tools)
        msg_tokens = estimate_tokens(serialized_input)
        total_input = sys_tokens + tools_tokens + msg_tokens

        # Prompt caching only hits when the exact system instructions prefix was seen before!
        # In the buggy profile, a dynamic timestamp inside system_instructions busts the cache.
        if system_instructions in self._seen_system_prompts:
            cached_tokens = int((sys_tokens + tools_tokens) * 0.90)
        else:
            self._seen_system_prompts.add(system_instructions)
            cached_tokens = 0

        reasoning = step_plan.get("reasoning", "")
        text = step_plan.get("text", "")
        tool_calls = step_plan.get("tool_calls", [])
        finish_reason = "tool_calls" if tool_calls else "stop"

        reasoning_tokens = estimate_tokens(reasoning) if reasoning else 0
        out_payload = text + json.dumps(tool_calls, separators=(",", ":"))
        output_tokens = reasoning_tokens + estimate_tokens(out_payload)

        # Realistic latency proportional to prefill (uncached input) + decode tokens
        uncached_input = max(0, total_input - cached_tokens)
        simulated_sec = 0.18 + (uncached_input / 18000.0) + (output_tokens / 900.0)
        if self.time_scale > 0:
            time.sleep(simulated_sec * self.time_scale)

        latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        return ModelTurnResult(
            model_requested=self.model,
            model_responded=f"{self.model}-202609",
            provider=self.provider,
            response_id=f"chatcmpl_{uuid.uuid4().hex[:12]}",
            reasoning=reasoning,
            text=text,
            tool_calls=tool_calls,
            finish_reason=finish_reason,
            input_tokens=total_input,
            cached_input_tokens=cached_tokens,
            output_tokens=output_tokens,
            reasoning_tokens=reasoning_tokens,
            latency_ms=latency_ms,
        )


class LiveOpenAIClient:
    """Real OpenAI-compatible client (works with OpenAI, OpenRouter, Ollama, vLLM)."""

    def __init__(
        self,
        model: str | None = None,
        api_key: str | None = None,
        base_url: str | None = None,
    ) -> None:
        from openai import OpenAI

        self.model = model or os.getenv("LLM_MODEL", "gpt-4o-mini")
        resolved_base = base_url or os.getenv("LLM_BASE_URL", "https://api.openai.com/v1")
        resolved_key = api_key or os.getenv("LLM_API_KEY") or os.getenv("OPENAI_API_KEY")
        if not resolved_key:
            raise RuntimeError("Set LLM_API_KEY or OPENAI_API_KEY to use --mode live.")
        self.provider = "openrouter" if "openrouter" in resolved_base else "openai"
        self._client = OpenAI(api_key=resolved_key, base_url=resolved_base)

    def complete(
        self,
        *,
        system_instructions: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        step_plan: dict[str, Any],
    ) -> ModelTurnResult:
        t0 = time.perf_counter()
        oa_messages: list[dict[str, Any]] = [{"role": "system", "content": system_instructions}]
        for m in messages:
            role = m["role"]
            parts = m.get("parts", [])
            if role == "tool":
                for p in parts:
                    oa_messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": p["id"],
                            "content": p["content"],
                        }
                    )
            elif role == "assistant" and any(p.get("type") == "tool_call" for p in parts):
                tc_list = [
                    {
                        "id": p["id"],
                        "type": "function",
                        "function": {"name": p["name"], "arguments": json.dumps(p["arguments"])},
                    }
                    for p in parts
                    if p.get("type") == "tool_call"
                ]
                oa_messages.append({"role": "assistant", "content": None, "tool_calls": tc_list})
            else:
                txt = "\n".join(p.get("content", "") for p in parts if p.get("type") == "text")
                oa_messages.append({"role": role, "content": txt})

        oa_tools = [
            {
                "type": "function",
                "function": {
                    "name": t["name"],
                    "description": t["description"],
                    "parameters": t["parameters"],
                },
            }
            for t in tools
        ]
        resp = self._client.chat.completions.create(
            model=self.model,
            messages=oa_messages,
            tools=oa_tools,
            temperature=0.1,
        )
        choice = resp.choices[0]
        msg = choice.message
        tool_calls = []
        for tc in msg.tool_calls or []:
            tool_calls.append(
                {
                    "id": tc.id,
                    "name": tc.function.name,
                    "arguments": json.loads(tc.function.arguments or "{}"),
                }
            )
        usage = resp.usage
        in_tok = getattr(usage, "prompt_tokens", 0) or 0
        out_tok = getattr(usage, "completion_tokens", 0) or 0
        prompt_details = getattr(usage, "prompt_tokens_details", None)
        cached = getattr(prompt_details, "cached_tokens", 0) or 0 if prompt_details else 0
        comp_details = getattr(usage, "completion_tokens_details", None)
        reasoning_tok = getattr(comp_details, "reasoning_tokens", 0) or 0 if comp_details else 0

        return ModelTurnResult(
            model_requested=self.model,
            model_responded=resp.model or self.model,
            provider=self.provider,
            response_id=resp.id,
            reasoning="",
            text=msg.content or "",
            tool_calls=tool_calls,
            finish_reason=choice.finish_reason or "stop",
            input_tokens=in_tok,
            cached_input_tokens=cached,
            output_tokens=out_tok,
            reasoning_tokens=reasoning_tok,
            latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
        )

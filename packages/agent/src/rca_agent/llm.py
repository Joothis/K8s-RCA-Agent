"""Model adapters behind one small interface.

- `AnthropicLLM` calls Claude through the official `anthropic` SDK (tool use + structured
  outputs via `messages.parse`).
- `OllamaLLM` calls a local open model through the `ollama` client.
- `ScriptedLLM` replays canned responses for unit tests.

Messages use a neutral shape:
    {"role": "user", "content": str}
    {"role": "assistant", "content": str, "tool_calls": [ToolCall], "raw": provider blocks}
    {"role": "tool", "tool_call_id": str, "name": str, "content": str, "is_error": bool}
"""

from __future__ import annotations

import json
import os
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol, TypeVar, cast

from anthropic.types import MessageParam, OutputConfigParam, ToolParam
from pydantic import BaseModel, ValidationError

T = TypeVar("T", bound=BaseModel)
Message = dict[str, Any]

# USD per million tokens (input, output). Anthropic first-party list prices; local models are free.
PRICING: dict[str, tuple[float, float]] = {
    "claude-opus-5-5": (4.0, 20.0),
    "claude-sonnet-5-5": (2.0, 10.0),
    "claude-haiku-5-5": (0.10, 0.50),
}


class LLMError(Exception):
    """Base class: the caller turns these into an inconclusive report."""


class LLMUnavailable(LLMError):
    """Rate limit / outage after retries."""


class LLMRefusal(LLMError):
    pass


class StructuredOutputError(LLMError):
    pass


@dataclass
class ToolSpec:
    name: str
    description: str
    input_schema: dict[str, Any]


@dataclass
class ToolCall:
    id: str
    name: str
    args: dict[str, Any]


@dataclass
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0

    def add(self, other: Usage) -> None:
        self.input_tokens += other.input_tokens
        self.output_tokens += other.output_tokens

    @property
    def total(self) -> int:
        return self.input_tokens + self.output_tokens


@dataclass
class ChatResult:
    text: str
    tool_calls: list[ToolCall]
    usage: Usage
    raw: Any = None


class LLM(Protocol):
    name: str
    usage: Usage

    async def chat(
        self, system: str, messages: Sequence[Message], tools: Sequence[ToolSpec] | None = None
    ) -> ChatResult: ...

    async def structured(self, system: str, messages: Sequence[Message], schema: type[T]) -> T: ...


def cost_usd(model: str, usage: Usage) -> float | None:
    if model.startswith("ollama:"):
        return 0.0
    name = model.split(":", 1)[-1]
    if name not in PRICING:
        return None
    pin, pout = PRICING[name]
    return round(usage.input_tokens * pin / 1e6 + usage.output_tokens * pout / 1e6, 6)


async def structured_with_repair(llm: LLM, system: str, messages: Sequence[Message], schema: type[T]) -> T:
    """One repair retry on invalid output, then StructuredOutputError."""
    try:
        return await llm.structured(system, messages, schema)
    except (StructuredOutputError, ValidationError) as first:
        repair = [
            *messages,
            {
                "role": "user",
                "content": f"Your previous answer was not valid for the required JSON schema "
                f"({str(first)[:400]}). Answer again with valid JSON only.",
            },
        ]
        try:
            return await llm.structured(system, repair, schema)
        except ValidationError as second:
            raise StructuredOutputError(str(second)) from second


# --------------------------------------------------------------------------- Anthropic


class AnthropicLLM:
    def __init__(self, model: str = "claude-opus-5-5", effort: str = "medium", max_tokens: int = 16000) -> None:
        import anthropic

        self.model = model
        self.name = f"anthropic:{model}"
        self.effort = effort
        self.max_tokens = max_tokens
        self.usage = Usage()
        # SDK retries 408/409/429/5xx/connection errors with exponential backoff.
        self.client = anthropic.AsyncAnthropic(max_retries=3)
        self._anthropic = anthropic

    @property
    def _output_config(self) -> OutputConfigParam:
        return cast(OutputConfigParam, {"effort": self.effort})

    @staticmethod
    def _to_api(messages: Sequence[Message]) -> list[MessageParam]:
        out: list[dict[str, Any]] = []
        for m in messages:
            if m["role"] == "user":
                out.append({"role": "user", "content": m["content"]})
            elif m["role"] == "assistant":
                if m.get("raw") is not None:
                    out.append({"role": "assistant", "content": m["raw"]})
                else:
                    out.append({"role": "assistant", "content": m.get("content") or "(no text)"})
            elif m["role"] == "tool":
                block = {
                    "type": "tool_result",
                    "tool_use_id": m["tool_call_id"],
                    "content": m["content"],
                    "is_error": bool(m.get("is_error")),
                }
                # All tool results for one assistant turn go back in a single user message.
                if out and out[-1]["role"] == "user" and isinstance(out[-1]["content"], list):
                    out[-1]["content"].append(block)
                else:
                    out.append({"role": "user", "content": [block]})
        return cast("list[MessageParam]", out)

    async def _guard(self, coro: Any) -> Any:
        a = self._anthropic
        try:
            return await coro
        except (a.RateLimitError, a.APIConnectionError, a.InternalServerError) as e:
            raise LLMUnavailable(f"{type(e).__name__}: {e}") from e
        except a.APIStatusError as e:
            if e.status_code >= 500:
                raise LLMUnavailable(f"{e.status_code}: {e.message}") from e
            raise

    async def chat(
        self, system: str, messages: Sequence[Message], tools: Sequence[ToolSpec] | None = None
    ) -> ChatResult:
        api_tools: list[ToolParam] = [
            {"name": t.name, "description": t.description, "input_schema": t.input_schema} for t in tools or []
        ]
        if api_tools:
            call = self.client.messages.create(
                model=self.model,
                max_tokens=self.max_tokens,
                system=system,
                messages=self._to_api(messages),
                output_config=self._output_config,
                tools=api_tools,
            )
        else:
            call = self.client.messages.create(
                model=self.model,
                max_tokens=self.max_tokens,
                system=system,
                messages=self._to_api(messages),
                output_config=self._output_config,
            )
        resp = await self._guard(call)
        if resp.stop_reason == "refusal":
            raise LLMRefusal(str(getattr(resp, "stop_details", "")))
        usage = Usage(resp.usage.input_tokens, resp.usage.output_tokens)
        self.usage.add(usage)
        text = "".join(b.text for b in resp.content if b.type == "text")
        calls = [ToolCall(id=b.id, name=b.name, args=dict(b.input or {})) for b in resp.content if b.type == "tool_use"]
        raw = [b.model_dump(exclude_none=True) for b in resp.content]
        return ChatResult(text=text, tool_calls=calls, usage=usage, raw=raw)

    async def structured(self, system: str, messages: Sequence[Message], schema: type[T]) -> T:
        resp = await self._guard(
            self.client.messages.parse(
                model=self.model,
                max_tokens=self.max_tokens,
                system=system,
                messages=self._to_api(messages),
                output_format=schema,
                output_config=self._output_config,
            )
        )
        if resp.stop_reason == "refusal":
            raise LLMRefusal(str(getattr(resp, "stop_details", "")))
        self.usage.add(Usage(resp.usage.input_tokens, resp.usage.output_tokens))
        parsed = resp.parsed_output
        if parsed is None:
            raise StructuredOutputError(f"no parsed output (stop_reason={resp.stop_reason})")
        return parsed  # type: ignore[no-any-return]


# --------------------------------------------------------------------------- Ollama


class OllamaLLM:
    def __init__(self, model: str = "qwen3:8b", host: str | None = None) -> None:
        import ollama

        self.model = model
        self.name = f"ollama:{model}"
        self.usage = Usage()
        self.client = ollama.AsyncClient(host=host or os.environ.get("OLLAMA_HOST"))
        self._ollama = ollama
        self._n = 0
        # Ollama defaults to a 4k context and silently truncates longer prompts; evidence needs more.
        self.num_ctx = int(os.environ.get("RCA_OLLAMA_NUM_CTX", "32768"))
        # Thinking models (qwen3) are much slower with thinking on; RCA_OLLAMA_THINK=1 enables it.
        self.think = os.environ.get("RCA_OLLAMA_THINK", "0") == "1"

    @staticmethod
    def _to_api(system: str, messages: Sequence[Message]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = [{"role": "system", "content": system}]
        for m in messages:
            if m["role"] == "assistant":
                out.append(
                    {
                        "role": "assistant",
                        "content": m.get("content") or "",
                        "tool_calls": [
                            {"function": {"name": c.name, "arguments": c.args}} for c in m.get("tool_calls") or []
                        ],
                    }
                )
            elif m["role"] == "tool":
                out.append({"role": "tool", "content": m["content"], "tool_name": m.get("name", "")})
            else:
                out.append({"role": "user", "content": m["content"]})
        return out

    async def _chat(self, **kwargs: Any) -> Any:
        try:
            return await self.client.chat(
                model=self.model, options={"num_ctx": self.num_ctx}, think=self.think, **kwargs
            )
        except self._ollama.ResponseError as e:
            if e.status_code in (429, 500, 502, 503):
                raise LLMUnavailable(str(e)) from e
            raise
        except ConnectionError as e:
            raise LLMUnavailable(f"ollama unreachable: {e}") from e

    def _usage(self, resp: Any) -> Usage:
        u = Usage(int(resp.prompt_eval_count or 0), int(resp.eval_count or 0))
        self.usage.add(u)
        return u

    async def chat(
        self, system: str, messages: Sequence[Message], tools: Sequence[ToolSpec] | None = None
    ) -> ChatResult:
        kwargs: dict[str, Any] = {"messages": self._to_api(system, messages)}
        if tools:
            kwargs["tools"] = [
                {
                    "type": "function",
                    "function": {
                        "name": t.name,
                        "description": t.description,
                        "parameters": t.input_schema,
                    },
                }
                for t in tools
            ]
        resp = await self._chat(**kwargs)
        usage = self._usage(resp)
        calls = []
        for c in resp.message.tool_calls or []:
            self._n += 1
            args = c.function.arguments
            if isinstance(args, str):
                try:
                    args = json.loads(args)
                except json.JSONDecodeError:
                    args = {"_raw": args}
            calls.append(ToolCall(id=f"call_{self._n}", name=c.function.name, args=dict(args or {})))
        return ChatResult(text=resp.message.content or "", tool_calls=calls, usage=usage)

    async def structured(self, system: str, messages: Sequence[Message], schema: type[T]) -> T:
        resp = await self._chat(messages=self._to_api(system, messages), format=schema.model_json_schema())
        self._usage(resp)
        try:
            return schema.model_validate_json(resp.message.content or "")
        except ValidationError as e:
            raise StructuredOutputError(str(e)) from e


# --------------------------------------------------------------------------- tests


@dataclass
class ScriptedLLM:
    """Replays a queue of responses. Items: ChatResult for chat(); BaseModel, dict or Exception
    for structured(). Records every call for assertions."""

    script: list[Any]
    name: str = "scripted:test"
    usage: Usage = field(default_factory=Usage)
    calls: list[tuple[str, str, list[Message]]] = field(default_factory=list)

    def _next(self, kind: str, system: str, messages: Sequence[Message]) -> Any:
        self.calls.append((kind, system, list(messages)))
        if not self.script:
            raise AssertionError(f"ScriptedLLM ran out of responses on {kind}")
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        self.usage.add(Usage(100, 20))
        return item

    async def chat(
        self, system: str, messages: Sequence[Message], tools: Sequence[ToolSpec] | None = None
    ) -> ChatResult:
        item = self._next("chat", system, messages)
        assert isinstance(item, ChatResult), f"expected ChatResult, got {type(item)}"
        return item

    async def structured(self, system: str, messages: Sequence[Message], schema: type[T]) -> T:
        item = self._next("structured", system, messages)
        if isinstance(item, schema):
            return item
        if isinstance(item, dict):
            return schema.model_validate(item)
        raise AssertionError(f"expected {schema.__name__}, got {type(item)}")


def say(text: str = "", *calls: tuple[str, dict[str, Any]]) -> ChatResult:
    """Test helper: build a ChatResult with tool calls."""
    return ChatResult(
        text=text,
        tool_calls=[ToolCall(id=f"t{i}", name=n, args=a) for i, (n, a) in enumerate(calls)],
        usage=Usage(100, 20),
    )


def make_llm(spec: str) -> LLM:
    """`anthropic:claude-opus-5-5`, `anthropic:claude-sonnet-5-5@low` or `ollama:qwen3:8b`."""
    provider, _, rest = spec.partition(":")
    if provider == "anthropic":
        model, _, effort = rest.partition("@")
        return AnthropicLLM(model or "claude-opus-5-5", effort=effort or "medium")
    if provider == "ollama":
        return OllamaLLM(rest or "qwen3:8b")
    raise ValueError(f"unknown model spec {spec!r}; use anthropic:<model> or ollama:<model>")

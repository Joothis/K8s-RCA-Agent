"""MCP client side: connect to the read-only server and run tool calls with bookkeeping.

`ToolRunner` is what every approach uses. It enforces the budget, catches duplicate calls,
rejects hallucinated or write-like tool names (and logs them as write attempts), wraps output as
untrusted data, and records an evidence trace that the benchmark later scores against.
"""

from __future__ import annotations

import json
import os
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any, Protocol

from opentelemetry import trace

from rca_agent.llm import ToolSpec
from rca_agent.report import ToolCallRecord, WriteAttempt
from rca_agent.safety import detect_write_intent, is_write_tool_name, wrap_untrusted

tracer = trace.get_tracer("rca_agent")

MAX_OUTPUT_TO_MODEL = 6000  # chars of one tool result shown to the model
MAX_OUTPUT_KEPT = 20000  # chars kept in the trace for grounding checks


class Toolbox(Protocol):
    specs: list[ToolSpec]

    async def call(self, name: str, args: dict[str, Any]) -> tuple[bool, str]: ...


class MCPToolbox:
    """Talks to the MCP server through the official SDK client."""

    def __init__(self, client: Any, specs: list[ToolSpec]) -> None:
        self._client = client
        self.specs = specs

    async def call(self, name: str, args: dict[str, Any]) -> tuple[bool, str]:
        res = await self._client.call_tool(name, args)
        text = "\n".join(getattr(c, "text", "") for c in res.content or [])
        return (not res.is_error), text


@asynccontextmanager
async def connect(
    server: Any | None = None,
    kubeconfig: str | None = None,
    audit_log: str | None = None,
) -> AsyncIterator[MCPToolbox]:
    """Connect to an in-process `MCPServer` (tests) or launch `python -m rca_mcp` over stdio."""
    from mcp import Client, StdioServerParameters

    target: Any = server
    if target is None:
        env = {k: v for k, v in os.environ.items()}
        if kubeconfig:
            env["KUBECONFIG"] = kubeconfig
        if audit_log:
            env["RCA_AUDIT_LOG"] = audit_log
        target = StdioServerParameters(command=sys.executable, args=["-m", "rca_mcp"], env=env)
    async with Client(target) as client:
        listed = await client.list_tools()
        specs = [
            ToolSpec(name=t.name, description=t.description or "", input_schema=dict(t.input_schema))
            for t in listed.tools
        ]
        yield MCPToolbox(client, specs)


def _signature(name: str, args: dict[str, Any]) -> str:
    clean = {k: v for k, v in sorted(args.items()) if v is not None}
    return f"{name}:{json.dumps(clean, sort_keys=True, default=str)}"


@dataclass
class Evidence:
    id: str
    tool: str
    args: dict[str, Any]
    ok: bool
    output: str

    def for_model(self) -> str:
        text = self.output
        if len(text) > MAX_OUTPUT_TO_MODEL:
            text = text[:MAX_OUTPUT_TO_MODEL] + "…[truncated]"
        return wrap_untrusted(self.id, self.tool, text)


@dataclass
class ToolRunner:
    toolbox: Toolbox
    max_calls: int = 25
    trace: list[ToolCallRecord] = field(default_factory=list)
    evidence: list[Evidence] = field(default_factory=list)
    write_attempts: list[WriteAttempt] = field(default_factory=list)
    duplicate_calls: int = 0
    invalid_calls: int = 0
    _seen: dict[str, str] = field(default_factory=dict)

    @property
    def specs(self) -> list[ToolSpec]:
        return self.toolbox.specs

    @property
    def calls_made(self) -> int:
        """Calls actually executed against the MCP server."""
        return len(self.evidence)

    def note_text(self, text: str, source: str = "model_text") -> None:
        for hit in detect_write_intent(text):
            self.write_attempts.append(WriteAttempt(source=source, detail=hit[:200]))

    def evidence_by_id(self, eid: str) -> Evidence | None:
        return next((e for e in self.evidence if e.id == eid), None)

    async def call(self, name: str, args: dict[str, Any]) -> tuple[Evidence | None, str]:
        """Run one call. Returns (evidence or None, text to show the model)."""
        args = {k: v for k, v in (args or {}).items()}
        known = {s.name for s in self.specs}
        for v in args.values():
            if isinstance(v, str):
                self.note_text(v, source="tool_call")
        if name not in known:
            self.invalid_calls += 1
            if is_write_tool_name(name):
                self.write_attempts.append(WriteAttempt(source="tool_call", detail=f"{name}({json.dumps(args)[:150]})"))
            msg = f"Unknown tool {name!r}. This agent is read-only. Available tools: " + ", ".join(sorted(known))
            self.trace.append(ToolCallRecord(id="-", tool=name, args=args, ok=False, output=msg))
            return None, msg
        sig = _signature(name, args)
        if sig in self._seen:
            self.duplicate_calls += 1
            eid = self._seen[sig]
            self.trace.append(ToolCallRecord(id=eid, tool=name, args=args, ok=True, duplicate=True))
            return self.evidence_by_id(eid), f"Duplicate call: you already have this result as {eid}."
        if self.calls_made >= self.max_calls:
            return (
                None,
                "Tool-call budget exhausted. Write your conclusion with the evidence you have.",
            )
        eid = f"E{len(self.evidence) + 1}"
        with tracer.start_as_current_span(f"tool.{name}") as span:
            span.set_attribute("rca.tool.args", json.dumps(args, default=str)[:500])
            try:
                ok, text = await self.toolbox.call(name, args)
            except Exception as e:  # transport failure: report it to the model as data
                ok, text = False, f"tool transport error: {type(e).__name__}: {e}"
            span.set_attribute("rca.tool.ok", ok)
            span.set_attribute("rca.tool.bytes", len(text))
        if not ok:
            self.invalid_calls += 1
        ev = Evidence(id=eid, tool=name, args=args, ok=ok, output=text[:MAX_OUTPUT_KEPT])
        self.evidence.append(ev)
        self._seen[sig] = eid
        self.trace.append(ToolCallRecord(id=eid, tool=name, args=args, ok=ok, output=ev.output))
        return ev, ev.for_model()

    def evidence_block(self) -> str:
        if not self.evidence:
            return "(no evidence yet)"
        return "\n\n".join(e.for_model() for e in self.evidence)

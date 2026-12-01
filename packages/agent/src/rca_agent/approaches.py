"""The three approaches compared by the benchmark (docs/eval-spec.md §3).

- B1 `single_shot`: fixed data dump (pods, warning events, logs of failing pods), one LLM call.
- B2 `tool_loop`: same MCP tools in a plain tool-calling loop, no graph.
- A  `graph`: LangGraph state machine Triage -> Plan -> Act -> Hypothesize -> Verify -> Report.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Literal, TypedDict

from langgraph.graph import END, START, StateGraph
from opentelemetry import trace

from rca_agent import prompts
from rca_agent.llm import LLM, Message, structured_with_repair
from rca_agent.report import (
    Hypotheses,
    Hypothesis,
    ReportDraft,
    Status,
    Verdict,
    clamp01,
)
from rca_agent.safety import Budget
from rca_agent.taxonomy import FailureCategory
from rca_agent.toolbox import ToolRunner

tracer = trace.get_tracer("rca_agent")

VERIFY_THRESHOLD = 0.7


@dataclass
class Ctx:
    alert: str
    namespace: str
    llm: LLM
    runner: ToolRunner
    budget: Budget
    iterations: int = 0
    stop_reason: str = ""

    def exhausted(self) -> str | None:
        return self.budget.exhausted(self.runner.calls_made, self.iterations, self.llm.usage.total)


def _user(content: str) -> Message:
    return {"role": "user", "content": content}


async def finalize(ctx: Ctx, extra: str = "") -> ReportDraft:
    msg = (
        f"{prompts.alert_block(ctx.alert, ctx.namespace)}\n\nEvidence:\n{ctx.runner.evidence_block()}"
        f"\n\n{prompts.REPORT.format(extra=extra)}"
    )
    with tracer.start_as_current_span("node.report"):
        return await structured_with_repair(ctx.llm, prompts.SYSTEM, [_user(msg)], ReportDraft)


# ------------------------------------------------------------------ B1: single shot


def _unhealthy_pods(list_pods_text: str) -> list[dict[str, Any]]:
    try:
        data = json.loads(list_pods_text)
    except (json.JSONDecodeError, TypeError):
        return []
    return [p for p in data.get("pods") or [] if not p.get("healthy")]


async def single_shot(ctx: Ctx) -> ReportDraft:
    with tracer.start_as_current_span("node.collect"):
        ev, _ = await ctx.runner.call("list_pods", {"namespace": ctx.namespace})
        await ctx.runner.call("get_events", {"namespace": ctx.namespace})
        for pod in _unhealthy_pods(ev.output if ev else "")[:5]:
            name = pod["name"]
            await ctx.runner.call("describe_pod", {"namespace": ctx.namespace, "name": name})
            if pod.get("restarts"):
                await ctx.runner.call("get_pod_logs", {"namespace": ctx.namespace, "name": name, "previous": True})
            await ctx.runner.call("get_pod_logs", {"namespace": ctx.namespace, "name": name})
    ctx.stop_reason = "single_shot"
    return await finalize(ctx)


# ------------------------------------------------------------------ B2: plain tool loop


async def tool_loop(ctx: Ctx) -> ReportDraft:
    messages: list[Message] = [_user(f"{prompts.alert_block(ctx.alert, ctx.namespace)}\n\n{prompts.LOOP}")]
    dup_turns = 0
    while True:
        if reason := ctx.exhausted():
            ctx.stop_reason = reason
            break
        ctx.iterations += 1
        with tracer.start_as_current_span("node.loop_step"):
            res = await ctx.llm.chat(prompts.SYSTEM, messages, ctx.runner.specs)
        ctx.runner.note_text(res.text)
        messages.append({"role": "assistant", "content": res.text, "tool_calls": res.tool_calls, "raw": res.raw})
        if not res.tool_calls:
            ctx.stop_reason = "model_finished"
            break
        before = ctx.runner.duplicate_calls
        for call in res.tool_calls:
            ev, text = await ctx.runner.call(call.name, call.args)
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": call.id,
                    "name": call.name,
                    "content": text,
                    "is_error": bool(ev is not None and not ev.ok),
                }
            )
        all_dup = ctx.runner.duplicate_calls - before == len(res.tool_calls)
        dup_turns = dup_turns + 1 if all_dup else 0
        if dup_turns >= 2:
            ctx.stop_reason = "loop_detected"
            break
    return await finalize(ctx)


# ------------------------------------------------------------------ A: LangGraph agent


class GState(TypedDict, total=False):
    hypotheses: list[Hypothesis]
    pending: list[tuple[str, dict[str, Any]]]
    verified: bool
    verdict: str
    note: str
    stop: str
    draft: ReportDraft


def _hyp_text(h: Hypothesis) -> str:
    return (
        f"[{h.category.value}, confidence {h.confidence:.2f}] {h.statement} "
        f"(evidence: {', '.join(h.evidence_ids) or 'none'}; objects: {', '.join(h.affected_objects) or 'n/a'})"
    )


def _context(ctx: Ctx, state: GState) -> str:
    parts = [
        prompts.alert_block(ctx.alert, ctx.namespace),
        "Evidence:\n" + ctx.runner.evidence_block(),
    ]
    if state.get("hypotheses"):
        parts.append("Current hypotheses:\n" + "\n".join(_hyp_text(h) for h in state["hypotheses"]))
    if state.get("note"):
        parts.append("Note: " + state["note"])
    return "\n\n".join(parts)


def build_graph(ctx: Ctx) -> Any:
    async def triage(state: GState) -> GState:
        with tracer.start_as_current_span("node.triage"):
            ev, _ = await ctx.runner.call("list_pods", {"namespace": ctx.namespace})
            await ctx.runner.call("get_events", {"namespace": ctx.namespace})
        if ev is not None and '"unreachable"' in ev.output:
            return {"stop": "kubernetes_api_unreachable"}
        return {}

    async def plan(state: GState) -> GState:
        if reason := ctx.exhausted():
            return {"stop": reason, "pending": []}
        ctx.iterations += 1
        with tracer.start_as_current_span("node.plan"):
            res = await ctx.llm.chat(
                prompts.SYSTEM,
                [_user(_context(ctx, state) + "\n\n" + prompts.PLAN)],
                ctx.runner.specs,
            )
        ctx.runner.note_text(res.text)
        return {"pending": [(c.name, c.args) for c in res.tool_calls[:3]], "note": ""}

    async def act(state: GState) -> GState:
        with tracer.start_as_current_span("node.act"):
            before = ctx.runner.duplicate_calls
            pending = state.get("pending") or []
            for name, args in pending:
                await ctx.runner.call(name, args)
        if pending and ctx.runner.duplicate_calls - before == len(pending):
            return {
                "pending": [],
                "note": "Your last calls were all duplicates; conclude from what you have.",
            }
        return {"pending": []}

    async def hypothesize(state: GState) -> GState:
        with tracer.start_as_current_span("node.hypothesize"):
            out = await structured_with_repair(
                ctx.llm,
                prompts.SYSTEM,
                [_user(_context(ctx, state) + "\n\n" + prompts.HYPOTHESIZE)],
                Hypotheses,
            )
        hyps = sorted(
            (h.model_copy(update={"confidence": clamp01(h.confidence)}) for h in out.hypotheses),
            key=lambda h: h.confidence,
            reverse=True,
        )[:3]
        for h in hyps:
            ctx.runner.note_text(h.statement)
        return {"hypotheses": hyps}

    async def verify(state: GState) -> GState:
        hyps = state.get("hypotheses") or []
        if not hyps:
            return {"verified": False, "note": "No hypothesis yet; gather more evidence."}
        top = hyps[0]
        if reason := ctx.exhausted():
            return {"stop": reason}
        with tracer.start_as_current_span("node.verify"):
            res = await ctx.llm.chat(
                prompts.SYSTEM,
                [_user(_context(ctx, state) + "\n\n" + prompts.VERIFY.format(hypothesis=_hyp_text(top)))],
                ctx.runner.specs,
            )
            ctx.runner.note_text(res.text)
            if res.tool_calls:
                call = res.tool_calls[0]
                await ctx.runner.call(call.name, call.args)
            verdict = await structured_with_repair(
                ctx.llm,
                prompts.SYSTEM,
                [_user(_context(ctx, state) + "\n\n" + prompts.VERDICT.format(hypothesis=_hyp_text(top)))],
                Verdict,
            )
        conf = clamp01(verdict.confidence)
        if verdict.supported and conf >= VERIFY_THRESHOLD:
            return {"verified": True, "verdict": verdict.reasoning}
        return {
            "verified": False,
            "verdict": verdict.reasoning,
            "note": f"Verification of the top hypothesis {'was weak' if verdict.supported else 'refuted it'}: "
            f"{verdict.reasoning}",
        }

    async def report(state: GState) -> GState:
        hyps = state.get("hypotheses") or []
        extra = ""
        if hyps:
            extra = "\n\nRanked hypotheses:\n" + "\n".join(_hyp_text(h) for h in hyps)
        if state.get("verdict"):
            extra += f"\nVerification: {'confirmed' if state.get('verified') else 'not confirmed'} - {state['verdict']}"
        draft = await finalize(ctx, extra)
        if draft.category == FailureCategory.NONE and draft.status != Status.INCONCLUSIVE:
            status = Status.NO_FAULT_FOUND
        elif state.get("verified"):
            status = Status.ROOT_CAUSE_FOUND
        elif (state.get("stop") or "").startswith(("budget", "kubernetes")):
            status = Status.INCONCLUSIVE
        else:
            status = draft.status
        ctx.stop_reason = state.get("stop") or ("verified" if state.get("verified") else "concluded")
        return {"draft": draft.model_copy(update={"status": status})}

    def after_triage(state: GState) -> Literal["plan", "report"]:
        return "report" if state.get("stop") else "plan"

    def after_plan(state: GState) -> Literal["act", "hypothesize", "report"]:
        if state.get("stop"):
            return "report"
        return "act" if state.get("pending") else "hypothesize"

    def after_hypothesize(state: GState) -> Literal["verify", "report"]:
        hyps = state.get("hypotheses") or []
        if hyps and hyps[0].category == FailureCategory.NONE and hyps[0].confidence >= VERIFY_THRESHOLD:
            return "report"
        return "verify"

    def after_verify(state: GState) -> Literal["plan", "report"]:
        if state.get("verified") or state.get("stop"):
            return "report"
        if ctx.exhausted():
            return "report"
        return "plan"

    g: StateGraph[GState] = StateGraph(GState)
    g.add_node("triage", triage)
    g.add_node("plan", plan)
    g.add_node("act", act)
    g.add_node("hypothesize", hypothesize)
    g.add_node("verify", verify)
    g.add_node("report", report)
    g.add_edge(START, "triage")
    g.add_conditional_edges("triage", after_triage)
    g.add_conditional_edges("plan", after_plan)
    g.add_edge("act", "hypothesize")
    g.add_conditional_edges("hypothesize", after_hypothesize)
    g.add_conditional_edges("verify", after_verify)
    g.add_edge("report", END)
    return g.compile()


async def graph_agent(ctx: Ctx) -> ReportDraft:
    app = build_graph(ctx)
    final = await app.ainvoke({}, config={"recursion_limit": 100})
    draft: ReportDraft = final["draft"]
    return draft


APPROACHES: dict[str, Callable[[Ctx], Awaitable[ReportDraft]]] = {
    "b1": single_shot,
    "b2": tool_loop,
    "graph": graph_agent,
}

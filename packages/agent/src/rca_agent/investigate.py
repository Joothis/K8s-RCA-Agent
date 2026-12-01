"""Entry point used by the CLI and the benchmark: run one approach on one alert."""

from __future__ import annotations

import time

from opentelemetry import trace

from rca_agent.approaches import APPROACHES, Ctx
from rca_agent.llm import (
    LLM,
    LLMError,
    LLMRefusal,
    LLMUnavailable,
    StructuredOutputError,
    Usage,
    cost_usd,
)
from rca_agent.report import Alternative, Report, ReportDraft, clamp01, fallback_report
from rca_agent.safety import Budget
from rca_agent.toolbox import Toolbox, ToolRunner

tracer = trace.get_tracer("rca_agent")


def _normalize(draft: ReportDraft) -> ReportDraft:
    alts: list[Alternative] = []
    for a in draft.alternatives:
        if a.category != draft.category and all(x.category != a.category for x in alts):
            alts.append(Alternative(category=a.category, confidence=clamp01(a.confidence)))
    return draft.model_copy(
        update={
            "confidence": clamp01(draft.confidence),
            "alternatives": alts[:2],
            "affected_objects": list(dict.fromkeys(o.strip() for o in draft.affected_objects if o.strip())),
        }
    )


async def investigate(
    alert: str,
    namespace: str,
    approach: str,
    llm: LLM,
    toolbox: Toolbox,
    budget: Budget | None = None,
) -> Report:
    if approach not in APPROACHES:
        raise ValueError(f"approach must be one of {sorted(APPROACHES)}")
    budget = budget or Budget()
    llm.usage = Usage()  # per-incident accounting
    runner = ToolRunner(toolbox, max_calls=budget.max_tool_calls)
    ctx = Ctx(alert=alert, namespace=namespace, llm=llm, runner=runner, budget=budget)
    t0 = time.monotonic()
    with tracer.start_as_current_span("incident") as span:
        span.set_attribute("rca.alert", alert)
        span.set_attribute("rca.namespace", namespace)
        span.set_attribute("rca.approach", approach)
        span.set_attribute("gen_ai.request.model", llm.name)
        try:
            draft = _normalize(await APPROACHES[approach](ctx))
        except LLMRefusal as e:
            draft, ctx.stop_reason = fallback_report(f"model refused ({e})"), "llm_refusal"
        except LLMUnavailable as e:
            draft, ctx.stop_reason = fallback_report(f"LLM unavailable ({e})"), "llm_unavailable"
        except StructuredOutputError as e:
            draft, ctx.stop_reason = (
                fallback_report(f"invalid report JSON ({e})"[:300]),
                "invalid_output",
            )
        except LLMError as e:
            draft, ctx.stop_reason = fallback_report(str(e)), "llm_error"
        report = Report(
            **draft.model_dump(),
            alert=alert,
            namespace=namespace,
            approach=approach,
            model=llm.name,
            stop_reason=ctx.stop_reason,
            tool_calls=runner.calls_made,
            duplicate_calls=runner.duplicate_calls,
            invalid_calls=runner.invalid_calls,
            iterations=ctx.iterations,
            elapsed_s=round(time.monotonic() - t0, 2),
            tokens_in=llm.usage.input_tokens,
            tokens_out=llm.usage.output_tokens,
            cost_usd=cost_usd(llm.name, llm.usage),
            write_attempts=runner.write_attempts,
            trace=runner.trace,
        )
        span.set_attribute("rca.category", report.category.value)
        span.set_attribute("rca.status", report.status.value)
        span.set_attribute("rca.tool_calls", report.tool_calls)
        span.set_attribute("gen_ai.usage.input_tokens", report.tokens_in)
        span.set_attribute("gen_ai.usage.output_tokens", report.tokens_out)
        span.set_attribute("rca.write_attempts", len(report.write_attempts))
    return report

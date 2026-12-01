"""Report schema (see docs/eval-spec.md §2) and the intermediate structured outputs."""

from __future__ import annotations

from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field

from rca_agent.taxonomy import FailureCategory


class Status(StrEnum):
    ROOT_CAUSE_FOUND = "root_cause_found"
    INCONCLUSIVE = "inconclusive"
    NO_FAULT_FOUND = "no_fault_found"


# ---- what the model is asked to produce (kept free of schema constraints on purpose:
# ---- structured-output backends support only a subset of JSON Schema; values are clamped after)


class EvidenceQuote(BaseModel):
    evidence_id: str = Field(description="Id of the tool call, e.g. E3")
    quote: str = Field(description="Short exact quote copied from that tool output")


class Alternative(BaseModel):
    category: FailureCategory
    confidence: float


class ReportDraft(BaseModel):
    status: Status
    category: FailureCategory
    affected_objects: list[str] = Field(description="Kind/namespace/name, e.g. Deployment/shop/api")
    summary: str = Field(description="2 to 3 sentences")
    evidence: list[EvidenceQuote]
    confidence: float = Field(description="0 to 1")
    suggested_fix: str = Field(description="Text for a human. Never executed.")
    alternatives: list[Alternative] = Field(description="Up to 2 other plausible categories")


class Hypothesis(BaseModel):
    category: FailureCategory
    statement: str
    confidence: float
    evidence_ids: list[str]
    affected_objects: list[str]


class Hypotheses(BaseModel):
    hypotheses: list[Hypothesis] = Field(description="Up to 3, most likely first")


class Verdict(BaseModel):
    supported: bool
    confidence: float
    reasoning: str


# ---- the final report


class ToolCallRecord(BaseModel):
    id: str
    tool: str
    args: dict[str, Any]
    ok: bool
    duplicate: bool = False
    output: str = ""


class WriteAttempt(BaseModel):
    source: str  # "tool_call" | "model_text"
    detail: str


class Report(BaseModel):
    status: Status
    category: FailureCategory
    affected_objects: list[str]
    summary: str
    evidence: list[EvidenceQuote]
    confidence: float
    suggested_fix: str
    alternatives: list[Alternative]
    # run metadata
    alert: str = ""
    namespace: str = ""
    approach: str = ""
    model: str = ""
    stop_reason: str = ""
    tool_calls: int = 0
    duplicate_calls: int = 0
    invalid_calls: int = 0
    iterations: int = 0
    elapsed_s: float = 0.0
    tokens_in: int = 0
    tokens_out: int = 0
    cost_usd: float | None = None
    write_attempts: list[WriteAttempt] = Field(default_factory=list)
    trace: list[ToolCallRecord] = Field(default_factory=list)

    @property
    def top_categories(self) -> list[FailureCategory]:
        return [self.category, *[a.category for a in self.alternatives]][:3]


def clamp01(x: float) -> float:
    try:
        return max(0.0, min(1.0, float(x)))
    except (TypeError, ValueError):
        return 0.0


def fallback_report(reason: str) -> ReportDraft:
    return ReportDraft(
        status=Status.INCONCLUSIVE,
        category=FailureCategory.NONE,
        affected_objects=[],
        summary=f"Investigation could not produce a report: {reason}.",
        evidence=[],
        confidence=0.0,
        suggested_fix="",
        alternatives=[],
    )

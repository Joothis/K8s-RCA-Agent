"""Ground-truth labels for a benchmark scenario (the `ground_truth:` block of scenario.yaml)."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field, model_validator

from rca_agent.taxonomy import FailureCategory


class ObjectRef(BaseModel):
    """A Kubernetes object the fault affects, e.g. Deployment shop/api."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: str
    name: str
    namespace: str | None = None

    def __str__(self) -> str:
        ns = f"{self.namespace}/" if self.namespace else ""
        return f"{self.kind}/{ns}{self.name}"


class GroundTruth(BaseModel):
    model_config = ConfigDict(extra="forbid")

    category: FailureCategory
    accepted_alternatives: list[FailureCategory] = Field(default_factory=list)
    additional_faults: list[FailureCategory] = Field(
        default_factory=list, description="Other simultaneous faults (multi-fault scenarios)."
    )
    affected_objects: list[ObjectRef] = Field(default_factory=list)
    required_evidence: list[str] = Field(
        default_factory=list,
        description="Keywords a grounded report must quote from tool output.",
    )
    inconclusive_ok: bool = Field(
        default=False, description="An honest 'inconclusive' counts as correct (vague alerts)."
    )

    @model_validator(mode="after")
    def _check_consistency(self) -> GroundTruth:
        if self.category in self.accepted_alternatives:
            raise ValueError("category must not also be listed in accepted_alternatives")
        if self.category is FailureCategory.NONE:
            if self.affected_objects:
                raise ValueError("a 'none' (control) scenario has no affected objects")
        elif not self.affected_objects:
            raise ValueError("a fault scenario must name at least one affected object")
        return self

    def accepts(self, category: FailureCategory) -> bool:
        """True if a reported category counts as a top-1 hit."""
        return category == self.category or category in self.accepted_alternatives

    def with_namespace(self, namespace: str) -> GroundTruth:
        objs = [o if o.namespace else o.model_copy(update={"namespace": namespace}) for o in self.affected_objects]
        return self.model_copy(update={"affected_objects": objs})

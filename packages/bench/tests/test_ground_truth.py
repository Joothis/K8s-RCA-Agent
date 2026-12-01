import pytest
from pydantic import ValidationError

from rca_bench import FailureCategory, GroundTruth


def test_accepts_and_alternatives() -> None:
    gt = GroundTruth(
        category=FailureCategory.PROBE_MISCONFIG,
        accepted_alternatives=[FailureCategory.RESOURCE_LIMITS],
        affected_objects=[{"kind": "Deployment", "name": "slow"}],  # type: ignore[list-item]
    )
    assert gt.accepts(FailureCategory.PROBE_MISCONFIG)
    assert gt.accepts(FailureCategory.RESOURCE_LIMITS)
    assert not gt.accepts(FailureCategory.APP_CRASH)
    assert str(gt.with_namespace("rca-07").affected_objects[0]) == "Deployment/rca-07/slow"


def test_control_scenario_has_no_objects() -> None:
    GroundTruth(category=FailureCategory.NONE)
    with pytest.raises(ValidationError):
        GroundTruth(category=FailureCategory.NONE, affected_objects=[{"kind": "Pod", "name": "x"}])  # type: ignore[list-item]


@pytest.mark.parametrize(
    "bad",
    [
        {"category": "not_a_category"},
        {"category": "resource_limits"},  # a fault needs objects
        {"category": "none", "unknown_field": 1},
        {
            "category": "dns",
            "accepted_alternatives": ["dns"],
            "affected_objects": [{"kind": "Pod", "name": "x"}],
        },
    ],
)
def test_invalid_ground_truth_rejected(bad: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        GroundTruth.model_validate(bad)

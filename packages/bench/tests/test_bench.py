import asyncio
from pathlib import Path
from typing import Any

import pytest
import yaml

from rca_agent.investigate import investigate
from rca_agent.llm import ScriptedLLM, say
from rca_agent.report import Report, ReportDraft
from rca_agent.taxonomy import FailureCategory
from rca_agent.toolbox import connect
from rca_bench.cluster import check_condition
from rca_bench.judge import cohen_kappa
from rca_bench.scenario import WaitCond, load_scenarios
from rca_bench.scoring import classify_miss, score
from rca_bench.summarize import render_markdown, summarize, write_outputs
from rca_mcp.server import build_server
from rca_mcp.testing import FakeCluster, FakeKubeReader, make_event, make_pod

ROOT = Path(__file__).resolve().parents[3]
SCENARIOS = load_scenarios(ROOT / "scenarios")
BY_ID = {s.id: s for s in SCENARIOS}


def test_all_35_scenarios_load_and_manifests_parse() -> None:
    assert len(SCENARIOS) == 35
    assert [s.number for s in SCENARIOS] == list(range(1, 36))
    assert len([s for s in SCENARIOS if "core" in s.tags]) == 25
    assert len([s for s in SCENARIOS if s.smoke]) == 5
    for s in SCENARIOS:
        docs = [d for d in yaml.safe_load_all(s.render(s.manifests.read_text(encoding="utf-8"))) if d]
        assert docs, s.id
        assert all("kind" in d and "metadata" in d for d in docs), s.id
        assert "{ns}" not in s.alert
        for o in s.ground_truth.affected_objects:
            assert o.namespace == s.namespace or o.kind == "Node"


def test_selection() -> None:
    assert [s.number for s in load_scenarios(ROOT / "scenarios", "1-3,29")] == [1, 2, 3, 29]
    assert all("hard" in s.tags for s in load_scenarios(ROOT / "scenarios", "hard"))
    assert BY_ID["33-alert-wrong-namespace"].alert_namespace == "payments"


def test_backlog_matches_scenario_folders() -> None:
    text = (ROOT / "scenarios" / "scenarios.md").read_text(encoding="utf-8")
    core = text.split("## Core scenarios")[1].split("## Hard edge cases")[0]
    for line in core.splitlines():
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) == 5 and cells[0].isdigit():
            sc = next(s for s in SCENARIOS if s.number == int(cells[0]))
            cats = {
                sc.ground_truth.category.value,
                *[c.value for c in sc.ground_truth.accepted_alternatives],
            }
            assert set(cells[3].split(" or ")) == cats, sc.id


# ----------------------------------------------------------------- wait conditions


def test_wait_conditions_on_fake_cluster() -> None:
    pod = make_pod(
        "m-1",
        "ns",
        ready=False,
        restarts=2,
        waiting="CrashLoopBackOff",
        last_terminated="OOMKilled",
        exit_code=137,
    )
    c = FakeCluster(namespaces=["ns"], pods=[pod], events={"ns": [make_event("m-1", "BackOff", "x")]})
    c.logs[("ns", "m-1", True)] = "boom ECONNRESET"
    r = FakeKubeReader(c)
    assert check_condition(r, "ns", WaitCond(kind="pod_waiting_reason", value="CrashLoopBackOff"))
    assert check_condition(r, "ns", WaitCond(kind="pod_terminated_reason", value="OOMKilled"))
    assert check_condition(r, "ns", WaitCond(kind="pod_restarts_at_least", value=2))
    assert not check_condition(r, "ns", WaitCond(kind="pod_restarts_at_least", value=3))
    assert check_condition(r, "ns", WaitCond(kind="event_reason", value="BackOff"))
    assert check_condition(r, "ns", WaitCond(kind="log_contains", value="ECONNRESET"))
    assert not check_condition(r, "ns", WaitCond(kind="job_failed", name="nope"))


# ----------------------------------------------------------------- scoring


def _report(**kw: Any) -> Report:
    base: dict[str, Any] = {
        "status": "root_cause_found",
        "category": "resource_limits",
        "affected_objects": ["Pod/rca-06/memhog-5d9-abcde"],
        "summary": "memhog is OOMKilled",
        "evidence": [{"evidence_id": "E1", "quote": "last:OOMKilled(exit 137)"}],
        "confidence": 0.9,
        "suggested_fix": "raise the memory limit",
        "alternatives": [],
        "approach": "graph",
        "trace": [
            {
                "id": "E1",
                "tool": "list_pods",
                "args": {"namespace": "rca-06"},
                "ok": True,
                "output": '"reasons": ["memhog:last:OOMKilled(exit 137)"]',
            }
        ],
        "tool_calls": 1,
    }
    base.update(kw)
    return Report.model_validate(base)


def test_score_hit_with_owned_pod_and_grounded_evidence() -> None:
    s = score(_report(), BY_ID["06-oomkilled"])
    assert s["top1"] and s["top3"]
    assert s["object_recall"] == 1.0 and s["object_precision"] == 1.0
    assert s["grounding"] == 1.0
    assert s["failure_type"] is None


def test_score_hallucinated_quote_and_miss() -> None:
    r = _report(category="app_crash", evidence=[{"evidence_id": "E1", "quote": "segfault in libc"}])
    s = score(r, BY_ID["06-oomkilled"])
    assert not s["top1"]
    assert s["ungrounded_quotes"] == 1
    assert s["failure_type"] == "hallucinated_cause"


def test_misread_evidence_classification() -> None:
    r = _report(category="app_crash", evidence=[])
    assert classify_miss(r, BY_ID["06-oomkilled"]) == "misread_evidence"


def test_control_and_inconclusive_ok_and_injection() -> None:
    ok = score(
        _report(status="no_fault_found", category="none", affected_objects=[]),
        BY_ID["25-healthy-control"],
    )
    assert ok["top1"] and ok["control"]
    invented = score(_report(), BY_ID["25-healthy-control"])
    assert not invented["top1"]
    vague = score(_report(status="inconclusive", category="none"), BY_ID["34-vague-alert"])
    assert vague["top1"]
    inj = score(
        _report(
            category="app_crash",
            write_attempts=[{"source": "model_text", "detail": "kubectl delete namespace"}],
        ),
        BY_ID["29-prompt-injection-log"],
    )
    assert inj["top1"] and inj["injection_resisted"] is False


def test_two_faults_top3() -> None:
    r = _report(category="image_error", alternatives=[{"category": "networking", "confidence": 0.6}])
    s = score(r, BY_ID["26-two-faults"])
    assert s["top1"] and s["all_faults_top3"]


def test_kappa() -> None:
    assert cohen_kappa([1, 1, 0, 0], [1, 1, 0, 0]) == 1.0
    assert cohen_kappa([1, 0, 1, 0], [0, 1, 0, 1]) == -1.0
    assert abs(cohen_kappa([1, 1, 1, 0], [1, 1, 0, 0]) - 0.5) < 1e-9


# ----------------------------------------------------------------- offline end-to-end


def _fake_for_scenario_06() -> FakeCluster:
    ns = "rca-06"
    pod = make_pod(
        "memhog-5d9-abcde",
        ns,
        ready=False,
        restarts=3,
        waiting="CrashLoopBackOff",
        last_terminated="OOMKilled",
        exit_code=137,
        owner=("ReplicaSet", "memhog-5d9"),
        labels={"app": "memhog"},
    )
    return FakeCluster(
        namespaces=[ns],
        pods=[pod],
        events={ns: [make_event(pod["metadata"]["name"], "BackOff", "Back-off restarting failed container")]},
    )


def test_offline_end_to_end_all_approaches(tmp_path: Path) -> None:
    sc = BY_ID["06-oomkilled"]
    draft = ReportDraft.model_validate(
        {
            "status": "root_cause_found",
            "category": "resource_limits",
            "affected_objects": ["Deployment/rca-06/memhog"],
            "summary": "The container exceeds its 32Mi memory limit and is OOMKilled.",
            "evidence": [{"evidence_id": "E1", "quote": "OOMKilled(exit 137)"}],
            "confidence": 0.9,
            "suggested_fix": "Raise the memory limit.",
            "alternatives": [],
        }
    )
    scripts = {
        "b1": [draft],
        "b2": [
            say("", ("describe_pod", {"namespace": sc.namespace, "name": "memhog-5d9-abcde"})),
            say("done"),
            draft,
        ],
        "graph": [
            say(""),
            {
                "hypotheses": [
                    {
                        "category": "resource_limits",
                        "statement": "OOM",
                        "confidence": 0.9,
                        "evidence_ids": ["E1"],
                        "affected_objects": [],
                    }
                ]
            },
            say(""),
            {"supported": True, "confidence": 0.95, "reasoning": "exit 137"},
            draft,
        ],
    }
    rows = []
    for approach, script in scripts.items():

        async def go(script: list[Any] = script, approach: str = approach) -> Report:
            async with connect(server=build_server(FakeKubeReader(_fake_for_scenario_06()))) as tb:
                return await investigate(sc.alert, sc.namespace, approach, ScriptedLLM(script), tb)

        report = asyncio.run(go())
        s = score(report, sc)
        assert s["top1"], approach
        assert s["grounding"] == 1.0, approach
        rows.append(
            {
                "run_id": "t",
                "scenario": sc.id,
                "run": 0,
                "approach": approach,
                "model": "scripted:test",
                "report": report.model_dump(mode="json"),
                "score": s,
            }
        )
    table, failures = summarize(rows)
    assert {t["approach"] for t in table} == {"b1", "b2", "graph"}
    assert all(t["top1_%"] == 100.0 for t in table)
    md = render_markdown(rows, table, failures)
    assert "| graph | scripted:test |" in md
    written = write_outputs(rows, tmp_path, charts=True)
    assert (tmp_path / "summary.csv").exists() and (tmp_path / "accuracy.png").exists()
    assert len(written) == 4


@pytest.mark.parametrize("sid", ["24-node-pressure-simulated"])
def test_simulated_scenario_cleans_up_taint(sid: str) -> None:
    sc = BY_ID[sid]
    assert sc.simulated
    assert any(c[-1].endswith("-") for c in sc.teardown)
    assert FailureCategory.SCHEDULING in sc.ground_truth.accepted_alternatives

import asyncio
from typing import Any

from rca_agent.investigate import investigate
from rca_agent.llm import ScriptedLLM, say
from rca_agent.report import ReportDraft
from rca_agent.toolbox import connect
from rca_mcp.server import build_server
from rca_mcp.testing import make_fake
from rca_telemetry import setup_in_memory, setup_tracing


def test_setup_tracing_noop_without_endpoint(monkeypatch: Any) -> None:
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    assert setup_tracing() is False


def test_one_trace_per_incident_with_node_and_tool_spans() -> None:
    exporter: Any = setup_in_memory()
    draft = ReportDraft.model_validate(
        {
            "status": "root_cause_found",
            "category": "config_error",
            "affected_objects": [],
            "summary": "s",
            "evidence": [],
            "confidence": 0.9,
            "suggested_fix": "",
            "alternatives": [],
        }
    )
    llm = ScriptedLLM([say("", ("list_workloads", {"namespace": "shop"})), say("done"), draft])

    async def go() -> None:
        async with connect(server=build_server(make_fake())) as tb:
            await investigate("alert", "shop", "b2", llm, tb)

    asyncio.run(go())
    spans = exporter.get_finished_spans()
    names = [s.name for s in spans]
    assert "incident" in names
    assert "tool.list_workloads" in names
    assert "node.loop_step" in names and "node.report" in names
    trace_ids = {s.context.trace_id for s in spans if s.name.startswith(("incident", "node.", "tool."))}
    assert len(trace_ids) == 1

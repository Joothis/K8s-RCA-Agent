"""Launches the real MCP server as a subprocess over stdio (no cluster needed)."""

import asyncio
import json
from pathlib import Path

from rca_agent.toolbox import connect


def test_stdio_server_starts_and_reports_unreachable_cluster_as_data(tmp_path: Path) -> None:
    missing = tmp_path / "missing.kubeconfig"
    audit = tmp_path / "audit.jsonl"

    async def go() -> tuple[set[str], dict[str, object]]:
        async with connect(kubeconfig=str(missing), audit_log=str(audit)) as tb:
            ok, text = await tb.call("list_pods", {"namespace": "default"})
            assert ok
            return {s.name for s in tb.specs}, json.loads(text)

    names, data = asyncio.run(go())
    assert "get_pod_logs" in names and len(names) == 14
    assert data["error"]["status"] == "unreachable"  # type: ignore[index]
    assert json.loads(audit.read_text().splitlines()[0])["tool"] == "list_pods"

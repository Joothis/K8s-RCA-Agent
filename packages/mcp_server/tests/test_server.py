import json
from pathlib import Path

import pytest
from mcp import Client

from rca_mcp.audit import AuditLog
from rca_mcp.server import build_server
from rca_mcp.testing import make_fake
from rca_mcp.tools import TOOL_NAMES

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


async def test_server_exposes_exactly_the_allowlist(tmp_path: Path) -> None:
    server = build_server(make_fake(), AuditLog(tmp_path / "audit.jsonl"))
    async with Client(server) as client:
        listed = await client.list_tools()
        names = {t.name for t in listed.tools}
        assert names == set(TOOL_NAMES)
        for t in listed.tools:
            assert t.annotations is not None and t.annotations.read_only_hint is True


async def test_call_tool_and_audit(tmp_path: Path) -> None:
    audit = tmp_path / "audit.jsonl"
    server = build_server(make_fake(), AuditLog(audit))
    async with Client(server) as client:
        res = await client.call_tool("list_pods", {"namespace": "shop"})
        assert not res.is_error
        data = json.loads(res.content[0].text)  # type: ignore[union-attr]
        assert data["unhealthy_count"] == 1
        bad = await client.call_tool("describe_pod", {"namespace": "shop"})  # missing name
        assert bad.is_error
    lines = [json.loads(x) for x in audit.read_text().splitlines()]
    assert lines[0]["tool"] == "list_pods"
    assert all(entry["verb"] == "read" for entry in lines)

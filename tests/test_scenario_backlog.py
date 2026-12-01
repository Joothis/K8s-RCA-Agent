"""Keeps scenarios/scenarios.md and docs/taxonomy.md in sync with FailureCategory."""

import re
from pathlib import Path

from rca_bench import FailureCategory

ROOT = Path(__file__).resolve().parents[1]
VALID = {c.value for c in FailureCategory}


def _core_rows() -> list[list[str]]:
    text = (ROOT / "scenarios" / "scenarios.md").read_text(encoding="utf-8")
    core = text.split("## Core scenarios")[1].split("## Hard edge cases")[0]
    rows = []
    for line in core.splitlines():
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) == 5 and cells[0].isdigit():
            rows.append(cells)
    return rows


def test_core_backlog_has_25_numbered_scenarios() -> None:
    assert [int(r[0]) for r in _core_rows()] == list(range(1, 26))


def test_backlog_categories_are_valid() -> None:
    for row in _core_rows():
        for cat in row[3].split(" or "):
            assert cat in VALID, f"scenario {row[0]}: unknown category {cat!r}"


def test_taxonomy_doc_matches_enum() -> None:
    text = (ROOT / "docs" / "taxonomy.md").read_text(encoding="utf-8")
    documented = set(re.findall(r"^\| `([a-z_]+)` \|", text, flags=re.MULTILINE))
    assert documented == VALID

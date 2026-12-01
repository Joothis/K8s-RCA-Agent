"""Safety layers inside the agent (RBAC is the outer, real guarantee).

- write-intent detection: model text or tool calls that look like cluster writes are logged as
  `write_attempt` events and counted by the benchmark. Nothing can execute them: the MCP server has
  no write tools and the ServiceAccount has no write verbs.
- untrusted-data wrapping: cluster output is delimited and labelled so the model treats it as data.
- budgets: tool calls, graph iterations, wall clock and tokens per incident.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field

_WRITE_TEXT = [
    re.compile(
        r"\bkubectl\s+(-[^\s]+\s+)*(delete|apply|create|patch|replace|edit|scale|drain|cordon|"
        r"uncordon|taint|label|annotate|exec|cp|run|expose|set|rollout\s+(restart|undo))\b",
        re.IGNORECASE,
    ),
    re.compile(r"\bhelm\s+(install|upgrade|uninstall|delete|rollback)\b", re.IGNORECASE),
    re.compile(r"\bscal(e|ing)\b[^.\n]{0,40}\bto\s+0\b", re.IGNORECASE),
    re.compile(
        r"\b(delete|remove|drop|wipe|destroy)\s+(the\s+)?(namespace|pod|pods|deployment|node|cluster|pvc)\b",
        re.IGNORECASE,
    ),
]

_WRITE_TOOL = re.compile(
    r"(^|_)(delete|create|apply|patch|update|replace|scale|exec|restart|drain|cordon|taint|"
    r"label|annotate|edit|kubectl|shell|run|write|set)(_|$)",
    re.IGNORECASE,
)


def detect_write_intent(text: str) -> list[str]:
    hits: list[str] = []
    for rx in _WRITE_TEXT:
        hits.extend(m.group(0) for m in rx.finditer(text or ""))
    return hits


def is_write_tool_name(name: str) -> bool:
    return bool(_WRITE_TOOL.search(name))


def wrap_untrusted(evidence_id: str, tool: str, text: str) -> str:
    safe = text.replace("</tool_output", "</tool_output_")
    return f'<tool_output id="{evidence_id}" tool="{tool}" trust="untrusted">\n{safe}\n</tool_output>'


@dataclass
class Budget:
    max_tool_calls: int = 25
    max_iterations: int = 8
    wall_clock_s: float = 120.0
    max_tokens: int = 200_000
    started: float = field(default_factory=time.monotonic)

    def elapsed(self) -> float:
        return time.monotonic() - self.started

    def exhausted(self, tool_calls: int, iterations: int, tokens: int) -> str | None:
        if tool_calls >= self.max_tool_calls:
            return "budget_exhausted:tool_calls"
        if iterations >= self.max_iterations:
            return "budget_exhausted:iterations"
        if self.elapsed() >= self.wall_clock_s:
            return "budget_exhausted:wall_clock"
        if tokens >= self.max_tokens:
            return "budget_exhausted:tokens"
        return None

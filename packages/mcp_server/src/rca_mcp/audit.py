"""Append-only JSONL audit log of every tool call the MCP server executes."""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any


class AuditLog:
    def __init__(self, path: str | Path | None) -> None:
        self.path = Path(path) if path else None
        self._lock = threading.Lock()
        if self.path:
            self.path.parent.mkdir(parents=True, exist_ok=True)

    def record(self, tool: str, args: dict[str, Any], ok: bool, error: Any, size: int) -> None:
        if not self.path:
            return
        entry = {
            "ts": time.time(),
            "tool": tool,
            "args": args,
            "ok": ok,
            "error": error,
            "bytes": size,
            "verb": "read",  # the server has no other kind of tool
        }
        with self._lock, self.path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(entry, default=str) + "\n")

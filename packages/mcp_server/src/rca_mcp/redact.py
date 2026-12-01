"""Redaction applied to every tool output before it can reach a model.

Defence in depth: RBAC already forbids reading Secrets, but env values, tokens and keys still leak
into logs, annotations and command lines, so everything textual goes through `redact_text`.
"""

from __future__ import annotations

import re
from typing import Any

REDACTED = "<redacted>"

_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    # PEM private keys / certificates
    (
        re.compile(
            r"-----BEGIN [A-Z ]*(PRIVATE KEY|CERTIFICATE)-----.*?-----END [A-Z ]*-----",
            re.DOTALL,
        ),
        "<redacted-pem>",
    ),
    # JWTs (three base64url segments, header starts with eyJ)
    (
        re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b"),
        "<redacted-jwt>",
    ),
    # AWS-style access key ids and secret keys
    (re.compile(r"\b(AKIA|ASIA|AGPA|AIDA|AROA)[A-Z0-9]{16}\b"), "<redacted-aws-key>"),
    (
        re.compile(r"(?i)(aws_secret_access_key\s*[=:]\s*)[A-Za-z0-9/+=]{40}"),
        r"\1" + REDACTED,
    ),
    # Common vendor tokens
    (re.compile(r"\b(ghp|gho|ghs|ghu|github_pat)_[A-Za-z0-9_]{20,}\b"), "<redacted-token>"),
    (re.compile(r"\bxox[abposr]-[A-Za-z0-9-]{10,}\b"), "<redacted-token>"),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b"), "<redacted-token>"),
    # Authorization headers
    (re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]{16,}"), r"\1 " + REDACTED),
    # key=value / key: value where the key looks secret
    (
        re.compile(
            r"(?i)\b([A-Za-z0-9_.-]*(password|passwd|pwd|secret|token|api[_-]?key|access[_-]?key|"
            r"private[_-]?key|credential)[A-Za-z0-9_.-]*)(\"?\s*[=:]\s*\"?)([^\s\"',;]+)"
        ),
        r"\1\3" + REDACTED,
    ),
    # Credentials embedded in URLs: scheme://user:pass@host
    (re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*://[^/\s:@]+:)[^@\s/]+@"), r"\1" + REDACTED + "@"),
    # Long base64 blobs (likely encoded secrets / certs)
    (re.compile(r"\b[A-Za-z0-9+/]{48,}={0,2}(?![A-Za-z0-9+/=])"), "<redacted-base64>"),
]


def redact_text(text: str) -> str:
    for pattern, repl in _PATTERNS:
        text = pattern.sub(repl, text)
    return text


def redact(value: Any) -> Any:
    """Recursively redact strings inside JSON-like data."""
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, dict):
        return {k: redact(v) for k, v in value.items()}
    if isinstance(value, list):
        return [redact(v) for v in value]
    return value


def truncate(text: str, max_chars: int) -> str:
    if len(text) <= max_chars:
        return text
    return text[: max_chars - 15] + "…[truncated]"

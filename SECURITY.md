# Security policy

## Design guarantees

This project is **read-only by design** (see [ADR-0001](docs/adr/0001-read-only-local-first-eval-first.md)):

- The agent talks to Kubernetes only through a dedicated ServiceAccount whose ClusterRole grants
  `get`, `list` and `watch` and nothing else. No `create`, `update`, `patch`, `delete` or `exec`.
- The MCP server registers a fixed allowlist of read-only tools. There is no generic
  `kubectl` passthrough.
- Secret **values** are never read; only keys are listed.
- Tool output is redacted (env values, tokens, JWTs, cloud-style keys, base64 blobs) before it
  reaches a model.
- Logs, events and annotations are treated as untrusted input (prompt-injection defence).

## Reporting a vulnerability

Please do not open a public issue for security problems. Use GitHub's
"Report a vulnerability" (private security advisory) on this repository. Expect a first reply
within 7 days.

## Scope

This project is intended for local and test clusters (kind/k3d). Do not point it at a production
cluster you do not own.

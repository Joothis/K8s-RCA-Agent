# ADR-0001: Read-only, local-first, eval-first

- **Status:** Accepted
- **Date:** 2026-11-29

## Context

LLM agents that touch infrastructure are risky: a wrong plan, a hallucinated command or a
prompt injection hidden in a log line can turn a diagnosis into an outage. Most published agent demos
also show anecdotes rather than measured results, so it is hard to tell whether an agent is any better
than a single prompt.

This project wants to show, in public and with numbers, that a reliable, safe and observable
Kubernetes RCA agent can be built.

## Decision

1. **Read-only.**
   - The agent's ServiceAccount is bound to a ClusterRole that allows only `get`, `list` and `watch`
     on the resources the tools need. There's no `create/update/patch/delete`, and no `pods/exec`.
     RBAC is the real guarantee: the agent can't write even if the code is wrong.
   - The MCP server registers a fixed allowlist of read-only tools. There's no generic `kubectl`
     passthrough, no exec, no port-forward, and no reading of Secret values.
   - Suggested fixes in reports are text only and are never executed.
   - Write-like intent in model output ("kubectl delete", "scale to 0") is logged as a
     `write_attempt` event and counted in the benchmark.
2. **Local-first.** Everything runs on a laptop: kind (or k3d) clusters, self-hosted tracing
   (Langfuse or Arize Phoenix in Docker), and optionally a local model through Ollama. One command
   brings up a cluster, injects a fault, runs the agent and prints a report in under 10 minutes.
3. **Eval-first.** The [eval spec](../eval-spec.md), the failure [taxonomy](../taxonomy.md) and the
   ground-truth format are merged **before** any agent code. The agent is always compared against two
   baselines (B1 single-shot, B2 plain tool loop) on at least two models.

## Consequences

- Some faults can't be reproduced faithfully on kind (real node pressure, cloud load balancers).
  They're marked *simulated* or left out, and listed under limitations.
- The agent can never "fix" anything. That's intentional, and it keeps the safety story simple and
  verifiable through the audit log plus RBAC.
- Benchmark runs cost money. The cheap model is used for development, and the expensive model only
  for final runs, with costs logged.
- Results may look worse than demos elsewhere. Control and red-herring scenarios, and an honest
  error analysis, are part of the deliverable.

## Non-goals (v1)

- Automatic remediation
- Multi-cluster support
- A web UI
- Remote MCP with OAuth (a separate later project)
- Fine-tuning

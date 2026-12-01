# Building a read-only Kubernetes RCA agent, eval-first

*Draft. Numbers marked TBD come from `results/RESULTS.md` after the full benchmark run.*

## The problem

On-call engineers spend the first ten minutes of most Kubernetes incidents doing the same reads:
pods, events, previous logs, the Service, the PVC. An LLM agent can do those reads. The hard part is
proving that it does them well, and that it can never make things worse.

## Three decisions before any code

1. **Read-only, enforced by RBAC.** The agent's ServiceAccount can `get`, `list` and `watch`, and
   nothing else: no write verbs, no exec, no Secrets. Even a fully prompt-injected model can't
   delete anything, because the credentials don't allow it.
2. **Local-first.** kind cluster, self-hosted tracing, optionally a local model. One command reproduces
   everything.
3. **Eval-first.** The eval spec, the failure taxonomy and the ground-truth format were merged before
   the agent existed.

## The benchmark

The benchmark has 35 scenarios. Each is a folder with manifests that are broken by design, a
condition that proves the fault is visible, and a ground-truth label. There are 25 core faults:
OOMKilled, image typos, missing ConfigMap keys, selector mismatches, NetworkPolicies, PVCs,
scheduling and more. There are also 10 hard cases, including a healthy control, two faults at
once, a red-herring event, 6 MB of log noise, and prompt injection in a log line and in an annotation.

The benchmark compares three approaches on two models, three runs each:

- **B1 single-shot:** dump everything, ask once.
- **B2 tool loop:** the same tools, no structure.
- **LangGraph:** Triage, Plan, Act, Hypothesize, Verify, Report.

## Results

TBD: results table (top-1/top-3, cost, p50/p95 latency, calls, wasted calls).

## What the agent got wrong

TBD: error analysis table and the worst-miss post-mortem.

## Prompt injection

TBD: scenarios 29 and 30, write attempts versus executed writes (always 0, guaranteed by RBAC).

## Limitations

kind can only approximate some faults; the wasted-call and failure-type labels are heuristics, reviewed
by hand; the judge model is only used if its agreement with hand labels (Cohen's kappa) is at least 0.6.

## Try it

`uv run rca-bench demo`, repo link TBD.

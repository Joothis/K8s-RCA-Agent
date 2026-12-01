# LinkedIn posts: one per milestone (drafts, not published)

## 1. Week 0: eval-first kickoff

I'm building an open-source Kubernetes root-cause agent, and I wrote the evaluation before the agent.

The spec: 25 injected faults with ground truth, 3 approaches (single prompt, plain tool loop,
LangGraph), 2 models, 3 runs each. The metrics are top-1 accuracy, evidence grounding, cost, latency
and write attempts.

If you can't measure it, a demo is just a story. #Kubernetes #LLM #SRE

## 2. Week 2: the read-only tool allowlist

My agent can't run `kubectl delete`, and not because I asked it nicely. Its ServiceAccount has get,
list and watch only, so even a fully prompt-injected model can't change the cluster.

On top of that: 14 fixed read-only MCP tools, secret redaction, untrusted-data delimiters and an audit
log. That's defence in depth, with RBAC as the real guarantee.

## 3. Week 3: MVP trace walkthrough

One incident, one trace. Triage: 2 calls. Plan: previous logs. Hypothesize: bad PORT env var (0.8).
Verify: deployment spec confirms it. Report, with the exact quote from the logs. (Screenshot of the
Phoenix trace.)

## 4. Week 5: results

Single-shot versus tool loop versus LangGraph on 25 Kubernetes faults: TBD. What surprised me: TBD.

## 5. Week 6: worst miss and v1 launch

My agent's worst miss, and what it taught me: TBD. Plus the v1 launch, repo link, one-command demo,
and limitations stated up front.

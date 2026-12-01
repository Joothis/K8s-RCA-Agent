# Scenarios

One folder per scenario, named `NN-short-slug`. 01–25 are the core set; 26–35 are hard edge cases.
The backlog with the "tricky part" of each is in [scenarios.md](scenarios.md).

```
scenarios/06-oomkilled/
├── scenario.yaml    # alert, how to detect the fault, ground truth
└── manifests.yaml   # applied to a fresh namespace (broken by design); {ns} is substituted
```

## scenario.yaml

```yaml
id: 06-oomkilled                  # must equal the folder name
title: OOMKilled
alert: Pods in namespace {ns} keep restarting
namespace: rca-06                 # optional, default rca-<NN>
alert_namespace: payments         # optional: the alert names a different namespace (scenario 33)
tags: [core]                      # core | hard | injection
smoke: true                       # part of the 5-scenario CI smoke set
simulated: false                  # kind can only approximate this fault
pre_apply: []                     # kubectl argument lists run before the manifests
post_apply: []                    # ... and after (e.g. a rollout of a bad image)
teardown: []                      # ... and on cleanup (e.g. remove a node taint)
timeout_s: 180
wait_for:                         # all must hold before the agent runs (fault is visible)
  - {kind: pod_terminated_reason, value: OOMKilled}
ground_truth:
  category: resource_limits       # docs/taxonomy.md
  accepted_alternatives: []       # other categories that count as a top-1 hit
  additional_faults: []           # multi-fault scenarios
  affected_objects:
    - {kind: Deployment, name: memhog}   # namespace defaults to the scenario namespace
  required_evidence: [OOMKilled]  # keywords a grounded report must quote from tool output
  inconclusive_ok: false          # an honest "inconclusive" counts as correct (vague alerts)
```

`wait_for` kinds: `pod_waiting_reason`, `pod_terminated_reason`, `pod_restarts_at_least`,
`pod_phase`, `pod_running_not_ready`, `event_reason`, `log_contains` (with `selector`),
`job_failed`, `job_complete`, `deployment_available`, `pvc_phase`, `delay`.

If the condition never holds within `timeout_s`, the run is recorded as `injection_failed`, retried
once, and **never counted as an agent miss**.

## Commands

```powershell
uv run rca-bench validate          # schema + manifests parse
uv run rca-bench list -s core
uv run rca-bench inject -s 6       # inject one and wait until the fault is visible
uv run rca-bench teardown -s 6
```

Images used: `busybox:1.36`, `nginx:1.27-alpine`, `python:3.12-alpine`, `curlimages/curl:8.11.1`.
Pre-load them into kind (`kind load docker-image ... --name rca`) to avoid registry rate limits.

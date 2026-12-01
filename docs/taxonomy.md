# Failure taxonomy

Every report's `category` and every scenario's ground truth uses exactly one of these values. The
source of truth in code is `rca_agent.taxonomy.FailureCategory`, and a unit test keeps this file and
the scenario backlog in sync with it.

| Category | Meaning | Typical evidence |
|---|---|---|
| `config_error` | App or pod config is wrong (bad env var, wrong command/args, bad rollout config) | Previous logs, exit code 1/127 |
| `missing_config_or_secret` | A referenced ConfigMap/Secret or key doesn't exist | `CreateContainerConfigError` event |
| `image_error` | Image can't be pulled (bad tag, private registry without a pull secret) | `ErrImagePull`, `ImagePullBackOff` event message |
| `resource_limits` | Limits too low for the workload (OOMKilled, CPU throttling) | Exit code 137, reason `OOMKilled` |
| `probe_misconfig` | Liveness/readiness probe points at the wrong port/path or is too tight | Probe failure events, healthy app logs |
| `networking` | Service selector/targetPort mismatch, NetworkPolicy blocks traffic | No/incorrect endpoints, policy objects |
| `dns` | Name resolution fails (misspelled service name) | Resolution errors in client logs |
| `dependency_down` | A workload this one depends on is unavailable | Errors in the dependant; the dependency has 0 ready replicas |
| `storage` | PVC can't bind (missing StorageClass, etc.) | PVC `Pending`, provisioning events |
| `scheduling` | Pod can't be placed (insufficient resources, selector/taint mismatch) | `FailedScheduling` event |
| `app_crash` | The application itself crashes (exception, failing Job script) | Stack trace in previous logs, Job `BackoffLimitExceeded` |
| `rbac` | The *app's* ServiceAccount lacks permissions | `Forbidden` in app logs |
| `node_problem` | Node condition/pressure/taint causes the failure | Node conditions, taints |
| `none` | No fault present (control scenarios) | Healthy pods, no relevant warnings |

Scenarios may list **accepted alternative categories** when two causes are both valid (for example,
CPU throttling that makes a probe fail is accepted as `probe_misconfig` or `resource_limits`).

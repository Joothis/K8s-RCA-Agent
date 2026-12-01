"""Fixed failure taxonomy shared by reports and ground truth. See docs/taxonomy.md."""

from enum import StrEnum


class FailureCategory(StrEnum):
    CONFIG_ERROR = "config_error"
    MISSING_CONFIG_OR_SECRET = "missing_config_or_secret"
    IMAGE_ERROR = "image_error"
    RESOURCE_LIMITS = "resource_limits"
    PROBE_MISCONFIG = "probe_misconfig"
    NETWORKING = "networking"
    DNS = "dns"
    DEPENDENCY_DOWN = "dependency_down"
    STORAGE = "storage"
    SCHEDULING = "scheduling"
    APP_CRASH = "app_crash"
    RBAC = "rbac"
    NODE_PROBLEM = "node_problem"
    NONE = "none"


CATEGORY_HELP: dict[FailureCategory, str] = {
    FailureCategory.CONFIG_ERROR: "app/pod config wrong: bad env var, wrong command/args, bad rollout config",
    FailureCategory.MISSING_CONFIG_OR_SECRET: "a referenced ConfigMap/Secret or key does not exist",
    FailureCategory.IMAGE_ERROR: "image cannot be pulled: bad tag, private registry without pull secret",
    FailureCategory.RESOURCE_LIMITS: "limits too low: OOMKilled, CPU throttling",
    FailureCategory.PROBE_MISCONFIG: "liveness/readiness probe wrong port/path or too tight",
    FailureCategory.NETWORKING: "Service selector/targetPort mismatch, NetworkPolicy blocking traffic",
    FailureCategory.DNS: "name resolution fails (e.g. misspelled service name)",
    FailureCategory.DEPENDENCY_DOWN: "a workload this one depends on is unavailable",
    FailureCategory.STORAGE: "PVC cannot bind (missing StorageClass, etc.)",
    FailureCategory.SCHEDULING: "pod cannot be placed: insufficient resources, selector/taint mismatch",
    FailureCategory.APP_CRASH: "the application itself crashes: exception, failing Job script",
    FailureCategory.RBAC: "the app's own ServiceAccount lacks permissions (Forbidden)",
    FailureCategory.NODE_PROBLEM: "node condition/pressure/taint causes the failure",
    FailureCategory.NONE: "no fault present",
}

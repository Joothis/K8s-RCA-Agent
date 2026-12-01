"""In-memory KubeReader and object builders for unit tests (no cluster needed)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from rca_mcp.kube import J, KubeError


def _not_found(kind: str, name: str) -> KubeError:
    return KubeError(404, "NotFound", f'{kind} "{name}" not found')


def make_pod(
    name: str,
    namespace: str = "default",
    phase: str = "Running",
    ready: bool = True,
    restarts: int = 0,
    waiting: str | None = None,
    last_terminated: str | None = None,
    exit_code: int | None = None,
    labels: dict[str, str] | None = None,
    owner: tuple[str, str] | None = None,
    annotations: dict[str, str] | None = None,
    container: J | None = None,
    conditions: list[J] | None = None,
) -> J:
    state: J = {"running": {"startedAt": "2026-11-29T10:00:00Z"}}
    if waiting:
        state = {"waiting": {"reason": waiting, "message": f"{waiting} message"}}
    last: J = {}
    if last_terminated:
        last = {
            "terminated": {
                "reason": last_terminated,
                "exitCode": exit_code if exit_code is not None else 1,
            }
        }
    meta: J = {"name": name, "namespace": namespace, "labels": labels or {"app": name}}
    if owner:
        meta["ownerReferences"] = [{"kind": owner[0], "name": owner[1]}]
    if annotations:
        meta["annotations"] = annotations
    return {
        "metadata": meta,
        "spec": {
            "containers": [container or {"name": "app", "image": "busybox:1.36"}],
            "nodeName": "kind-control-plane",
        },
        "status": {
            "phase": phase,
            "conditions": conditions or [],
            "containerStatuses": [
                {
                    "name": (container or {}).get("name", "app"),
                    "ready": ready,
                    "restartCount": restarts,
                    "state": state,
                    "lastState": last,
                }
            ],
        },
    }


def make_event(
    obj_name: str,
    reason: str,
    message: str,
    kind: str = "Pod",
    type_: str = "Warning",
    ts: str = "2026-11-29T10:05:00Z",
) -> J:
    return {
        "type": type_,
        "reason": reason,
        "message": message,
        "involvedObject": {"kind": kind, "name": obj_name},
        "count": 1,
        "lastTimestamp": ts,
    }


@dataclass
class FakeCluster:
    namespaces: list[str] = field(default_factory=lambda: ["default"])
    pods: list[J] = field(default_factory=list)
    events: dict[str, list[J]] = field(default_factory=dict)
    logs: dict[tuple[str, str, bool], str] = field(default_factory=dict)  # (ns, pod, previous)
    workloads: dict[tuple[str, str], list[J]] = field(default_factory=dict)  # (ns, kind)
    services: dict[str, list[J]] = field(default_factory=dict)
    endpoints: dict[tuple[str, str], J] = field(default_factory=dict)
    network_policies: dict[str, list[J]] = field(default_factory=dict)
    pvcs: dict[str, list[J]] = field(default_factory=dict)
    storage_classes: list[str] = field(default_factory=lambda: ["standard"])
    nodes: list[J] = field(default_factory=list)
    metrics: dict[str, list[J]] | None = None  # None => metrics-server not installed
    configmaps: dict[tuple[str, str], J] = field(default_factory=dict)
    fail: dict[str, KubeError] = field(default_factory=dict)  # method name -> error to raise
    calls: list[str] = field(default_factory=list)


class FakeKubeReader:
    def __init__(self, cluster: FakeCluster) -> None:
        self.c = cluster

    def _enter(self, method: str) -> None:
        self.c.calls.append(method)
        if method in self.c.fail:
            raise self.c.fail[method]
        if "*" in self.c.fail:
            raise self.c.fail["*"]

    def list_namespaces(self) -> list[J]:
        self._enter("list_namespaces")
        return [{"metadata": {"name": n}, "status": {"phase": "Active"}} for n in self.c.namespaces]

    def list_pods(self, namespace: str | None, label_selector: str | None = None, limit: int = 200) -> list[J]:
        self._enter("list_pods")
        pods = [p for p in self.c.pods if namespace is None or p["metadata"]["namespace"] == namespace]
        if label_selector:
            want = dict(kv.split("=", 1) for kv in label_selector.split(","))
            pods = [p for p in pods if all(p["metadata"].get("labels", {}).get(k) == v for k, v in want.items())]
        return pods[:limit]

    def read_pod(self, namespace: str, name: str) -> J:
        self._enter("read_pod")
        for p in self.c.pods:
            if p["metadata"]["namespace"] == namespace and p["metadata"]["name"] == name:
                return p
        raise _not_found("pods", name)

    def read_pod_log(
        self,
        namespace: str,
        name: str,
        container: str | None,
        previous: bool,
        tail_lines: int | None,
        limit_bytes: int,
    ) -> str:
        self._enter("read_pod_log")
        key = (namespace, name, previous)
        if key not in self.c.logs:
            if previous:
                raise KubeError(
                    400,
                    "BadRequest",
                    f'previous terminated container "app" in pod "{name}" not found',
                )
            self.read_pod(namespace, name)
            return ""
        text = self.c.logs[key][-limit_bytes:]
        if tail_lines:
            text = "\n".join(text.splitlines()[-tail_lines:])
        return text

    def list_events(self, namespace: str) -> list[J]:
        self._enter("list_events")
        return list(self.c.events.get(namespace, []))

    def list_workloads(self, namespace: str, kind: str) -> list[J]:
        self._enter("list_workloads")
        return list(self.c.workloads.get((namespace, kind), []))

    def read_workload(self, namespace: str, kind: str, name: str) -> J:
        self._enter("read_workload")
        for w in self.c.workloads.get((namespace, kind), []):
            if w["metadata"]["name"] == name:
                return w
        raise _not_found(kind.lower() + "s", name)

    def list_replicasets(self, namespace: str) -> list[J]:
        return self.list_workloads(namespace, "ReplicaSet")

    def list_services(self, namespace: str) -> list[J]:
        self._enter("list_services")
        return list(self.c.services.get(namespace, []))

    def read_service(self, namespace: str, name: str) -> J:
        self._enter("read_service")
        for s in self.c.services.get(namespace, []):
            if s["metadata"]["name"] == name:
                return s
        raise _not_found("services", name)

    def read_endpoints(self, namespace: str, name: str) -> J:
        self._enter("read_endpoints")
        return self.c.endpoints.get((namespace, name), {"subsets": []})

    def list_network_policies(self, namespace: str) -> list[J]:
        self._enter("list_network_policies")
        return list(self.c.network_policies.get(namespace, []))

    def list_pvcs(self, namespace: str) -> list[J]:
        self._enter("list_pvcs")
        return list(self.c.pvcs.get(namespace, []))

    def read_storage_class(self, name: str) -> J:
        self._enter("read_storage_class")
        if name in self.c.storage_classes:
            return {"metadata": {"name": name}}
        raise _not_found("storageclasses.storage.k8s.io", name)

    def list_nodes(self) -> list[J]:
        self._enter("list_nodes")
        return list(self.c.nodes)

    def list_pod_metrics(self, namespace: str) -> list[J]:
        self._enter("list_pod_metrics")
        if self.c.metrics is None:
            raise KubeError(404, "NotFound", "the server could not find the requested resource")
        return list(self.c.metrics.get(namespace, []))

    def read_configmap(self, namespace: str, name: str) -> J:
        self._enter("read_configmap")
        if (namespace, name) in self.c.configmaps:
            return self.c.configmaps[(namespace, name)]
        raise _not_found("configmaps", name)


def crashloop_cluster(namespace: str = "shop") -> FakeCluster:
    """A small reusable fixture: one pod in CrashLoopBackOff with a config error in previous logs."""
    pod = make_pod(
        "api-7d9f-abcde",
        namespace,
        ready=False,
        restarts=5,
        waiting="CrashLoopBackOff",
        last_terminated="Error",
        exit_code=1,
        owner=("ReplicaSet", "api-7d9f"),
        labels={"app": "api"},
    )
    healthy = make_pod("web-5c6d-fghij", namespace, labels={"app": "web"})
    return FakeCluster(
        namespaces=["default", namespace],
        pods=[pod, healthy],
        events={
            namespace: [
                make_event("api-7d9f-abcde", "BackOff", "Back-off restarting failed container app"),
            ]
        },
        logs={
            (
                namespace,
                "api-7d9f-abcde",
                True,
            ): "starting api\nERROR: invalid value for PORT: 'eighty' (expected integer)\nexiting",
        },
        workloads={
            (namespace, "Deployment"): [
                {
                    "metadata": {"name": "api", "namespace": namespace, "uid": "u1"},
                    "spec": {
                        "replicas": 1,
                        "selector": {"matchLabels": {"app": "api"}},
                        "template": {
                            "spec": {
                                "containers": [
                                    {
                                        "name": "app",
                                        "image": "busybox:1.36",
                                        "env": [{"name": "PORT", "value": "eighty"}],
                                    }
                                ]
                            }
                        },
                    },
                    "status": {"readyReplicas": 0},
                }
            ]
        },
        nodes=[
            {
                "metadata": {"name": "kind-control-plane", "labels": {}},
                "spec": {},
                "status": {"conditions": [{"type": "Ready", "status": "True"}]},
            }
        ],
    )


def make_fake(cluster: FakeCluster | None = None) -> FakeKubeReader:
    return FakeKubeReader(cluster or crashloop_cluster())


__all__: list[Any] = [
    "FakeCluster",
    "FakeKubeReader",
    "crashloop_cluster",
    "make_event",
    "make_fake",
    "make_pod",
]

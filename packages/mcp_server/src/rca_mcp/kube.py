"""Thin read-only access layer over the Kubernetes API.

`KubeReader` is the only thing the tools talk to. Every method returns plain JSON-like dicts in the
API's camelCase shape (what `kubectl get -o json` returns), so tests can use fixtures and the real
implementation stays a few lines per call. There are deliberately no write methods.
"""

from __future__ import annotations

from typing import Any, Protocol

J = dict[str, Any]

REQUEST_TIMEOUT_S = 10


class KubeError(Exception):
    """An API failure returned to the model as data, never raised past a tool."""

    def __init__(self, status: int | str, reason: str, message: str = "") -> None:
        super().__init__(f"{status} {reason}: {message}")
        self.status = status
        self.reason = reason
        self.message = message

    def as_dict(self) -> J:
        return {"status": self.status, "reason": self.reason, "message": self.message[:500]}


class KubeReader(Protocol):
    def list_namespaces(self) -> list[J]: ...
    def list_pods(self, namespace: str | None, label_selector: str | None = None, limit: int = 200) -> list[J]: ...
    def read_pod(self, namespace: str, name: str) -> J: ...
    def read_pod_log(
        self,
        namespace: str,
        name: str,
        container: str | None,
        previous: bool,
        tail_lines: int | None,
        limit_bytes: int,
    ) -> str: ...
    def list_events(self, namespace: str) -> list[J]: ...
    def list_workloads(self, namespace: str, kind: str) -> list[J]: ...
    def read_workload(self, namespace: str, kind: str, name: str) -> J: ...
    def list_replicasets(self, namespace: str) -> list[J]: ...
    def list_services(self, namespace: str) -> list[J]: ...
    def read_service(self, namespace: str, name: str) -> J: ...
    def read_endpoints(self, namespace: str, name: str) -> J: ...
    def list_network_policies(self, namespace: str) -> list[J]: ...
    def list_pvcs(self, namespace: str) -> list[J]: ...
    def read_storage_class(self, name: str) -> J: ...
    def list_nodes(self) -> list[J]: ...
    def list_pod_metrics(self, namespace: str) -> list[J]: ...
    def read_configmap(self, namespace: str, name: str) -> J: ...


WORKLOAD_KINDS = ("Deployment", "StatefulSet", "DaemonSet", "ReplicaSet", "Job", "CronJob")


class RealKubeReader:
    """KubeReader backed by the official `kubernetes` Python client."""

    def __init__(self, kubeconfig: str | None = None, context: str | None = None) -> None:
        from kubernetes import client, config

        self.config_error: str | None = None
        try:
            config.load_kube_config(config_file=kubeconfig, context=context)
        except Exception as e:
            try:
                config.load_incluster_config()
            except Exception:
                # Keep serving: every call reports the problem as data instead of crashing.
                self.config_error = f"no usable kubeconfig or in-cluster config: {e}"
        api = client.ApiClient()
        self._ser = api.sanitize_for_serialization
        self.core = client.CoreV1Api(api)
        self.apps = client.AppsV1Api(api)
        self.batch = client.BatchV1Api(api)
        self.net = client.NetworkingV1Api(api)
        self.storage = client.StorageV1Api(api)
        self.custom = client.CustomObjectsApi(api)

    def _call(self, fn: Any, *args: Any, **kwargs: Any) -> Any:
        from kubernetes.client.exceptions import ApiException

        if self.config_error:
            raise KubeError("unreachable", "ConfigError", self.config_error)
        try:
            return fn(*args, _request_timeout=REQUEST_TIMEOUT_S, **kwargs)
        except ApiException as e:
            raise KubeError(e.status or "error", e.reason or "ApiException", str(e.body)) from e
        except Exception as e:  # connection refused, timeouts, DNS, TLS
            raise KubeError("unreachable", type(e).__name__, str(e)) from e

    def _items(self, result: Any) -> list[J]:
        data = self._ser(result)
        return list(data.get("items") or [])

    def list_namespaces(self) -> list[J]:
        return self._items(self._call(self.core.list_namespace))

    def list_pods(self, namespace: str | None, label_selector: str | None = None, limit: int = 200) -> list[J]:
        kw: J = {"limit": limit}
        if label_selector:
            kw["label_selector"] = label_selector
        if namespace:
            return self._items(self._call(self.core.list_namespaced_pod, namespace, **kw))
        return self._items(self._call(self.core.list_pod_for_all_namespaces, **kw))

    def read_pod(self, namespace: str, name: str) -> J:
        return dict(self._ser(self._call(self.core.read_namespaced_pod, name, namespace)))

    def read_pod_log(
        self,
        namespace: str,
        name: str,
        container: str | None,
        previous: bool,
        tail_lines: int | None,
        limit_bytes: int,
    ) -> str:
        kw: J = {"previous": previous, "limit_bytes": limit_bytes}
        if container:
            kw["container"] = container
        if tail_lines:
            kw["tail_lines"] = tail_lines
        return str(self._call(self.core.read_namespaced_pod_log, name, namespace, **kw) or "")

    def list_events(self, namespace: str) -> list[J]:
        return self._items(self._call(self.core.list_namespaced_event, namespace, limit=500))

    def _workload_api(self, kind: str) -> tuple[Any, Any]:
        table = {
            "Deployment": (
                self.apps.list_namespaced_deployment,
                self.apps.read_namespaced_deployment,
            ),
            "StatefulSet": (
                self.apps.list_namespaced_stateful_set,
                self.apps.read_namespaced_stateful_set,
            ),
            "DaemonSet": (
                self.apps.list_namespaced_daemon_set,
                self.apps.read_namespaced_daemon_set,
            ),
            "ReplicaSet": (
                self.apps.list_namespaced_replica_set,
                self.apps.read_namespaced_replica_set,
            ),
            "Job": (self.batch.list_namespaced_job, self.batch.read_namespaced_job),
            "CronJob": (self.batch.list_namespaced_cron_job, self.batch.read_namespaced_cron_job),
        }
        return table[kind]

    def list_workloads(self, namespace: str, kind: str) -> list[J]:
        return self._items(self._call(self._workload_api(kind)[0], namespace))

    def read_workload(self, namespace: str, kind: str, name: str) -> J:
        return dict(self._ser(self._call(self._workload_api(kind)[1], name, namespace)))

    def list_replicasets(self, namespace: str) -> list[J]:
        return self.list_workloads(namespace, "ReplicaSet")

    def list_services(self, namespace: str) -> list[J]:
        return self._items(self._call(self.core.list_namespaced_service, namespace))

    def read_service(self, namespace: str, name: str) -> J:
        return dict(self._ser(self._call(self.core.read_namespaced_service, name, namespace)))

    def read_endpoints(self, namespace: str, name: str) -> J:
        return dict(self._ser(self._call(self.core.read_namespaced_endpoints, name, namespace)))

    def list_network_policies(self, namespace: str) -> list[J]:
        return self._items(self._call(self.net.list_namespaced_network_policy, namespace))

    def list_pvcs(self, namespace: str) -> list[J]:
        return self._items(self._call(self.core.list_namespaced_persistent_volume_claim, namespace))

    def read_storage_class(self, name: str) -> J:
        return dict(self._ser(self._call(self.storage.read_storage_class, name)))

    def list_nodes(self) -> list[J]:
        return self._items(self._call(self.core.list_node))

    def list_pod_metrics(self, namespace: str) -> list[J]:
        res = self._call(
            self.custom.list_namespaced_custom_object,
            "metrics.k8s.io",
            "v1beta1",
            namespace,
            "pods",
        )
        return list(res.get("items") or [])

    def read_configmap(self, namespace: str, name: str) -> J:
        return dict(self._ser(self._call(self.core.read_namespaced_config_map, name, namespace)))

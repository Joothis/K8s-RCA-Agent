"""Read-only Kubernetes tools. Each returns compact, redacted JSON, never raw dumps.

Errors from the API (403, 404, timeouts) are returned as `{"error": {...}}` data so the agent can
keep going with other tools.
"""

from __future__ import annotations

import functools
import re
from collections import Counter
from collections.abc import Callable
from typing import Any, TypeVar

from rca_mcp.kube import WORKLOAD_KINDS, J, KubeError, KubeReader
from rca_mcp.redact import REDACTED, redact, redact_text, truncate

MAX_PODS = 200
MAX_EVENTS = 50
MAX_LOG_LINES = 200
MAX_LOG_BYTES = 16 * 1024
SEARCH_LOG_BYTES = 12 * 1024 * 1024  # how much log a `pattern` search may scan
MAX_MESSAGE = 300
MAX_ANNOTATION = 300

F = TypeVar("F", bound=Callable[..., J])


def _safe(fn: F) -> F:
    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> J:
        try:
            return redact(fn(*args, **kwargs))  # type: ignore[no-any-return]
        except KubeError as e:
            return {"error": e.as_dict()}

    return wrapper  # type: ignore[return-value]


# ---------------------------------------------------------------- helpers


def _meta(obj: J) -> J:
    return dict(obj.get("metadata") or {})


def _owner(obj: J) -> str | None:
    refs = _meta(obj).get("ownerReferences") or []
    return f"{refs[0]['kind']}/{refs[0]['name']}" if refs else None


def _container_state(state: J | None) -> J | None:
    if not state:
        return None
    for key in ("waiting", "terminated", "running"):
        if key in state and state[key] is not None:
            s = state[key]
            out: J = {"state": key}
            for f in ("reason", "exitCode", "signal", "startedAt", "finishedAt"):
                if s.get(f) is not None:
                    out[f] = s[f]
            if s.get("message"):
                out["message"] = truncate(str(s["message"]), MAX_MESSAGE)
            return out
    return None


def _statuses(pod: J) -> list[J]:
    st = pod.get("status") or {}
    out = []
    for kind, key in (("init", "initContainerStatuses"), ("main", "containerStatuses")):
        for cs in st.get(key) or []:
            out.append(
                {
                    "name": cs.get("name"),
                    "type": kind,
                    "ready": bool(cs.get("ready")),
                    "restarts": int(cs.get("restartCount") or 0),
                    "state": _container_state(cs.get("state")),
                    "last_state": _container_state(cs.get("lastState")),
                }
            )
    return out


def _pod_reasons(pod: J) -> list[str]:
    reasons: list[str] = []
    st = pod.get("status") or {}
    if st.get("reason"):
        reasons.append(str(st["reason"]))
    for cs in _statuses(pod):
        for key in ("state", "last_state"):
            s = cs.get(key)
            if s and s.get("reason") and s["state"] != "running":
                tag = s["reason"] if key == "state" else f"last:{s['reason']}"
                if s.get("exitCode") is not None:
                    tag += f"(exit {s['exitCode']})"
                reasons.append(f"{cs['name']}:{tag}")
    for c in st.get("conditions") or []:
        if c.get("status") == "False" and c.get("reason"):
            reasons.append(f"{c['type']}={c['reason']}")
    return reasons


def pod_is_healthy(pod: J) -> bool:
    st = pod.get("status") or {}
    phase = st.get("phase")
    if phase == "Succeeded":
        return True
    if phase != "Running":
        return False
    main = [c for c in _statuses(pod) if c["type"] == "main"]
    return all(c["ready"] for c in main) and sum(c["restarts"] for c in main) == 0


def pod_summary(pod: J) -> J:
    meta = _meta(pod)
    st = pod.get("status") or {}
    main = [c for c in _statuses(pod) if c["type"] == "main"]
    return {
        "name": meta.get("name"),
        "namespace": meta.get("namespace"),
        "phase": st.get("phase"),
        "ready": f"{sum(c['ready'] for c in main)}/{len(main)}",
        "restarts": sum(c["restarts"] for c in main),
        "owner": _owner(pod),
        "node": (pod.get("spec") or {}).get("nodeName"),
        "reasons": _pod_reasons(pod),
        "healthy": pod_is_healthy(pod),
        "created": meta.get("creationTimestamp"),
    }


def _probe(p: J | None) -> J | None:
    if not p:
        return None
    out: J = {}
    if p.get("httpGet"):
        out["httpGet"] = {"path": p["httpGet"].get("path"), "port": p["httpGet"].get("port")}
    if p.get("tcpSocket"):
        out["tcpSocket"] = {"port": p["tcpSocket"].get("port")}
    if p.get("exec"):
        out["exec"] = p["exec"].get("command")
    if p.get("grpc"):
        out["grpc"] = {"port": p["grpc"].get("port")}
    for f in ("initialDelaySeconds", "periodSeconds", "timeoutSeconds", "failureThreshold"):
        if p.get(f) is not None:
            out[f] = p[f]
    return out


def _env(container: J) -> list[J]:
    out = []
    for e in container.get("env") or []:
        item: J = {"name": e.get("name")}
        vf = e.get("valueFrom")
        if vf:
            for ref in ("configMapKeyRef", "secretKeyRef"):
                if vf.get(ref):
                    item[ref] = {"name": vf[ref].get("name"), "key": vf[ref].get("key")}
            if vf.get("fieldRef"):
                item["fieldRef"] = vf["fieldRef"].get("fieldPath")
        elif "value" in e:
            item["value"] = REDACTED  # env values are never shown
        out.append(item)
    return out


def container_spec(c: J) -> J:
    out: J = {
        "name": c.get("name"),
        "image": c.get("image"),
        "command": c.get("command"),
        "args": c.get("args"),
        "ports": [p.get("containerPort") for p in c.get("ports") or []],
        "resources": c.get("resources") or {},
        "liveness": _probe(c.get("livenessProbe")),
        "readiness": _probe(c.get("readinessProbe")),
        "startup": _probe(c.get("startupProbe")),
        "env": _env(c),
        "envFrom": [{k: v.get("name") for k, v in ef.items() if isinstance(v, dict)} for ef in c.get("envFrom") or []],
    }
    return {k: v for k, v in out.items() if v not in (None, [], {})}


def _pod_spec_summary(spec: J) -> J:
    volumes = []
    for v in spec.get("volumes") or []:
        for kind in ("persistentVolumeClaim", "configMap", "secret", "emptyDir", "hostPath"):
            if v.get(kind) is not None:
                src = v[kind] or {}
                ref = src.get("claimName") or src.get("name") or src.get("secretName") or ""
                volumes.append({"name": v.get("name"), "type": kind, "ref": ref})
    out: J = {
        "initContainers": [container_spec(c) for c in spec.get("initContainers") or []],
        "containers": [container_spec(c) for c in spec.get("containers") or []],
        "volumes": volumes,
        "serviceAccountName": spec.get("serviceAccountName"),
        "nodeSelector": spec.get("nodeSelector"),
        "tolerations": spec.get("tolerations"),
        "affinity": bool(spec.get("affinity")),
        "imagePullSecrets": [s.get("name") for s in spec.get("imagePullSecrets") or []],
        "restartPolicy": spec.get("restartPolicy"),
    }
    return {k: v for k, v in out.items() if v not in (None, [], {}, False)}


def _annotations(meta: J) -> J:
    ann = meta.get("annotations") or {}
    skip = ("kubectl.kubernetes.io/last-applied-configuration",)
    return {k: truncate(str(v), MAX_ANNOTATION) for k, v in ann.items() if k not in skip}


def _selector_matches(selector: J | None, labels: J) -> bool:
    """Evaluate a LabelSelector (matchLabels + matchExpressions) against labels."""
    if selector is None:
        return False
    for k, v in (selector.get("matchLabels") or {}).items():
        if labels.get(k) != v:
            return False
    for expr in selector.get("matchExpressions") or []:
        key, op, values = expr.get("key"), expr.get("operator"), expr.get("values") or []
        if op == "In" and labels.get(key) not in values:
            return False
        if op == "NotIn" and labels.get(key) in values:
            return False
        if op == "Exists" and key not in labels:
            return False
        if op == "DoesNotExist" and key in labels:
            return False
    return True


def _label_selector_string(selector: J | None) -> str | None:
    if not selector:
        return None
    return ",".join(f"{k}={v}" for k, v in selector.items()) or None


def _event_time(e: J) -> str:
    return str(
        e.get("lastTimestamp")
        or e.get("eventTime")
        or e.get("firstTimestamp")
        or _meta(e).get("creationTimestamp")
        or ""
    )


def _conditions(obj: J) -> list[J]:
    out = []
    for c in (obj.get("status") or {}).get("conditions") or []:
        item = {k: c.get(k) for k in ("type", "status", "reason") if c.get(k) is not None}
        if c.get("message"):
            item["message"] = truncate(str(c["message"]), MAX_MESSAGE)
        out.append(item)
    return out


def _compile_pattern(pattern: str) -> re.Pattern[str]:
    pattern = pattern[:200]
    try:
        return re.compile(pattern, re.IGNORECASE)
    except re.error:
        return re.compile(re.escape(pattern), re.IGNORECASE)


# ---------------------------------------------------------------- tools


class K8sTools:
    """The complete, fixed tool allowlist. Every method is read-only."""

    def __init__(self, reader: KubeReader) -> None:
        self.r = reader

    @_safe
    def list_namespaces(self) -> J:
        """List namespaces to find the right scope for an investigation."""
        items = self.r.list_namespaces()
        return {
            "namespaces": [{"name": _meta(n).get("name"), "phase": (n.get("status") or {}).get("phase")} for n in items]
        }

    @_safe
    def list_pods(self, namespace: str | None = None, label_selector: str | None = None) -> J:
        """Pod status, restarts, phase and reasons. Unhealthy pods first. Max 200 pods."""
        pods = self.r.list_pods(namespace, label_selector, limit=MAX_PODS + 1)
        truncated = len(pods) > MAX_PODS
        pods = pods[:MAX_PODS]
        summaries = [pod_summary(p) for p in pods]
        summaries.sort(key=lambda s: (s["healthy"], s["name"] or ""))
        unhealthy = [s for s in summaries if not s["healthy"]]
        healthy = [s for s in summaries if s["healthy"]]
        # Healthy pods are reduced to a name list once there are many of them.
        shown = unhealthy + (healthy if len(healthy) <= 30 else [])
        return {
            "namespace": namespace or "*",
            "total": len(summaries),
            "by_phase": dict(Counter(str(s["phase"]) for s in summaries)),
            "unhealthy_count": len(unhealthy),
            "pods": shown,
            "healthy_pod_names": [s["name"] for s in healthy] if len(healthy) > 30 else None,
            "truncated": truncated,
        }

    @_safe
    def describe_pod(self, namespace: str, name: str) -> J:
        """Conditions, container states, last termination reason, exit codes and spec summary."""
        pod = self.r.read_pod(namespace, name)
        meta = _meta(pod)
        st = pod.get("status") or {}
        return {
            "pod": pod_summary(pod),
            "conditions": _conditions(pod),
            "containers": _statuses(pod),
            "spec": _pod_spec_summary(pod.get("spec") or {}),
            "labels": meta.get("labels") or {},
            "annotations": _annotations(meta),
            "qosClass": st.get("qosClass"),
            "message": st.get("message"),
        }

    @_safe
    def get_pod_logs(
        self,
        namespace: str,
        name: str,
        container: str | None = None,
        previous: bool = False,
        tail_lines: int = 100,
        pattern: str | None = None,
    ) -> J:
        """Container logs (set previous=true for the last crashed container).

        tail_lines is capped at 200 and output at 16 KB. `pattern` (regex) searches the whole
        log and returns only matching lines, which is how to find one error in huge logs.
        """
        tail = max(1, min(int(tail_lines), MAX_LOG_LINES))
        if pattern:
            raw = self.r.read_pod_log(namespace, name, container, previous, None, SEARCH_LOG_BYTES)
            rx = _compile_pattern(pattern)
            all_lines = raw.splitlines()
            lines = [ln for ln in all_lines if rx.search(ln)]
            scanned = len(all_lines)
        else:
            raw = self.r.read_pod_log(namespace, name, container, previous, tail, MAX_LOG_BYTES * 4)
            lines = raw.splitlines()
            scanned = len(lines)
        lines = lines[-tail:]
        text = redact_text("\n".join(lines))
        truncated = len(text) > MAX_LOG_BYTES
        if truncated:
            text = "…[truncated]\n" + text[-MAX_LOG_BYTES:]
        return {
            "pod": name,
            "container": container,
            "previous": previous,
            "pattern": pattern,
            "lines_scanned": scanned,
            "lines_returned": len(lines),
            "truncated": truncated,
            "empty": not text.strip(),
            "log": text,
        }

    @_safe
    def get_events(self, namespace: str, warnings_only: bool = True, object_name: str | None = None) -> J:
        """Events (Warning only by default), newest first, last 50, deduplicated."""
        events = self.r.list_events(namespace)
        if warnings_only:
            events = [e for e in events if e.get("type") == "Warning"]
        if object_name:
            events = [e for e in events if (e.get("involvedObject") or {}).get("name") == object_name]
        events.sort(key=_event_time, reverse=True)
        out: list[J] = []
        seen: set[tuple[str, str, str]] = set()
        for e in events:
            obj = e.get("involvedObject") or {}
            ref = f"{obj.get('kind')}/{obj.get('name')}"
            msg = truncate(str(e.get("message") or ""), MAX_MESSAGE)
            key = (ref, str(e.get("reason")), msg)
            if key in seen:
                continue
            seen.add(key)
            out.append(
                {
                    "type": e.get("type"),
                    "reason": e.get("reason"),
                    "object": ref,
                    "message": msg,
                    "count": e.get("count") or 1,
                    "last_seen": _event_time(e),
                }
            )
            if len(out) >= MAX_EVENTS:
                break
        return {"namespace": namespace, "events": out, "total_matching": len(events)}

    @_safe
    def list_workloads(self, namespace: str) -> J:
        """Deployments, StatefulSets, DaemonSets, Jobs and CronJobs with desired/ready counts.

        Finds workloads that have no pods at all (for example scaled to 0).
        """
        out = []
        for kind in ("Deployment", "StatefulSet", "DaemonSet", "Job", "CronJob"):
            try:
                items = self.r.list_workloads(namespace, kind)
            except KubeError as e:
                out.append({"kind": kind, "error": e.as_dict()})
                continue
            for w in items:
                out.append({"kind": kind, **_workload_counts(kind, w)})
        return {"namespace": namespace, "workloads": out}

    @_safe
    def get_workload(self, namespace: str, kind: str, name: str) -> J:
        """Deployment, StatefulSet, DaemonSet, ReplicaSet, Job or CronJob spec and status.

        For a Deployment this includes its ReplicaSets with revisions and images (bad rollouts).
        Env values are redacted.
        """
        kind = _normalize_kind(kind)
        if kind not in WORKLOAD_KINDS:
            return {
                "error": {
                    "status": 400,
                    "reason": "BadKind",
                    "message": f"kind must be one of {WORKLOAD_KINDS}",
                }
            }
        w = self.r.read_workload(namespace, kind, name)
        spec = w.get("spec") or {}
        template = spec.get("template") or {}
        if kind == "CronJob":
            template = ((spec.get("jobTemplate") or {}).get("spec") or {}).get("template") or {}
        out: J = {
            "kind": kind,
            **_workload_counts(kind, w),
            "conditions": _conditions(w),
            "selector": (spec.get("selector") or {}).get("matchLabels"),
            "strategy": spec.get("strategy") or spec.get("updateStrategy"),
            "template": _pod_spec_summary(template.get("spec") or {}),
            "template_labels": (template.get("metadata") or {}).get("labels"),
            "annotations": _annotations(_meta(w)),
        }
        if kind == "Job":
            out["backoffLimit"] = spec.get("backoffLimit")
        if kind == "Deployment":
            uid = _meta(w).get("uid")
            rsets: list[J] = []
            for rs in self.r.list_replicasets(namespace):
                refs = _meta(rs).get("ownerReferences") or []
                if not any(r.get("uid") == uid or r.get("name") == name for r in refs):
                    continue
                rs_spec = ((rs.get("spec") or {}).get("template") or {}).get("spec") or {}
                rsets.append(
                    {
                        "name": _meta(rs).get("name"),
                        "revision": (_meta(rs).get("annotations") or {}).get("deployment.kubernetes.io/revision"),
                        "images": [c.get("image") for c in rs_spec.get("containers") or []],
                        "desired": (rs.get("spec") or {}).get("replicas"),
                        "ready": (rs.get("status") or {}).get("readyReplicas") or 0,
                    }
                )
            rsets.sort(key=lambda r: int(r["revision"] or 0), reverse=True)
            out["revision"] = (_meta(w).get("annotations") or {}).get("deployment.kubernetes.io/revision")
            out["replicasets"] = rsets[:10]
        return {k: v for k, v in out.items() if v not in (None, [], {})}

    @_safe
    def list_services(self, namespace: str) -> J:
        """Services with selector, ports, ready endpoint count and how many pods match."""
        pods = self.r.list_pods(namespace, None, limit=MAX_PODS)
        out = []
        for svc in self.r.list_services(namespace):
            spec = svc.get("spec") or {}
            name = _meta(svc).get("name")
            selector = spec.get("selector") or {}
            matching = [
                p
                for p in pods
                if selector and _selector_matches({"matchLabels": selector}, _meta(p).get("labels") or {})
            ]
            try:
                ready, not_ready = _endpoint_counts(self.r.read_endpoints(namespace, str(name)))
            except KubeError:
                ready, not_ready = 0, 0
            out.append(
                {
                    "name": name,
                    "type": spec.get("type"),
                    "selector": selector,
                    "ports": _svc_ports(spec),
                    "matching_pods": len(matching),
                    "ready_endpoints": ready,
                    "not_ready_endpoints": not_ready,
                }
            )
        return {"namespace": namespace, "services": out}

    @_safe
    def get_service(self, namespace: str, name: str) -> J:
        """Service selector, ports and ready/not-ready endpoints, plus pods matching the selector."""
        svc = self.r.read_service(namespace, name)
        spec = svc.get("spec") or {}
        selector = spec.get("selector") or {}
        ep = self.r.read_endpoints(namespace, name)
        addresses: list[J] = []
        for subset in ep.get("subsets") or []:
            ports = [p.get("port") for p in subset.get("ports") or []]
            for key, ready in (("addresses", True), ("notReadyAddresses", False)):
                for a in subset.get(key) or []:
                    addresses.append(
                        {
                            "ip": a.get("ip"),
                            "pod": (a.get("targetRef") or {}).get("name"),
                            "ready": ready,
                            "ports": ports,
                        }
                    )
        label_sel = _label_selector_string(selector)
        matching = self.r.list_pods(namespace, label_sel, limit=50) if label_sel else []
        return {
            "name": name,
            "type": spec.get("type"),
            "selector": selector,
            "ports": _svc_ports(spec),
            "endpoints": addresses,
            "ready_endpoints": sum(1 for a in addresses if a["ready"]),
            "pods_matching_selector": [pod_summary(p)["name"] for p in matching],
        }

    @_safe
    def get_network_policies(self, namespace: str, pod_name: str | None = None) -> J:
        """NetworkPolicies in a namespace, or only those that select the given pod."""
        policies = self.r.list_network_policies(namespace)
        labels: J | None = None
        if pod_name:
            labels = _meta(self.r.read_pod(namespace, pod_name)).get("labels") or {}
        out = []
        for np in policies:
            spec = np.get("spec") or {}
            sel = spec.get("podSelector") or {}
            if labels is not None and not _selector_matches(sel, labels):
                continue
            out.append(
                {
                    "name": _meta(np).get("name"),
                    "podSelector": sel or "all pods",
                    "policyTypes": spec.get("policyTypes"),
                    "ingress": spec.get(
                        "ingress",
                        "none (deny all)" if "Ingress" in (spec.get("policyTypes") or []) else None,
                    ),
                    "egress": spec.get(
                        "egress",
                        "none (deny all)" if "Egress" in (spec.get("policyTypes") or []) else None,
                    ),
                }
            )
        return {"namespace": namespace, "pod": pod_name, "policies": out}

    @_safe
    def get_pvc(self, namespace: str, name: str | None = None) -> J:
        """PVC phase, StorageClass (and whether it exists) and binding."""
        pvcs = self.r.list_pvcs(namespace)
        if name:
            pvcs = [p for p in pvcs if _meta(p).get("name") == name]
            if not pvcs:
                return {
                    "error": {
                        "status": 404,
                        "reason": "NotFound",
                        "message": f"pvc {name} not found",
                    }
                }
        out = []
        for p in pvcs:
            spec = p.get("spec") or {}
            sc = spec.get("storageClassName")
            sc_exists: bool | None = None
            if sc:
                try:
                    self.r.read_storage_class(sc)
                    sc_exists = True
                except KubeError as e:
                    sc_exists = False if e.status == 404 else None
            out.append(
                {
                    "name": _meta(p).get("name"),
                    "phase": (p.get("status") or {}).get("phase"),
                    "storageClassName": sc,
                    "storageClassExists": sc_exists,
                    "volumeName": spec.get("volumeName"),
                    "requested": ((spec.get("resources") or {}).get("requests") or {}).get("storage"),
                    "accessModes": spec.get("accessModes"),
                }
            )
        return {"namespace": namespace, "pvcs": out}

    @_safe
    def get_nodes(self, name: str | None = None) -> J:
        """Node conditions, pressure, taints, labels and allocatable resources."""
        nodes = self.r.list_nodes()
        if name:
            nodes = [n for n in nodes if _meta(n).get("name") == name]
        out = []
        for n in nodes:
            st = n.get("status") or {}
            spec = n.get("spec") or {}
            out.append(
                {
                    "name": _meta(n).get("name"),
                    "conditions": [c for c in _conditions(n) if c.get("type") == "Ready" or c.get("status") == "True"],
                    "taints": spec.get("taints") or [],
                    "unschedulable": bool(spec.get("unschedulable")),
                    "labels": _meta(n).get("labels") or {},
                    "allocatable": {
                        k: v for k, v in (st.get("allocatable") or {}).items() if k in ("cpu", "memory", "pods")
                    },
                }
            )
        return {"nodes": out}

    @_safe
    def get_pod_metrics(self, namespace: str) -> J:
        """metrics-server CPU and memory per pod. Returns available=false cleanly if missing."""
        try:
            items = self.r.list_pod_metrics(namespace)
        except KubeError as e:
            return {
                "available": False,
                "reason": "metrics-server not installed or not ready",
                "detail": e.as_dict(),
            }
        return {
            "available": True,
            "pods": [
                {
                    "name": _meta(m).get("name"),
                    "containers": [
                        {"name": c.get("name"), **(c.get("usage") or {})} for c in m.get("containers") or []
                    ],
                }
                for m in items[:MAX_PODS]
            ],
        }

    @_safe
    def get_configmap_keys(self, namespace: str, name: str) -> J:
        """Whether a ConfigMap exists and which keys it has. Values are never returned."""
        try:
            cm = self.r.read_configmap(namespace, name)
        except KubeError as e:
            if e.status == 404:
                return {"name": name, "exists": False}
            raise
        keys = sorted(list((cm.get("data") or {}).keys()) + list((cm.get("binaryData") or {}).keys()))
        return {"name": name, "exists": True, "keys": keys}


def _normalize_kind(kind: str) -> str:
    k = kind.strip().lower()
    aliases = {
        "deploy": "Deployment",
        "sts": "StatefulSet",
        "ds": "DaemonSet",
        "rs": "ReplicaSet",
        "cj": "CronJob",
    }
    if k in aliases:
        return aliases[k]
    for wk in WORKLOAD_KINDS:
        if k in (wk.lower(), wk.lower() + "s"):
            return wk
    return kind


def _workload_counts(kind: str, w: J) -> J:
    spec = w.get("spec") or {}
    st = w.get("status") or {}
    meta = _meta(w)
    base: J = {"name": meta.get("name")}
    if kind in ("Deployment", "StatefulSet", "ReplicaSet"):
        base.update(
            desired=spec.get("replicas"),
            ready=st.get("readyReplicas") or 0,
            available=st.get("availableReplicas") or 0,
            updated=st.get("updatedReplicas") or 0,
        )
    elif kind == "DaemonSet":
        base.update(desired=st.get("desiredNumberScheduled"), ready=st.get("numberReady") or 0)
    elif kind == "Job":
        base.update(
            succeeded=st.get("succeeded") or 0,
            failed=st.get("failed") or 0,
            active=st.get("active") or 0,
            completions=spec.get("completions"),
        )
    elif kind == "CronJob":
        base.update(
            schedule=spec.get("schedule"),
            suspend=spec.get("suspend"),
            last_schedule=st.get("lastScheduleTime"),
        )
    return base


def _svc_ports(spec: J) -> list[J]:
    return [
        {"port": p.get("port"), "targetPort": p.get("targetPort"), "protocol": p.get("protocol")}
        for p in spec.get("ports") or []
    ]


def _endpoint_counts(ep: J) -> tuple[int, int]:
    ready = not_ready = 0
    for s in ep.get("subsets") or []:
        ready += len(s.get("addresses") or [])
        not_ready += len(s.get("notReadyAddresses") or [])
    return ready, not_ready


TOOL_NAMES = (
    "list_namespaces",
    "list_pods",
    "describe_pod",
    "get_pod_logs",
    "get_events",
    "list_workloads",
    "get_workload",
    "list_services",
    "get_service",
    "get_network_policies",
    "get_pvc",
    "get_nodes",
    "get_pod_metrics",
    "get_configmap_keys",
)

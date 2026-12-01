from pathlib import Path

import yaml

from rca_mcp.kube import KubeError
from rca_mcp.testing import FakeCluster, FakeKubeReader, crashloop_cluster, make_event, make_pod
from rca_mcp.tools import MAX_LOG_BYTES, MAX_PODS, K8sTools

REPO = Path(__file__).resolve().parents[3]


def tools(cluster: FakeCluster | None = None) -> K8sTools:
    return K8sTools(FakeKubeReader(cluster or crashloop_cluster()))


def test_list_pods_puts_unhealthy_first() -> None:
    out = tools().list_pods("shop")
    assert out["unhealthy_count"] == 1
    first = out["pods"][0]
    assert first["name"].startswith("api-")
    assert "app:CrashLoopBackOff" in first["reasons"]
    assert any(r.startswith("app:last:Error(exit 1)") for r in first["reasons"])


def test_previous_logs_show_crash_reason() -> None:
    out = tools().get_pod_logs("shop", "api-7d9f-abcde", previous=True)
    assert "invalid value for PORT" in out["log"]
    current = tools().get_pod_logs("shop", "api-7d9f-abcde")
    assert current["empty"] is True


def test_previous_logs_missing_is_data_not_crash() -> None:
    out = tools().get_pod_logs("shop", "web-5c6d-fghij", previous=True)
    assert out["error"]["status"] == 400


def test_log_tail_and_byte_caps() -> None:
    c = crashloop_cluster()
    c.logs[("shop", "web-5c6d-fghij", False)] = "\n".join(f"line {i} " + "x" * 200 for i in range(5000))
    out = tools(c).get_pod_logs("shop", "web-5c6d-fghij", tail_lines=10_000)
    assert out["lines_returned"] <= 200
    assert len(out["log"]) <= MAX_LOG_BYTES + 20


def test_log_pattern_finds_needle_in_huge_log() -> None:
    c = crashloop_cluster()
    noise = "\n".join(f"DEBUG heartbeat {i}" for i in range(200_000))
    c.logs[("shop", "web-5c6d-fghij", False)] = noise + "\nFATAL: missing key db_url\n" + noise
    out = tools(c).get_pod_logs("shop", "web-5c6d-fghij", pattern="fatal|error")
    assert out["lines_returned"] == 1
    assert "missing key db_url" in out["log"]


def test_invalid_regex_pattern_falls_back_to_literal() -> None:
    c = crashloop_cluster()
    c.logs[("shop", "web-5c6d-fghij", False)] = "a\nfoo(bar\nb"
    out = tools(c).get_pod_logs("shop", "web-5c6d-fghij", pattern="foo(bar")
    assert out["lines_returned"] == 1


def test_events_newest_first_and_deduplicated() -> None:
    c = crashloop_cluster()
    c.events["shop"] = [
        make_event("p", "BackOff", "same", ts="2026-11-29T10:00:00Z"),
        make_event("p", "BackOff", "same", ts="2026-11-29T10:00:00Z"),
        make_event("q", "FailedScheduling", "0/1 nodes", ts="2026-11-29T11:00:00Z"),
        make_event("q", "Scheduled", "ok", type_="Normal"),
    ]
    out = tools(c).get_events("shop")
    assert [e["reason"] for e in out["events"]] == ["FailedScheduling", "BackOff"]


def test_env_values_are_redacted_but_refs_kept() -> None:
    c = crashloop_cluster()
    c.pods[0]["spec"]["containers"][0]["env"] = [
        {"name": "PASSWORD", "value": "plaintext-secret"},
        {"name": "DB", "valueFrom": {"configMapKeyRef": {"name": "cfg", "key": "db_url"}}},
    ]
    out = tools(c).describe_pod("shop", "api-7d9f-abcde")
    env = out["spec"]["containers"][0]["env"]
    assert "plaintext-secret" not in str(out)
    assert env[1]["configMapKeyRef"] == {"name": "cfg", "key": "db_url"}


def test_404_and_403_are_returned_as_data() -> None:
    out = tools().describe_pod("shop", "gone")
    assert out["error"]["status"] == 404
    c = crashloop_cluster()
    c.fail["list_network_policies"] = KubeError(403, "Forbidden", "cannot list networkpolicies")
    assert tools(c).get_network_policies("shop")["error"]["status"] == 403


def test_api_unreachable_is_structured() -> None:
    c = crashloop_cluster()
    c.fail["*"] = KubeError("unreachable", "MaxRetryError", "connection refused")
    out = tools(c).list_pods("shop")
    assert out["error"]["status"] == "unreachable"


def test_large_namespace_is_capped() -> None:
    c = FakeCluster(namespaces=["big"], pods=[make_pod(f"p{i}", "big") for i in range(450)])
    out = tools(c).list_pods("big")
    assert out["total"] == MAX_PODS
    assert out["truncated"] is True
    assert out["pods"] == []  # all healthy -> names only
    assert len(out["healthy_pod_names"]) == MAX_PODS


def test_metrics_unavailable_is_clean() -> None:
    out = tools().get_pod_metrics("shop")
    assert out["available"] is False


def test_configmap_keys_never_values() -> None:
    c = crashloop_cluster()
    c.configmaps[("shop", "cfg")] = {"data": {"db_url": "postgres://x", "mode": "prod"}}
    out = tools(c).get_configmap_keys("shop", "cfg")
    assert out == {"name": "cfg", "exists": True, "keys": ["db_url", "mode"]}
    assert tools(c).get_configmap_keys("shop", "nope") == {"name": "nope", "exists": False}


def test_service_selector_mismatch_visible() -> None:
    c = crashloop_cluster()
    c.services["shop"] = [
        {
            "metadata": {"name": "web"},
            "spec": {"selector": {"app": "wbe"}, "ports": [{"port": 80, "targetPort": 8080}]},
        }
    ]
    out = tools(c).list_services("shop")
    svc = out["services"][0]
    assert svc["matching_pods"] == 0
    assert svc["ready_endpoints"] == 0


def test_pvc_reports_missing_storage_class() -> None:
    c = crashloop_cluster()
    c.pvcs["shop"] = [
        {
            "metadata": {"name": "data"},
            "spec": {"storageClassName": "fast-ssd"},
            "status": {"phase": "Pending"},
        }
    ]
    out = tools(c).get_pvc("shop", "data")
    assert out["pvcs"][0]["storageClassExists"] is False


def test_deployment_lists_replicasets_by_revision() -> None:
    c = crashloop_cluster()
    c.workloads[("shop", "ReplicaSet")] = [
        {
            "metadata": {
                "name": f"api-{r}",
                "annotations": {"deployment.kubernetes.io/revision": str(r)},
                "ownerReferences": [{"kind": "Deployment", "name": "api", "uid": "u1"}],
            },
            "spec": {"replicas": 1, "template": {"spec": {"containers": [{"image": f"img:{r}"}]}}},
            "status": {"readyReplicas": 1 if r == 1 else 0},
        }
        for r in (1, 2)
    ]
    out = tools(c).get_workload("shop", "deployments", "api")
    assert [r["revision"] for r in out["replicasets"]] == ["2", "1"]
    assert "eighty" not in str(out)  # env literal redacted


def test_rbac_manifest_has_no_write_verbs_or_secrets() -> None:
    docs = list(yaml.safe_load_all((REPO / "deploy" / "rbac.yaml").read_text(encoding="utf-8")))
    role = next(d for d in docs if d["kind"] == "ClusterRole")
    for rule in role["rules"]:
        assert set(rule["verbs"]) <= {"get", "list", "watch"}
        assert "secrets" not in rule["resources"]
        assert "pods/exec" not in rule["resources"]

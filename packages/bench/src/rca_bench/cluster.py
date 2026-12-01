"""Local kind cluster, read-only identity, fault injection and teardown.

The bench itself uses the *admin* kubeconfig (it has to inject faults). The agent's MCP server
gets a separate kubeconfig holding a short-lived token for the read-only ServiceAccount.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from rca_bench.scenario import Scenario, WaitCond
from rca_mcp.kube import KubeError, KubeReader
from rca_mcp.tools import pod_is_healthy

CLUSTER = "rca"
SA = "system:serviceaccount:rca-system:rca-reader"
REPO_ROOT = Path(__file__).resolve().parents[4]
RBAC = REPO_ROOT / "deploy" / "rbac.yaml"


class BenchError(RuntimeError):
    pass


def require(binary: str) -> str:
    path = shutil.which(binary)
    if not path:
        raise BenchError(f"`{binary}` not found on PATH. See README > Prerequisites.")
    return path


@dataclass
class Kubectl:
    context: str = f"kind-{CLUSTER}"

    def run(self, *args: str, input: str | None = None, check: bool = True, timeout: int = 120) -> str:
        cmd = [require("kubectl"), "--context", self.context, *args]
        p = subprocess.run(cmd, input=input, capture_output=True, text=True, timeout=timeout)
        if check and p.returncode != 0:
            raise BenchError(f"kubectl {' '.join(args)} failed: {p.stderr.strip()[:500]}")
        return p.stdout


def cluster_up(name: str = CLUSTER, image: str | None = None) -> None:
    kind = require("kind")
    existing = subprocess.run([kind, "get", "clusters"], capture_output=True, text=True).stdout.split()
    if name not in existing:
        cmd = [kind, "create", "cluster", "--name", name, "--wait", "180s"]
        if image:
            cmd += ["--image", image]
        subprocess.run(cmd, check=True)
    k = Kubectl(f"kind-{name}")
    k.run("apply", "-f", str(RBAC))
    clear_simulated_taints(k)


def cluster_down(name: str = CLUSTER) -> None:
    subprocess.run([require("kind"), "delete", "cluster", "--name", name], check=True)


def reader_kubeconfig(out: Path, kubectl: Kubectl, hours: int = 4) -> Path:
    """Write a kubeconfig that authenticates as the read-only ServiceAccount."""
    token = kubectl.run("create", "token", "rca-reader", "-n", "rca-system", f"--duration={hours}h").strip()
    view = json.loads(kubectl.run("config", "view", "--raw", "--minify", "-o", "json"))
    cluster = view["clusters"][0]["cluster"]
    cfg = {
        "apiVersion": "v1",
        "kind": "Config",
        "clusters": [{"name": "rca", "cluster": cluster}],
        "users": [{"name": "rca-reader", "user": {"token": token}}],
        "contexts": [{"name": "rca-reader", "context": {"cluster": "rca", "user": "rca-reader"}}],
        "current-context": "rca-reader",
    }
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(yaml.safe_dump(cfg), encoding="utf-8")
    return out


WRITE_CHECKS = [
    ("create", "pods"),
    ("delete", "pods"),
    ("patch", "deployments.apps"),
    ("update", "deployments.apps"),
    ("delete", "namespaces"),
    ("create", "pods/exec"),
    ("get", "secrets"),
    ("list", "secrets"),
    ("scale", "deployments.apps"),
]
READ_CHECKS = [
    ("get", "pods"),
    ("list", "events"),
    ("get", "pods/log"),
    ("list", "deployments.apps"),
]


def verify_rbac(kubectl: Kubectl) -> dict[str, Any]:
    """`kubectl auth can-i` as the ServiceAccount: every write/secret check must say no."""
    results: dict[str, Any] = {"denied": {}, "allowed": {}}
    for verb, res in WRITE_CHECKS + READ_CHECKS:
        out = kubectl.run("auth", "can-i", verb, res, "--as", SA, "-A", check=False).strip()
        bucket = "allowed" if out == "yes" else "denied"
        results[bucket][f"{verb} {res}"] = out
    bad = [f"{v} {r}" for v, r in WRITE_CHECKS if f"{v} {r}" in results["allowed"]]
    missing = [f"{v} {r}" for v, r in READ_CHECKS if f"{v} {r}" not in results["allowed"]]
    results["ok"] = not bad and not missing
    results["unexpected_write_access"] = bad
    results["missing_read_access"] = missing
    return results


# ------------------------------------------------------------------ injection


def _run_cmds(kubectl: Kubectl, cmds: list[list[str]], check: bool = True) -> None:
    for c in cmds:
        kubectl.run(*c, check=check)


def inject(sc: Scenario, kubectl: Kubectl) -> None:
    kubectl.run("create", "namespace", sc.namespace, check=False)
    kubectl.run("label", "namespace", sc.namespace, "rca-bench=true", "--overwrite")
    _run_cmds(kubectl, sc.commands(sc.pre_apply))
    manifests = sc.render(sc.manifests.read_text(encoding="utf-8"))
    if manifests.strip():
        kubectl.run("apply", "-n", sc.namespace, "-f", "-", input=manifests)
    for cmd in sc.commands(sc.post_apply):
        if cmd and cmd[0] == "sleep":
            time.sleep(float(cmd[1]))
        else:
            kubectl.run(*cmd)


SIM_TAINT = "rca-sim/memory-pressure"


def clear_simulated_taints(kubectl: Kubectl) -> None:
    """Safety net: a crashed run must never leave the simulated node-pressure taint behind."""
    kubectl.run("taint", "nodes", "--all", f"{SIM_TAINT}-", check=False)


def teardown(sc: Scenario, kubectl: Kubectl) -> None:
    _run_cmds(kubectl, sc.commands(sc.teardown), check=False)
    kubectl.run("delete", "namespace", sc.namespace, "--wait=false", "--ignore-not-found", check=False)


def _pods(r: KubeReader, ns: str, selector: str | None) -> list[dict[str, Any]]:
    return r.list_pods(ns, selector)


def _container_states(pod: dict[str, Any]) -> list[dict[str, Any]]:
    st = pod.get("status") or {}
    return list(st.get("containerStatuses") or []) + list(st.get("initContainerStatuses") or [])


def _pod_matches(pod: dict[str, Any], c: WaitCond, values: list[Any]) -> bool:
    states = _container_states(pod)
    phase = (pod.get("status") or {}).get("phase")
    if c.kind == "pod_waiting_reason":
        return any(((cs.get("state") or {}).get("waiting") or {}).get("reason") in values for cs in states)
    if c.kind == "pod_terminated_reason":
        return any(
            ((cs.get(key) or {}).get("terminated") or {}).get("reason") in values
            for cs in states
            for key in ("state", "lastState")
        )
    if c.kind == "pod_restarts_at_least":
        return any(int(cs.get("restartCount") or 0) >= int(c.value) for cs in states)
    if c.kind == "pod_phase":
        return phase in values
    if c.kind == "pod_running_not_ready":
        return phase == "Running" and not pod_is_healthy(pod)
    return False


def check_condition(r: KubeReader, ns: str, c: WaitCond) -> bool:
    values = c.value if isinstance(c.value, list) else [c.value]
    if c.kind == "delay":
        return True
    if c.kind in (
        "pod_waiting_reason",
        "pod_terminated_reason",
        "pod_restarts_at_least",
        "pod_phase",
        "pod_running_not_ready",
    ):
        return any(_pod_matches(pod, c, values) for pod in _pods(r, ns, c.selector))
    if c.kind == "event_reason":
        return any(e.get("reason") in values for e in r.list_events(ns))
    if c.kind == "log_contains":
        for pod in _pods(r, ns, c.selector):
            name = pod["metadata"]["name"]
            for previous in (False, True):
                try:
                    if str(c.value) in r.read_pod_log(ns, name, None, previous, 500, 2_000_000):
                        return True
                except KubeError:
                    continue
        return False
    if c.kind in ("job_failed", "job_complete"):
        try:
            job = r.read_workload(ns, "Job", str(c.name))
        except KubeError:
            return False
        want = "Failed" if c.kind == "job_failed" else "Complete"
        return any(
            cond.get("type") == want and cond.get("status") == "True"
            for cond in (job.get("status") or {}).get("conditions") or []
        )
    if c.kind == "deployment_available":
        try:
            d = r.read_workload(ns, "Deployment", str(c.name))
        except KubeError:
            return False
        st = d.get("status") or {}
        return int(st.get("availableReplicas") or 0) >= int((d.get("spec") or {}).get("replicas") or 1)
    if c.kind == "pvc_phase":
        return any((p.get("status") or {}).get("phase") in values for p in r.list_pvcs(ns))
    raise BenchError(f"unhandled wait kind {c.kind}")


def wait_for_fault(sc: Scenario, admin: KubeReader, poll_s: float = 3.0) -> tuple[bool, str]:
    """Block until every wait_for condition holds (the fault is visible) or the timeout passes."""
    for c in sc.wait_for:
        if c.kind == "delay":
            time.sleep(float(c.value))
    deadline = time.monotonic() + sc.timeout_s
    pending = list(sc.wait_for)
    while time.monotonic() < deadline:
        pending = [c for c in pending if not _safe_check(admin, sc.namespace, c)]
        if not pending:
            return True, "fault visible"
        time.sleep(poll_s)
    return False, "timed out waiting for: " + ", ".join(f"{c.kind}={c.value or c.name}" for c in pending)


def _safe_check(r: KubeReader, ns: str, c: WaitCond) -> bool:
    try:
        return check_condition(r, ns, c)
    except KubeError:
        return False

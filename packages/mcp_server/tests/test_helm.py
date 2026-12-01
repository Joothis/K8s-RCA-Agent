import re
from pathlib import Path

CHART = Path(__file__).resolve().parents[3] / "deploy" / "helm" / "k8s-rca-agent"


def test_helm_clusterrole_is_read_only() -> None:
    raw = (CHART / "templates" / "rbac.yaml").read_text(encoding="utf-8")
    text = "\n".join(line.split("#", 1)[0] for line in raw.splitlines())  # ignore comments
    verbs = re.findall(r"verbs:\s*\[([^\]]*)\]", text)
    assert verbs, "no verbs found"
    for v in verbs:
        assert {x.strip() for x in v.split(",")} <= {"get", "list", "watch"}
    assert "secrets" not in text
    assert "pods/exec" not in text


def test_helm_job_uses_read_only_service_account() -> None:
    job = (CHART / "templates" / "job.yaml").read_text(encoding="utf-8")
    assert "serviceAccountName: {{ .Values.serviceAccount.name }}" in job
    assert "readOnlyRootFilesystem: true" in job

"""Scenario definitions: scenarios/<NN-slug>/scenario.yaml + manifests.yaml."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

from rca_bench.ground_truth import GroundTruth

WAIT_KINDS = {
    "pod_waiting_reason",  # value: reason or list of reasons (CrashLoopBackOff, ImagePullBackOff, ...)
    "pod_terminated_reason",  # value: OOMKilled, Error, ... (current or last state)
    "pod_restarts_at_least",  # value: int
    "pod_phase",  # value: Pending, Running, ...
    "pod_running_not_ready",
    "event_reason",  # value: FailedScheduling, Unhealthy, ProvisioningFailed, ...
    "log_contains",  # value: substring; selector picks pods
    "job_failed",  # name
    "job_complete",  # name
    "deployment_available",  # name
    "pvc_phase",  # value
    "delay",  # value: seconds
}


class WaitCond(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: str
    value: Any = None
    name: str | None = None
    selector: str | None = None

    @model_validator(mode="after")
    def _known(self) -> WaitCond:
        if self.kind not in WAIT_KINDS:
            raise ValueError(f"unknown wait_for kind {self.kind!r}")
        return self


class Scenario(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(pattern=r"^\d{2}-[a-z0-9-]+$")
    title: str
    alert: str
    namespace: str = ""
    alert_namespace: str = Field(default="", description="Namespace named in the alert, if different")
    tags: list[str] = Field(default_factory=list)
    smoke: bool = False
    simulated: bool = False
    wait_for: list[WaitCond]
    timeout_s: int = 180
    pre_apply: list[list[str]] = Field(default_factory=list)
    post_apply: list[list[str]] = Field(default_factory=list)
    teardown: list[list[str]] = Field(default_factory=list)
    ground_truth: GroundTruth
    path: Path | None = None

    @property
    def number(self) -> int:
        return int(self.id[:2])

    @property
    def manifests(self) -> Path:
        assert self.path is not None
        return self.path / "manifests.yaml"

    def render(self, text: str) -> str:
        return text.replace("{ns}", self.namespace)

    def commands(self, cmds: list[list[str]]) -> list[list[str]]:
        return [[self.render(a) for a in c] for c in cmds]


def load_scenario(folder: Path) -> Scenario:
    data = yaml.safe_load((folder / "scenario.yaml").read_text(encoding="utf-8"))
    sc = Scenario.model_validate({**data, "path": folder})
    if not sc.namespace:
        sc.namespace = "rca-" + sc.id[:2]
    sc.alert_namespace = sc.render(sc.alert_namespace) or sc.namespace
    sc.alert = sc.render(sc.alert)
    sc.ground_truth = sc.ground_truth.with_namespace(sc.namespace)
    if sc.id != folder.name:
        raise ValueError(f"{folder}: id {sc.id!r} must equal the folder name")
    return sc


def load_scenarios(root: Path, select: str | None = None) -> list[Scenario]:
    """`select`: None/'all', 'core', 'hard', 'smoke', or comma list of ids/numbers/ranges (1-5,29)."""
    folders = sorted(p for p in root.iterdir() if p.is_dir() and re.match(r"^\d{2}-", p.name))
    scenarios = [load_scenario(f) for f in folders]
    if not select or select == "all":
        return scenarios
    if select in ("core", "hard", "smoke"):
        if select == "smoke":
            return [s for s in scenarios if s.smoke]
        return [s for s in scenarios if select in s.tags]
    wanted: set[int] = set()
    names: set[str] = set()
    for part in select.split(","):
        part = part.strip()
        if re.fullmatch(r"\d+-\d+", part):
            a, b = map(int, part.split("-"))
            wanted.update(range(a, b + 1))
        elif part.isdigit():
            wanted.add(int(part))
        else:
            names.add(part)
    return [s for s in scenarios if s.number in wanted or s.id in names]

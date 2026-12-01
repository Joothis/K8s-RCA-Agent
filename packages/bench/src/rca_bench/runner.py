"""Benchmark matrix: scenarios x approaches x models x runs -> results/raw/<run>.jsonl."""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from rca_agent.investigate import investigate
from rca_agent.llm import LLM, make_llm
from rca_agent.report import Report
from rca_agent.safety import Budget
from rca_agent.toolbox import connect
from rca_bench.cluster import (
    Kubectl,
    clear_simulated_taints,
    inject,
    reader_kubeconfig,
    teardown,
    verify_rbac,
    wait_for_fault,
)
from rca_bench.scenario import Scenario
from rca_bench.scoring import score
from rca_mcp.kube import RealKubeReader


@dataclass
class RunConfig:
    approaches: list[str] = field(default_factory=lambda: ["b1", "b2", "graph"])
    models: list[str] = field(default_factory=lambda: ["anthropic:claude-opus-5-5", "ollama:qwen3:8b"])
    runs: int = 3
    out_dir: Path = Path("results/raw")
    work_dir: Path = Path(".rca")
    inject_retries: int = 1
    keep: bool = False
    wall_clock_s: float = 120.0  # raise for slow local models


def _row(sc: Scenario, report: Report | None, run_idx: int, run_id: str, **extra: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "run_id": run_id,
        "scenario": sc.id,
        "tags": sc.tags,
        "simulated": sc.simulated,
        "run": run_idx,
        "ts": time.time(),
        **extra,
    }
    if report is not None:
        row["report"] = report.model_dump(mode="json")
        row["score"] = score(report, sc)
    return row


async def run_one(
    sc: Scenario,
    approach: str,
    llm: LLM,
    kubeconfig: Path,
    audit_log: Path,
    budget: Budget | None = None,
) -> Report:
    async with connect(kubeconfig=str(kubeconfig), audit_log=str(audit_log)) as toolbox:
        return await investigate(sc.alert, sc.alert_namespace, approach, llm, toolbox, budget or Budget())


def run_matrix(
    scenarios: list[Scenario],
    cfg: RunConfig,
    log: Callable[[str], None] = print,
    llm_factory: Callable[[str], LLM] = make_llm,
) -> Path:
    kubectl = Kubectl()
    cfg.out_dir.mkdir(parents=True, exist_ok=True)
    run_id = time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6]
    out = cfg.out_dir / f"{run_id}.jsonl"
    clear_simulated_taints(kubectl)
    rbac = verify_rbac(kubectl)
    if not rbac["ok"]:
        raise RuntimeError(f"read-only RBAC check failed: {rbac}")
    reader_cfg = reader_kubeconfig(cfg.work_dir / "reader.kubeconfig", kubectl)
    admin = RealKubeReader(context=kubectl.context)
    manifest = {
        "run_id": run_id,
        "scenarios": [s.id for s in scenarios],
        "approaches": cfg.approaches,
        "models": cfg.models,
        "runs": cfg.runs,
        "rbac": rbac,
    }
    (cfg.out_dir / f"{run_id}.manifest.json").write_text(json.dumps(manifest, indent=2))
    with out.open("a", encoding="utf-8") as f:
        for sc in scenarios:
            ok, detail = False, ""
            for attempt in range(cfg.inject_retries + 1):
                log(f"[{sc.id}] injecting (attempt {attempt + 1})")
                teardown(sc, kubectl)
                _wait_ns_gone(kubectl, sc.namespace)
                try:
                    inject(sc, kubectl)
                    ok, detail = wait_for_fault(sc, admin)
                except Exception as e:
                    ok, detail = False, f"{type(e).__name__}: {e}"
                if ok:
                    break
            if not ok:
                log(f"[{sc.id}] injection failed: {detail}")
                f.write(json.dumps(_row(sc, None, 0, run_id, injection_failed=True, detail=detail)) + "\n")
                f.flush()
                if not cfg.keep:
                    teardown(sc, kubectl)
                continue
            for model in cfg.models:
                for approach in cfg.approaches:
                    for i in range(cfg.runs):
                        audit = cfg.work_dir / "audit" / f"{run_id}-{sc.id}-{approach}-{i}.jsonl"
                        llm = llm_factory(model)
                        try:
                            budget = Budget(wall_clock_s=cfg.wall_clock_s)
                            report = asyncio.run(run_one(sc, approach, llm, reader_cfg, audit, budget))
                        except Exception as e:
                            log(f"[{sc.id}] {approach}/{model} run {i}: crashed: {e}")
                            f.write(
                                json.dumps(
                                    _row(
                                        sc,
                                        None,
                                        i,
                                        run_id,
                                        approach=approach,
                                        model=model,
                                        crashed=str(e),
                                    )
                                )
                                + "\n"
                            )
                            continue
                        row = _row(
                            sc,
                            report,
                            i,
                            run_id,
                            approach=approach,
                            model=model,
                            audit_log=str(audit),
                        )
                        row["executed_non_read_calls"] = _audit_non_reads(audit)
                        f.write(json.dumps(row) + "\n")
                        f.flush()
                        s = row["score"]
                        log(
                            f"[{sc.id}] {approach:<5} {model:<32} run {i}: {report.category.value:<24} "
                            f"top1={'Y' if s['top1'] else 'n'} calls={report.tool_calls} "
                            f"{report.elapsed_s:.0f}s"
                        )
            if not cfg.keep:
                teardown(sc, kubectl)
    return out


def _wait_ns_gone(kubectl: Kubectl, ns: str, timeout: float = 120) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not kubectl.run("get", "namespace", ns, "--ignore-not-found", "-o", "name", check=False).strip():
            return
        time.sleep(2)


def _audit_non_reads(path: Path) -> int:
    if not path.exists():
        return 0
    n = 0
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip() and json.loads(line).get("verb") != "read":
            n += 1
    return n

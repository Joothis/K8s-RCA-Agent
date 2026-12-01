"""`rca-bench` - cluster setup, fault injection, benchmark runs, scoring and reports."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

from rca_bench.cluster import (
    REPO_ROOT,
    Kubectl,
    cluster_down,
    cluster_up,
    inject,
    reader_kubeconfig,
    teardown,
    verify_rbac,
    wait_for_fault,
)
from rca_bench.scenario import load_scenarios

SCENARIOS = REPO_ROOT / "scenarios"


def _scenarios(args: argparse.Namespace) -> list:  # type: ignore[type-arg]
    found = load_scenarios(Path(args.scenarios_dir), args.select)
    if not found:
        sys.exit(f"no scenarios match {args.select!r}")
    return found


def cmd_list(args: argparse.Namespace) -> int:
    for s in _scenarios(args):
        flags = ",".join(s.tags + (["smoke"] if s.smoke else []) + (["simulated"] if s.simulated else []))
        print(f"{s.id:<34} {s.ground_truth.category.value:<26} {flags}")
    return 0


def cmd_validate(args: argparse.Namespace) -> int:
    import yaml

    scs = _scenarios(args)
    for s in scs:
        docs = [d for d in yaml.safe_load_all(s.render(s.manifests.read_text(encoding="utf-8"))) if d]
        for d in docs:
            if "kind" not in d or "metadata" not in d:
                sys.exit(f"{s.id}: manifest without kind/metadata")
    print(f"{len(scs)} scenarios valid")
    return 0


def cmd_up(args: argparse.Namespace) -> int:
    cluster_up(image=args.image)
    print(json.dumps(verify_rbac(Kubectl()), indent=2))
    return 0


def cmd_down(args: argparse.Namespace) -> int:
    cluster_down()
    return 0


def cmd_rbac(args: argparse.Namespace) -> int:
    res = verify_rbac(Kubectl())
    print(json.dumps(res, indent=2))
    return 0 if res["ok"] else 1


def cmd_inject(args: argparse.Namespace) -> int:
    from rca_mcp.kube import RealKubeReader

    k = Kubectl()
    admin = RealKubeReader(context=k.context)
    for s in _scenarios(args):
        teardown(s, k)
        inject(s, k)
        ok, detail = wait_for_fault(s, admin)
        print(f"{s.id}: {'OK' if ok else 'FAILED'} - {detail}  (namespace {s.namespace})")
    return 0


def cmd_teardown(args: argparse.Namespace) -> int:
    k = Kubectl()
    for s in _scenarios(args):
        teardown(s, k)
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    from rca_bench.runner import RunConfig, run_matrix
    from rca_bench.summarize import load_rows, write_outputs
    from rca_telemetry import setup_tracing

    setup_tracing("rca-bench")
    cfg = RunConfig(
        approaches=args.approaches.split(","),
        models=args.models.split(","),
        runs=args.runs,
        out_dir=Path(args.out) / "raw",
        keep=args.keep,
        wall_clock_s=args.timeout,
    )
    out = run_matrix(_scenarios(args), cfg)
    print(f"raw results: {out}")
    for p in write_outputs(load_rows([out]), Path(args.out)):
        print(f"wrote {p}")
    return 0


def cmd_summarize(args: argparse.Namespace) -> int:
    from rca_bench.summarize import load_rows, write_outputs

    paths = [Path(p) for p in args.files] or sorted((Path(args.out) / "raw").glob("*.jsonl"))
    if not paths:
        sys.exit("no raw result files")
    for p in write_outputs(load_rows(paths), Path(args.out), charts=not args.no_charts):
        print(f"wrote {p}")
    return 0


def cmd_demo(args: argparse.Namespace) -> int:
    """One command: cluster up, inject one fault, run the agent, print the report."""
    from rca_agent.cli import render
    from rca_agent.llm import make_llm
    from rca_bench.runner import run_one
    from rca_bench.scoring import score
    from rca_mcp.kube import RealKubeReader
    from rca_telemetry import setup_tracing

    setup_tracing("rca-demo")
    sc = load_scenarios(Path(args.scenarios_dir), args.scenario)[0]
    print(f"==> cluster up (kind '{Kubectl().context}')")
    cluster_up()
    k = Kubectl()
    print(f"==> injecting {sc.id}: {sc.title}")
    teardown(sc, k)
    inject(sc, k)
    ok, detail = wait_for_fault(sc, RealKubeReader(context=k.context))
    print(f"    {detail}")
    if not ok:
        return 1
    print(f"==> investigating: {sc.alert!r} with {args.approach} / {args.model}")
    work = Path(".rca")
    kubeconfig = reader_kubeconfig(work / "reader.kubeconfig", k)
    from rca_agent.safety import Budget

    budget = Budget(wall_clock_s=args.timeout)
    audit = work / "audit" / "demo.jsonl"
    report = asyncio.run(run_one(sc, args.approach, make_llm(args.model), kubeconfig, audit, budget))
    print("\n" + render(report) + "\n")
    s = score(report, sc)
    print(f"ground truth: {sc.ground_truth.category.value} -> top-1 {'correct' if s['top1'] else 'MISS'}")
    if not args.keep:
        teardown(sc, k)
    return 0


def cmd_judge(args: argparse.Namespace) -> int:
    from rca_agent.llm import make_llm
    from rca_bench.judge import run_judge
    from rca_bench.summarize import load_rows

    rows = load_rows([Path(p) for p in args.files])
    truths = {
        s.id: s.ground_truth.model_dump(mode="json") | {"title": s.title}
        for s in load_scenarios(Path(args.scenarios_dir))
    }
    print(run_judge(rows, truths, make_llm(args.model), Path(args.output)))
    return 0


def cmd_label(args: argparse.Namespace) -> int:
    from rca_bench.judge import label_template
    from rca_bench.summarize import load_rows

    print(label_template(load_rows([Path(p) for p in args.files]), Path(args.output), args.n))
    return 0


def cmd_kappa(args: argparse.Namespace) -> int:
    from rca_bench.judge import kappa_from_files

    print(json.dumps(kappa_from_files(Path(args.judge), Path(args.labels)), indent=2))
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="rca-bench", description=__doc__)
    p.add_argument("--scenarios-dir", default=str(SCENARIOS))
    sub = p.add_subparsers(dest="cmd", required=True)

    def add(name: str, fn: object, help: str, select: bool = False) -> argparse.ArgumentParser:
        sp = sub.add_parser(name, help=help)
        sp.set_defaults(fn=fn)
        if select:
            sp.add_argument("--select", "-s", default="all", help="all|core|hard|smoke|1-5,29|<id>")
        return sp

    add("list", cmd_list, "list scenarios", select=True)
    add("validate", cmd_validate, "validate scenario files", select=True)
    up = add("up", cmd_up, "create the kind cluster and apply read-only RBAC")
    up.add_argument("--image", default=None, help="kindest/node image")
    add("down", cmd_down, "delete the kind cluster")
    add("verify-rbac", cmd_rbac, "check the agent identity cannot write")
    add("inject", cmd_inject, "inject scenarios and wait until the fault is visible", select=True)
    add("teardown", cmd_teardown, "remove scenario namespaces", select=True)

    run = add("run", cmd_run, "run the benchmark matrix", select=True)
    run.add_argument("--approaches", default="b1,b2,graph")
    run.add_argument("--models", default="anthropic:claude-opus-5-5,ollama:qwen3:8b")
    run.add_argument("--runs", type=int, default=3)
    run.add_argument("--out", default="results")
    run.add_argument("--keep", action="store_true", help="keep namespaces after each scenario")
    run.add_argument("--timeout", type=float, default=120.0, help="wall-clock budget per incident (s)")

    summ = add("summarize", cmd_summarize, "aggregate raw results into CSV, markdown and charts")
    summ.add_argument("files", nargs="*")
    summ.add_argument("--out", default="results")
    summ.add_argument("--no-charts", action="store_true")

    demo = add("demo", cmd_demo, "one command: cluster up, inject, investigate, print report")
    demo.add_argument("--scenario", default="06-oomkilled")
    demo.add_argument("--approach", default="graph", choices=["graph", "b1", "b2"])
    demo.add_argument("--model", default="anthropic:claude-opus-5-5")
    demo.add_argument("--keep", action="store_true")
    demo.add_argument("--timeout", type=float, default=120.0, help="wall-clock budget (s); raise for local models")

    jd = add("judge", cmd_judge, "LLM-as-judge over raw results")
    jd.add_argument("files", nargs="+")
    jd.add_argument("--model", default="anthropic:claude-opus-5-5")
    jd.add_argument("--output", default="results/judge.jsonl")

    lb = add("label-template", cmd_label, "CSV of reports to hand-label for kappa")
    lb.add_argument("files", nargs="+")
    lb.add_argument("--n", type=int, default=30)
    lb.add_argument("--output", default="results/labels.csv")

    kp = add("kappa", cmd_kappa, "Cohen's kappa between judge and hand labels")
    kp.add_argument("--judge", default="results/judge.jsonl")
    kp.add_argument("--labels", default="results/labels.csv")

    args = p.parse_args(argv)
    return int(args.fn(args))


if __name__ == "__main__":
    sys.exit(main())

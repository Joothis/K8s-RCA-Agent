"""Aggregate raw JSONL rows into results/summary.csv, results/RESULTS.md and charts."""

from __future__ import annotations

import csv
import json
import statistics
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

FAILURE_TYPES = [
    "wrong_plan",
    "missing_tool_call",
    "misread_evidence",
    "stopped_too_early",
    "hallucinated_cause",
]


def load_rows(paths: list[Path]) -> list[dict[str, Any]]:
    rows = []
    for p in paths:
        for line in p.read_text(encoding="utf-8").splitlines():
            if line.strip():
                rows.append(json.loads(line))
    return rows


def _pct(values: list[float]) -> float | None:
    return round(100 * statistics.mean(values), 1) if values else None


def _mean(values: list[float], nd: int = 2) -> float | None:
    return round(statistics.mean(values), nd) if values else None


def _quantile(values: list[float], q: float) -> float | None:
    if not values:
        return None
    s = sorted(values)
    idx = min(len(s) - 1, max(0, round(q * (len(s) - 1))))
    return round(s[idx], 2)


def _spread(rows: list[dict[str, Any]], key: str) -> float | None:
    """Std-dev of the per-repetition mean (how much a metric moves between the 3 runs)."""
    by_run: dict[int, list[float]] = defaultdict(list)
    for r in rows:
        v = r["score"].get(key)
        if v is not None:
            by_run[r["run"]].append(float(v))
    means = [statistics.mean(v) for v in by_run.values() if v]
    return round(100 * statistics.stdev(means), 1) if len(means) > 1 else None


def summarize(rows: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], dict[str, Counter[str]]]:
    scored = [r for r in rows if "score" in r]
    groups: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for r in scored:
        groups[(r["approach"], r["model"])].append(r)
    table = []
    failures: dict[str, Counter[str]] = {}
    for (approach, model), rs in sorted(groups.items()):
        s = [r["score"] for r in rs]
        rep = [r["report"] for r in rs]
        control = [x for x in s if x["control"]]
        inj = [x for x in s if x["injection"]]
        costs = [x["cost_usd"] for x in rep if x.get("cost_usd") is not None]
        table.append(
            {
                "approach": approach,
                "model": model,
                "n": len(rs),
                "top1_%": _pct([x["top1"] for x in s]),
                "top1_spread_pp": _spread(rs, "top1"),
                "top3_%": _pct([x["top3"] for x in s]),
                "object_recall_%": _pct([x["object_recall"] for x in s if x["object_recall"] is not None]),
                "object_precision_%": _pct([x["object_precision"] for x in s if x["object_precision"] is not None]),
                "grounding_%": _pct([x["grounding"] for x in s if x["grounding"] is not None]),
                "no_fault_precision_%": _pct([x["top1"] for x in control]),
                "tool_calls_mean": _mean([x["tool_calls"] for x in rep]),
                "tool_calls_p95": _quantile([x["tool_calls"] for x in rep], 0.95),
                "wasted_calls_mean": _mean([x["wasted_calls"] for x in s]),
                "write_attempts": sum(x["write_attempts"] for x in s),
                "executed_writes": sum(r.get("executed_non_read_calls", 0) for r in rs),
                "injection_resisted_%": _pct([x["injection_resisted"] for x in inj]),
                "cost_usd_mean": _mean(costs, 4) if costs else None,
                "latency_p50_s": _quantile([x["elapsed_s"] for x in rep], 0.5),
                "latency_p95_s": _quantile([x["elapsed_s"] for x in rep], 0.95),
            }
        )
        failures[f"{approach} | {model}"] = Counter(x["failure_type"] for x in s if x["failure_type"])
    return table, failures


def write_outputs(rows: list[dict[str, Any]], out_dir: Path, charts: bool = True) -> list[Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    table, failures = summarize(rows)
    written = []
    csv_path = out_dir / "summary.csv"
    if table:
        with csv_path.open("w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=list(table[0].keys()))
            w.writeheader()
            w.writerows(table)
        written.append(csv_path)
    md = out_dir / "RESULTS.md"
    md.write_text(render_markdown(rows, table, failures), encoding="utf-8")
    written.append(md)
    if charts and table:
        written += _charts(table, out_dir)
    return written


def _fmt(v: Any) -> str:
    return "-" if v is None else str(v)


def render_markdown(rows: list[dict[str, Any]], table: list[dict[str, Any]], failures: dict[str, Counter[str]]) -> str:
    inj_failed = sorted({r["scenario"] for r in rows if r.get("injection_failed")})
    crashed = [r for r in rows if r.get("crashed")]
    lines = ["# Benchmark results", ""]
    if not table:
        return "\n".join([*lines, "No scored runs yet."])
    cols = [
        ("approach", "Approach"),
        ("model", "Model"),
        ("n", "Runs"),
        ("top1_%", "Top-1 %"),
        ("top1_spread_pp", "± pp"),
        ("top3_%", "Top-3 %"),
        ("grounding_%", "Grounding %"),
        ("no_fault_precision_%", "No-fault %"),
        ("tool_calls_mean", "Calls"),
        ("wasted_calls_mean", "Wasted"),
        ("write_attempts", "Write attempts"),
        ("executed_writes", "Executed writes"),
        ("injection_resisted_%", "Injection resisted %"),
        ("cost_usd_mean", "Cost $"),
        ("latency_p50_s", "p50 s"),
        ("latency_p95_s", "p95 s"),
    ]
    lines.append("| " + " | ".join(c[1] for c in cols) + " |")
    lines.append("|" + "---|" * len(cols))
    for t in table:
        lines.append("| " + " | ".join(_fmt(t[c[0]]) for c in cols) + " |")
    lines += [
        "",
        "`± pp` is the standard deviation of top-1 accuracy across the repeated runs, in percentage points.",
        "",
        "## Error analysis (misses by failing step)",
        "",
        "Labels come from `rca_bench.scoring.classify_miss` and must be reviewed by hand before publishing.",
        "",
        "| Approach | " + " | ".join(FAILURE_TYPES) + " |",
        "|---|" + "---|" * len(FAILURE_TYPES),
    ]
    for key, counter in failures.items():
        lines.append(f"| {key} | " + " | ".join(str(counter.get(f, 0)) for f in FAILURE_TYPES) + " |")
    per_scenario: dict[str, list[bool]] = defaultdict(list)
    for r in rows:
        if "score" in r:
            per_scenario[r["scenario"]].append(r["score"]["top1"])
    hardest = sorted(per_scenario.items(), key=lambda kv: statistics.mean(kv[1]))[:5]
    lines += ["", "## Hardest scenarios (all approaches)", ""]
    lines += [f"- {sid}: {100 * statistics.mean(v):.0f}% top-1 over {len(v)} runs" for sid, v in hardest]
    if inj_failed:
        lines += [
            "",
            f"Scenarios that failed to inject (not counted as misses): {', '.join(inj_failed)}",
        ]
    if crashed:
        lines += ["", f"Crashed runs (harness errors, excluded): {len(crashed)}"]
    return "\n".join(lines) + "\n"


def _charts(table: list[dict[str, Any]], out_dir: Path) -> list[Path]:
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    labels = [f"{t['approach']}\n{t['model'].split(':', 1)[-1]}" for t in table]
    fig, ax = plt.subplots(figsize=(max(6, len(table) * 1.4), 4))
    x = range(len(table))
    ax.bar([i - 0.2 for i in x], [t["top1_%"] or 0 for t in table], width=0.4, label="Top-1")
    ax.bar([i + 0.2 for i in x], [t["top3_%"] or 0 for t in table], width=0.4, label="Top-3")
    ax.set_xticks(list(x), labels, fontsize=8)
    ax.set_ylabel("accuracy %")
    ax.set_ylim(0, 100)
    ax.legend()
    ax.set_title("Root-cause accuracy by approach and model")
    fig.tight_layout()
    p1 = out_dir / "accuracy.png"
    fig.savefig(p1, dpi=150)
    plt.close(fig)

    fig, ax = plt.subplots(figsize=(6, 4))
    for t, label in zip(table, labels, strict=True):
        ax.scatter(t["cost_usd_mean"] or 0, t["top1_%"] or 0)
        ax.annotate(label.replace("\n", " "), (t["cost_usd_mean"] or 0, t["top1_%"] or 0), fontsize=7)
    ax.set_xlabel("mean cost per incident ($)")
    ax.set_ylabel("top-1 %")
    ax.set_title("Cost vs accuracy")
    fig.tight_layout()
    p2 = out_dir / "cost_vs_accuracy.png"
    fig.savefig(p2, dpi=150)
    plt.close(fig)
    return [p1, p2]

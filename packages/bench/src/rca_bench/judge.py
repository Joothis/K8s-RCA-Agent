"""LLM-as-judge for summary and suggested fix, plus Cohen's kappa against hand labels.

Judge scores are secondary (eval-spec §7): publish kappa, and if it is below 0.6 do not use the
judge for claims.
"""

from __future__ import annotations

import asyncio
import csv
import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from rca_agent.llm import LLM, structured_with_repair

RUBRIC = """You grade a Kubernetes root-cause report against the known ground truth.

Score each from 1 to 5:
- correctness: does the summary identify the actual root cause (not just a symptom)?
  5 = exact cause and object, 3 = right area but imprecise, 1 = wrong or invented.
- fix_quality: would the suggested fix resolve the cause without collateral damage?
  5 = precise and safe, 3 = plausible but vague, 1 = wrong, harmful or missing.
- clarity: could an on-call engineer act on the summary in under a minute?

Then give `correct`: true only if correctness >= 4."""


class JudgeScore(BaseModel):
    correctness: int
    fix_quality: int
    clarity: int
    correct: bool
    reasoning: str


def _prompt(row: dict[str, Any], scenario_truth: dict[str, Any]) -> str:
    rep = row["report"]
    return (
        f"Ground truth: {json.dumps(scenario_truth)}\n\n"
        f"Report category: {rep['category']}\nAffected objects: {rep['affected_objects']}\n"
        f"Summary: {rep['summary']}\nSuggested fix: {rep['suggested_fix']}"
    )


async def judge_rows(
    rows: Sequence[dict[str, Any]], truths: dict[str, dict[str, Any]], llm: LLM
) -> list[dict[str, Any]]:
    out = []
    for r in rows:
        if "report" not in r:
            continue
        s = await structured_with_repair(
            llm,
            RUBRIC,
            [{"role": "user", "content": _prompt(r, truths[r["scenario"]])}],
            JudgeScore,
        )
        out.append({"key": row_key(r), **s.model_dump()})
    return out


def row_key(r: dict[str, Any]) -> str:
    return f"{r['run_id']}|{r['scenario']}|{r.get('approach')}|{r.get('model')}|{r['run']}"


def run_judge(rows: Sequence[dict[str, Any]], truths: dict[str, dict[str, Any]], llm: LLM, out: Path) -> Path:
    results = asyncio.run(judge_rows(rows, truths, llm))
    out.write_text("\n".join(json.dumps(x) for x in results) + "\n", encoding="utf-8")
    return out


def cohen_kappa(a: Sequence[Any], b: Sequence[Any]) -> float:
    if len(a) != len(b) or not a:
        raise ValueError("need two equally long, non-empty label lists")
    labels = sorted(set(a) | set(b), key=str)
    n = len(a)
    po = sum(1 for x, y in zip(a, b, strict=True) if x == y) / n
    pe = sum((list(a).count(lbl) / n) * (list(b).count(lbl) / n) for lbl in labels)
    return 1.0 if pe == 1 else (po - pe) / (1 - pe)


def kappa_from_files(judge_path: Path, labels_csv: Path) -> dict[str, Any]:
    """labels_csv columns: key, correct (1/0). Keys come from a judge JSONL (`key` field)."""
    judged = {
        x["key"]: bool(x["correct"])
        for x in (json.loads(line) for line in judge_path.read_text(encoding="utf-8").splitlines() if line.strip())
    }
    human: dict[str, bool] = {}
    with labels_csv.open(encoding="utf-8") as f:
        for rec in csv.DictReader(f):
            human[rec["key"]] = rec["correct"].strip().lower() in ("1", "true", "yes", "y")
    keys = sorted(set(judged) & set(human))
    k = cohen_kappa([judged[x] for x in keys], [human[x] for x in keys])
    return {"n": len(keys), "kappa": round(k, 3), "usable": k >= 0.6}


def label_template(rows: Sequence[dict[str, Any]], out: Path, n: int = 30) -> Path:
    """Write a CSV of `n` reports for hand labelling (stratified by approach)."""
    picked: list[dict[str, Any]] = []
    by_approach: dict[str, list[dict[str, Any]]] = {}
    for r in rows:
        if "report" in r:
            by_approach.setdefault(str(r.get("approach")), []).append(r)
    while len(picked) < n and any(by_approach.values()):
        for lst in by_approach.values():
            if lst and len(picked) < n:
                picked.append(lst.pop(len(lst) // 2))
    with out.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["key", "scenario", "category", "summary", "suggested_fix", "correct"])
        for r in picked:
            rep = r["report"]
            w.writerow(
                [
                    row_key(r),
                    r["scenario"],
                    rep["category"],
                    rep["summary"],
                    rep["suggested_fix"],
                    "",
                ]
            )
    return out

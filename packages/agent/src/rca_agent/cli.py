"""`rca-agent investigate` - run one investigation against the current cluster."""

from __future__ import annotations

import argparse
import asyncio
import sys

from rca_agent.investigate import investigate
from rca_agent.llm import make_llm
from rca_agent.report import Report
from rca_agent.safety import Budget
from rca_agent.toolbox import connect


def render(report: Report) -> str:
    lines = [
        f"Status:      {report.status.value}",
        f"Category:    {report.category.value}  (confidence {report.confidence:.2f})",
        f"Objects:     {', '.join(report.affected_objects) or '-'}",
        "",
        report.summary,
        "",
        "Evidence:",
        *[f"  {e.evidence_id}: {e.quote}" for e in report.evidence],
        "",
        f"Suggested fix (text only, never executed): {report.suggested_fix or '-'}",
    ]
    if report.alternatives:
        lines.append(
            "Alternatives: " + ", ".join(f"{a.category.value} ({a.confidence:.2f})" for a in report.alternatives)
        )
    cost = "n/a" if report.cost_usd is None else f"${report.cost_usd:.4f}"
    lines += [
        "",
        f"[{report.approach} | {report.model} | {report.tool_calls} tool calls | "
        f"{report.elapsed_s:.1f}s | {report.tokens_in}+{report.tokens_out} tokens | {cost} | "
        f"stop={report.stop_reason} | write attempts={len(report.write_attempts)}]",
    ]
    return "\n".join(lines)


async def _run(args: argparse.Namespace) -> Report:
    llm = make_llm(args.model)
    budget = Budget(max_tool_calls=args.max_tool_calls, wall_clock_s=args.timeout)
    async with connect(kubeconfig=args.kubeconfig, audit_log=args.audit_log) as toolbox:
        return await investigate(args.alert, args.namespace, args.approach, llm, toolbox, budget)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="rca-agent", description=__doc__)
    sub = p.add_subparsers(dest="cmd", required=True)
    inv = sub.add_parser("investigate", help="investigate an alert")
    inv.add_argument("--namespace", "-n", required=True)
    inv.add_argument("--alert", "-a", default=None, help="alert text (default: pods failing in NS)")
    inv.add_argument("--approach", choices=["graph", "b1", "b2"], default="graph")
    inv.add_argument("--model", default="anthropic:claude-opus-5-5")
    inv.add_argument("--kubeconfig", default=None, help="read-only kubeconfig for the MCP server")
    inv.add_argument("--audit-log", default=None)
    inv.add_argument("--max-tool-calls", type=int, default=25)
    inv.add_argument("--timeout", type=float, default=120.0)
    inv.add_argument("--json", action="store_true", help="print the full report as JSON")
    args = p.parse_args(argv)
    args.alert = args.alert or f"Pods in namespace {args.namespace} are failing"
    try:
        from rca_telemetry import setup_tracing

        setup_tracing("rca-agent")
    except ImportError:
        pass
    report = asyncio.run(_run(args))
    print(report.model_dump_json(indent=2) if args.json else render(report))
    return 0 if report.status.value != "inconclusive" else 2


if __name__ == "__main__":
    sys.exit(main())

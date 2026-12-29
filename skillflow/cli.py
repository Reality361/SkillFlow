"""PowerShell-friendly CLI for planning, executing and reviewing workflows."""

import argparse
import json
import sqlite3
import sys
from pathlib import Path

from . import __version__, engine
from .workflow import Workflow, WorkflowError, load_workflow


def positive(value: str) -> int:
    try:
        count = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("expected a positive integer") from exc
    if count < 1:
        raise argparse.ArgumentTypeError("expected a positive integer")
    return count


def parser() -> argparse.ArgumentParser:
    cli = argparse.ArgumentParser(prog="skillflow", description="Run agent skills as checkpointed DAGs.")
    cli.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    commands = cli.add_subparsers(dest="command", required=True)

    plan = commands.add_parser("plan", help="validate and preview a workflow")
    plan.add_argument("workflow", type=Path)
    plan.add_argument("--json", action="store_true")

    run = commands.add_parser("run", help="start a workflow in a fresh run directory")
    run.add_argument("workflow", type=Path)
    run.add_argument("--run-dir", required=True, type=Path)
    run.add_argument("--project", default=Path.cwd(), type=Path)
    run.add_argument("--adapter", action="append", default=[], metavar="MODULE")
    run.add_argument("--workers", default=4, type=positive)
    run.add_argument("--dry-run", action="store_true")
    run.add_argument("--json", action="store_true")

    for name, help_text in (
        ("status", "show the current checkpoint and attempt history"),
        ("resume", "continue a run and retry failed or interrupted steps"),
        ("approve", "approve a waiting step"),
        ("reject", "reject a waiting step"),
    ):
        subcommand = commands.add_parser(name, help=help_text)
        subcommand.add_argument("run_dir", type=Path)
        subcommand.add_argument("--json", action="store_true")
        if name in {"approve", "reject"}:
            subcommand.add_argument("step")
            subcommand.add_argument("--by", required=True, help="reviewer name for the checkpoint")
            subcommand.add_argument("--note", default="")
    return cli


def show_plan(workflow: Workflow, as_json: bool) -> None:
    waves = workflow.waves()
    if as_json:
        print(json.dumps({"workflow": workflow.name, "waves": waves, "definition": workflow.definition}, indent=2))
        return
    print(f"{workflow.name} | execution plan")
    for index, wave in enumerate(waves, 1):
        print(f"  Level {index}")
        for key in wave:
            step = workflow.steps[key]
            kind = step.skill or "manual approval"
            dependencies = ", ".join(step.depends_on)
            suffix = f" after {dependencies}" if dependencies else ""
            print(f"    {key}  ({kind}){suffix}")


def show_report(report: dict, as_json: bool) -> None:
    if as_json:
        print(json.dumps(report, indent=2))
        return
    print(f"{report['workflow']} | {report['status']} | workers: {report['workers']}")
    print(f"Run: {report['run_dir']}")
    print()
    for key, row in report["steps"].items():
        attempts = row["attempts"]
        attempt_label = f"  ({len(attempts)} {'attempt' if len(attempts) == 1 else 'attempts'})" if attempts else ""
        print(f"  {key:<14} {row['status']}{attempt_label}")
        if row["status"] == "waiting":
            print(f"    {row['prompt']}")
        if row["blocked_by"]:
            print(f"    Blocked by: {', '.join(row['blocked_by'])}")
        if row["decision"]:
            decision = row["decision"]
            print(f"    By {decision['by']} at {decision['at']}")
            if decision["note"]:
                print(f"    {decision['note']}")
        for attempt in attempts:
            if attempt["error"]:
                print(f"    Attempt {attempt['number']}: {attempt['error']}")
        if attempts:
            print(f"    Output: {attempts[-1]['output_dir']}")


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        if args.command in {"plan", "run"}:
            workflow = load_workflow(args.workflow)
            if args.command == "plan" or args.dry_run:
                show_plan(workflow, args.json)
                return 0
            report = engine.start(workflow, args.run_dir, args.project, args.adapter, args.workers)
        elif args.command == "resume":
            report = engine.resume(args.run_dir)
        elif args.command == "status":
            report = engine.inspect(args.run_dir)
        else:
            actor = args.by.strip()
            if not actor:
                raise WorkflowError("Reviewer name cannot be empty.")
            decision = "approved" if args.command == "approve" else "rejected"
            report = engine.decide(args.run_dir, args.step, decision, actor, args.note)
        show_report(report, args.json)
        if args.command in {"run", "resume"}:
            return {"succeeded": 0, "waiting": 3}.get(report["status"], 1)
        return 0
    except (WorkflowError, OSError, sqlite3.Error) as exc:
        print(f"skillflow: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("skillflow: interrupted. Use status to inspect the checkpoint.", file=sys.stderr)
        return 130

"""Schedule dependency-ready steps and checkpoint each state transition."""

from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from pathlib import Path
from typing import Any

from .adapters import Registry, Skill, SkillContext, load_registry
from .checkpoint import Checkpoint, now
from .workflow import Workflow, WorkflowError, json_data, parse_workflow

SUCCESS = {"succeeded", "approved"}
FAILED = {"failed", "rejected"}


def attempt_path(key: str, number: int) -> str:
    return f"artifacts/step-{key}/attempt-{number}"


def resolve_skills(workflow: Workflow, registry: Registry) -> dict[str, Skill]:
    return {step.id: registry.resolve(step.skill) for step in workflow.steps.values() if step.skill}


def start(
    workflow: Workflow,
    directory: Path,
    project: Path,
    adapters: list[str],
    workers: int,
) -> dict[str, Any]:
    checkpoint = Checkpoint(directory)
    if workers < 1:
        raise WorkflowError("workers must be a positive integer.")
    project = project.resolve(strict=True)
    if not project.is_dir():
        raise WorkflowError(f"Project must be a directory: {project}")
    if checkpoint.directory.exists():
        raise WorkflowError(f"Run directory already exists: {checkpoint.directory}. Use resume or choose a fresh path.")
    skills = resolve_skills(workflow, load_registry(adapters))
    checkpoint.directory.mkdir(parents=True, exist_ok=False)
    timestamp = now()
    state = {
        "format": 1,
        "workflow": workflow.definition,
        "project": str(project),
        "adapters": adapters,
        "workers": workers,
        "created_at": timestamp,
        "updated_at": timestamp,
        "steps": {key: {"status": "pending", "attempts": []} for key in workflow.order},
    }
    with checkpoint.exclusive():
        checkpoint.initialize(state)
        return execute(checkpoint, workflow, state, skills, workers)


def resume(directory: Path) -> dict[str, Any]:
    checkpoint = Checkpoint(directory)
    with checkpoint.exclusive():
        state = checkpoint.load()
        workflow = parse_workflow(state["workflow"])
        if all(step["status"] in SUCCESS for step in state["steps"].values()):
            return report(checkpoint, workflow, state)
        skills = resolve_skills(workflow, load_registry(state["adapters"]))
        for step in state["steps"].values():
            if step["status"] == "running":
                step["attempts"][-1].update(
                    status="interrupted", finished_at=now(),
                    error="The previous execution ended before this attempt was checkpointed.",
                )
            if step["status"] in {"running", "failed"}:
                step["status"] = "pending"
        checkpoint.save(state)
        return execute(checkpoint, workflow, state, skills, state["workers"])


def decide(directory: Path, key: str, decision: str, actor: str, note: str) -> dict[str, Any]:
    if decision not in {"approved", "rejected"} or not actor.strip():
        raise WorkflowError("A decision requires approval or rejection and a reviewer name.")
    checkpoint = Checkpoint(directory)
    with checkpoint.exclusive():
        state = checkpoint.load()
        workflow = parse_workflow(state["workflow"])
        record = state["steps"].get(key)
        if record is None or record["status"] != "waiting":
            raise WorkflowError(f"{key!r} is not waiting for approval.")
        record.update(status=decision, decision={"by": actor, "note": note, "at": now()})
        if decision == "approved":
            record["output"] = {"approved": True, **record["decision"]}
        checkpoint.save(state)
        return report(checkpoint, workflow, state)


def run_attempt(skill: Skill, context: SkillContext):
    try:
        context.output_dir.mkdir(parents=True, exist_ok=False)
        output = skill(context)
        if not isinstance(output, dict):
            raise TypeError("Skills must return a JSON object.")
        return json_data(output), None, now()
    except Exception as exc:
        return None, f"{type(exc).__name__}: {exc}", now()


def execute(
    checkpoint: Checkpoint,
    workflow: Workflow,
    state: dict[str, Any],
    skills: dict[str, Skill],
    workers: int,
) -> dict[str, Any]:
    records = state["steps"]
    inflight = {}
    with ThreadPoolExecutor(max_workers=workers) as pool:
        while True:
            for key in workflow.order:
                step = workflow.steps[key]
                record = records[key]
                if record["status"] != "pending" or any(
                    records[dep]["status"] not in SUCCESS for dep in step.depends_on
                ):
                    continue
                if step.approval is not None:
                    record["status"] = "waiting"
                    checkpoint.save(state)
                    continue
                if len(inflight) >= workers:
                    continue

                number = len(record["attempts"]) + 1
                folder = attempt_path(key, number)
                attempt = {
                    "number": number, "status": "running", "started_at": now(),
                    "finished_at": None, "output_dir": folder, "error": None,
                }
                context = SkillContext(
                    step_id=key,
                    attempt=number,
                    project=Path(state["project"]),
                    output_dir=checkpoint.directory / folder,
                    params=json_data(step.params),
                    inputs={dep: json_data(records[dep]["output"]) for dep in step.depends_on},
                    input_dirs={
                        dep: checkpoint.directory / records[dep]["attempts"][-1]["output_dir"]
                        for dep in step.depends_on if records[dep]["attempts"]
                    },
                )
                record["attempts"].append(attempt)
                record["status"] = "running"
                checkpoint.save(state)
                inflight[pool.submit(run_attempt, skills[key], context)] = key

            if not inflight:
                break
            completed, _ = wait(inflight, return_when=FIRST_COMPLETED)
            for future in completed:
                key = inflight.pop(future)
                record = records[key]
                output, error, finished_at = future.result()
                status = "failed" if error is not None else "succeeded"
                record["status"] = status
                record["attempts"][-1].update(status=status, error=error, finished_at=finished_at)
                if status == "succeeded":
                    record["output"] = output
                checkpoint.save(state)

    return report(checkpoint, workflow, state)


def inspect(directory: Path) -> dict[str, Any]:
    checkpoint = Checkpoint(directory)
    state = checkpoint.load()
    return report(checkpoint, parse_workflow(state["workflow"]), state)


def report(checkpoint: Checkpoint, workflow: Workflow, state: dict[str, Any]) -> dict[str, Any]:
    rows = {}
    for key in workflow.order:
        step = workflow.steps[key]
        record = state["steps"][key]
        status = record["status"]
        blockers = [
            dep for dep in step.depends_on if rows[dep]["status"] in FAILED | {"blocked"}
        ]
        if status == "pending" and blockers:
            status = "blocked"
        rows[key] = {
            "status": status,
            "kind": "approval" if step.approval is not None else "skill",
            "prompt": step.approval,
            "depends_on": list(step.depends_on),
            "blocked_by": blockers,
            "attempts": record["attempts"],
            "decision": record.get("decision"),
        }

    statuses = {row["status"] for row in rows.values()}
    if statuses <= SUCCESS:
        overall = "succeeded"
    elif "running" in statuses:
        overall = "running"
    elif "failed" in statuses:
        overall = "failed"
    elif "rejected" in statuses:
        overall = "rejected"
    elif "waiting" in statuses:
        overall = "waiting"
    else:
        overall = "pending"
    return {
        "workflow": workflow.name,
        "run_dir": str(checkpoint.directory),
        "status": overall,
        "workers": state["workers"],
        "created_at": state["created_at"],
        "updated_at": state["updated_at"],
        "steps": rows,
    }

"""Validate declarations and order steps by their dependencies."""

import json
import re
from dataclasses import dataclass
from graphlib import CycleError, TopologicalSorter
from pathlib import Path
from typing import Any

import yaml


class WorkflowError(ValueError):
    """An invalid workflow, configuration or run operation."""


class WorkflowLoader(yaml.SafeLoader):
    def construct_mapping(self, node, deep=False):
        mapping = {}
        for key_node, value_node in node.value:
            key = self.construct_object(key_node, deep=deep)
            if not isinstance(key, str):
                raise WorkflowError("YAML mapping keys must be strings.")
            if key in mapping:
                raise WorkflowError(f"Duplicate YAML key: {key!r}.")
            mapping[key] = self.construct_object(value_node, deep=deep)
        return mapping


@dataclass(frozen=True)
class Step:
    id: str
    depends_on: tuple[str, ...]
    skill: str | None
    approval: str | None
    params: dict[str, Any]


@dataclass(frozen=True)
class Workflow:
    name: str
    steps: dict[str, Step]
    order: tuple[str, ...]
    definition: dict[str, Any]

    def waves(self) -> list[list[str]]:
        graph = TopologicalSorter({key: step.depends_on for key, step in self.steps.items()})
        graph.prepare()
        waves = []
        while graph.is_active():
            ready = graph.get_ready()
            waves.append(list(ready))
            graph.done(*ready)
        return waves


def identifier(value: Any, label: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[a-z][a-z0-9_-]{0,62}", value):
        raise WorkflowError(f"{label} must match [a-z][a-z0-9_-]{{0,62}}.")
    return value


def json_data(value: Any) -> Any:
    """Detach JSON data and reject values that change during serialization."""
    restored = json.loads(json.dumps(value, ensure_ascii=True, allow_nan=False))
    if restored != value:
        raise ValueError("Use only JSON values and string mapping keys.")
    return restored


def parse_workflow(document: Any) -> Workflow:
    if not isinstance(document, dict) or set(document) != {"workflow", "steps"}:
        raise WorkflowError("A workflow must contain exactly the workflow and steps keys.")
    name = identifier(document["workflow"], "Workflow name")
    if not isinstance(document["steps"], list) or not document["steps"]:
        raise WorkflowError("steps must be a non-empty list.")

    steps = {}
    for record in document["steps"]:
        if not isinstance(record, dict) or record.keys() - {
            "id", "skill", "approval", "depends_on", "with",
        }:
            raise WorkflowError("Each step must use supported step keys.")
        key = identifier(record.get("id"), "Step id")
        if key in steps:
            raise WorkflowError(f"Duplicate step id: {key}.")
        if ("skill" in record) == ("approval" in record):
            raise WorkflowError(f"{key}: specify exactly one of skill or approval.")
        skill = identifier(record["skill"], f"{key}.skill") if "skill" in record else None
        approval = record.get("approval")
        if "approval" in record and (
            not isinstance(approval, str) or not approval.strip() or "with" in record
        ):
            raise WorkflowError(f"{key}: approval needs a prompt and cannot use with.")
        raw_deps = record.get("depends_on", [])
        if not isinstance(raw_deps, list):
            raise WorkflowError(f"{key}.depends_on must be a list.")
        deps = tuple(identifier(dep, f"{key} dependency") for dep in raw_deps)
        if len(set(deps)) != len(deps):
            raise WorkflowError(f"{key}: duplicate dependency.")
        params = record.get("with", {})
        if not isinstance(params, dict):
            raise WorkflowError(f"{key}.with must be a mapping.")
        steps[key] = Step(key, deps, skill, approval, params)

    for step in steps.values():
        missing = set(step.depends_on) - steps.keys()
        if missing:
            raise WorkflowError(f"{step.id}: unknown dependencies: {', '.join(sorted(missing))}.")
    try:
        order = tuple(TopologicalSorter({key: step.depends_on for key, step in steps.items()}).static_order())
        definition = json_data(document)
    except CycleError as exc:
        raise WorkflowError(f"Dependency cycle: {' -> '.join(exc.args[1])}.") from exc
    except (TypeError, ValueError, RecursionError) as exc:
        raise WorkflowError(f"Step parameters must be JSON-compatible: {exc}") from exc
    return Workflow(name, steps, order, definition)


def load_workflow(path: Path) -> Workflow:
    try:
        document = yaml.load(path.read_text(encoding="utf-8-sig"), Loader=WorkflowLoader)
    except (yaml.YAMLError, UnicodeError, RecursionError) as exc:
        raise WorkflowError(f"Cannot read workflow YAML: {exc}") from exc
    return parse_workflow(document)

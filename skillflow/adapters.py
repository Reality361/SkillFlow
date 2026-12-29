"""Register trusted Python skills through a platform-neutral interface."""

from dataclasses import dataclass
from importlib import import_module
from pathlib import Path
from typing import Any, Protocol

from .workflow import WorkflowError, identifier


@dataclass(frozen=True)
class SkillContext:
    step_id: str
    attempt: int
    project: Path
    output_dir: Path
    params: dict[str, Any]
    inputs: dict[str, dict[str, Any]]
    input_dirs: dict[str, Path]


class Skill(Protocol):
    def __call__(self, context: SkillContext) -> dict[str, Any]:
        """Execute one attempt and return an object of JSON-compatible values."""
        ...


class Registry:
    def __init__(self) -> None:
        self._skills: dict[str, Skill] = {}

    def register(self, name: str, skill: Skill) -> None:
        identifier(name, "Skill name")
        if name in self._skills:
            raise WorkflowError(f"Skill {name!r} is already registered.")
        if not callable(skill):
            raise WorkflowError(f"Skill {name!r} must be callable.")
        self._skills[name] = skill

    def resolve(self, name: str) -> Skill:
        try:
            return self._skills[name]
        except KeyError as exc:
            raise WorkflowError(f"Unknown skill {name!r}. Load its module with --adapter.") from exc


def load_registry(modules: list[str]) -> Registry:
    registry = Registry()
    for name in modules:
        try:
            import_module(name).register(registry)
        except WorkflowError:
            raise
        except Exception as exc:
            raise WorkflowError(f"Cannot load adapter {name!r}: {exc}") from exc
    return registry

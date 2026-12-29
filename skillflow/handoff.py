"""Local adapters for the project-handoff example."""

import ast
import hashlib
import json
import os
import re
import tokenize
from pathlib import Path
from urllib.parse import unquote, urlsplit

from .adapters import Registry, SkillContext

INLINE_LINK = re.compile(r"!? \[ [^\]\n]* \] \( \s* (?: <([^>\n]+)> | ([^\s)]+) )", re.X)
FENCE = re.compile(r"^\s*([~]{3,}|[\x60]{3,})")
HEADINGS = ("## Documents", "## Knowledge-base findings", "## Source inventory")


def within(project: Path, requested: str) -> Path:
    relative = Path(requested)
    if relative.anchor or ".." in relative.parts:
        raise ValueError("Use a project-relative directory without '..'.")
    target = (project / relative).resolve(strict=True)
    if not target.is_dir() or not target.is_relative_to(project):
        raise ValueError(f"Not a directory inside the project: {requested}")
    return target


def files_under(root: Path, suffix: str):
    for folder, dirs, files in os.walk(root, followlinks=False):
        parent = Path(folder)
        dirs[:] = sorted(
            name for name in dirs
            if not name.startswith(".") and name != "__pycache__"
            and not (parent / name).is_symlink()
            and (parent / name).resolve().is_relative_to(root)
        )
        for name in sorted(files):
            path = parent / name
            if path.suffix.lower() == suffix and not path.is_symlink() and path.is_file():
                yield path


def save_text(path: Path, text: str) -> None:
    with path.open("x", encoding="utf-8", newline="\n") as stream:
        stream.write(text)


def snapshot_documents(context: SkillContext) -> dict:
    docs_root = within(context.project, context.params.get("docs", "docs"))
    snapshot = context.output_dir / "docs"
    documents = []
    for path in files_under(docs_root, ".md"):
        name = path.relative_to(docs_root)
        text = path.read_text(encoding="utf-8-sig")
        target = snapshot / name
        target.parent.mkdir(parents=True, exist_ok=True)
        save_text(target, text)
        first_heading = next(
            (line[2:].strip() for line in text.splitlines() if line.startswith("# ")),
            path.stem,
        )
        documents.append({"file": name.as_posix(), "title": first_heading})
    if not documents:
        raise ValueError("No Markdown documents found in the selected directory.")
    return {"documents": documents}


def links_in(text: str):
    fence = None
    for number, line in enumerate(text.splitlines(), 1):
        marker = FENCE.match(line)
        if marker:
            ticks = marker[1]
            if fence is None:
                fence = ticks
            elif ticks.startswith(fence) and not line[marker.end():].strip():
                fence = None
            continue
        if fence is None:
            for link in INLINE_LINK.finditer(line):
                yield number, link[1] or link[2]


def inspect_documents(context: SkillContext) -> dict:
    documents = context.inputs["import"]["documents"]
    snapshot = context.input_dirs["import"] / "docs"
    findings = []
    for document in documents:
        path = snapshot / document["file"]
        for line, link in links_in(path.read_text(encoding="utf-8")):
            url = urlsplit(link)
            if url.scheme or url.netloc or not url.path or url.path.startswith("/"):
                continue
            target = (path.parent / unquote(url.path)).resolve()
            if not target.is_relative_to(snapshot):
                reason = "Target leaves the Markdown snapshot"
            elif target.suffix.lower() == ".md" and not target.is_file():
                reason = "Markdown target is missing"
            else:
                continue
            findings.append({"file": document["file"], "line": line, "link": link, "reason": reason})
    return {"documents": documents, "findings": findings}


def analyze_source(context: SkillContext) -> dict:
    root = within(context.project, context.params.get("source", "src"))
    modules = []
    for path in files_under(root, ".py"):
        item = {"file": path.relative_to(context.project).as_posix()}
        try:
            with tokenize.open(path) as stream:
                tree = ast.parse(stream.read(), filename=item["file"])
        except (SyntaxError, UnicodeError) as exc:
            item["error"] = str(exc)
        else:
            item["functions"] = sum(
                isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) for node in ast.walk(tree)
            )
            item["classes"] = sum(isinstance(node, ast.ClassDef) for node in ast.walk(tree))
        modules.append(item)
    return {"modules": modules}


def generate_handoff(context: SkillContext) -> dict:
    inspection = context.inputs["inspect"]
    modules = context.inputs["analyze"]["modules"]
    lines = ["# Project handoff", "", HEADINGS[0], ""]
    for document in inspection["documents"]:
        lines.append(f"- {document['title']} ({document['file']})")
    lines.extend(["", HEADINGS[1], ""])
    if not inspection["findings"]:
        lines.append("No issues found in the checked Markdown links.")
    for finding in inspection["findings"]:
        lines.append(
            f"- {finding['file']}:{finding['line']} | {finding['reason']} ({finding['link']})"
        )
    lines.extend(["", HEADINGS[2], ""])
    if not modules:
        lines.append("No Python modules found.")
    for module in modules:
        if "error" in module:
            summary = module["error"]
        else:
            functions = module["functions"]
            classes = module["classes"]
            function_label = "function" if functions == 1 else "functions"
            class_label = "class" if classes == 1 else "classes"
            summary = f"{functions} {function_label}, {classes} {class_label}"
        lines.append(f"- {module['file']} | {summary}")
    artifact = context.output_dir / "handoff.md"
    save_text(artifact, "\n".join(lines) + "\n")
    return {"sha256": hashlib.sha256(artifact.read_bytes()).hexdigest()}


def verify_handoff(context: SkillContext) -> dict:
    handoff = context.input_dirs["handoff"] / "handoff.md"
    content = handoff.read_bytes()
    digest = hashlib.sha256(content).hexdigest()
    if digest != context.inputs["handoff"]["sha256"]:
        raise ValueError("The reviewed handoff differs from the generated artifact.")
    text = content.decode("utf-8")
    if not text.startswith("# Project handoff\n") or any(
        heading not in text.splitlines() for heading in HEADINGS
    ):
        raise ValueError("Handoff document does not match the expected structure.")
    save_text(context.output_dir / "handoff.md", text)
    verification = {"artifact": "handoff.md", "sha256": digest, "reviewed_by": context.inputs["review"]["by"]}
    save_text(context.output_dir / "verification.json", json.dumps(verification, indent=2) + "\n")
    return verification


def register(registry: Registry) -> None:
    registry.register("doc2wiki", snapshot_documents)
    registry.register("wikidoctor", inspect_documents)
    registry.register("code-analysis", analyze_source)
    registry.register("agentbridge", generate_handoff)
    registry.register("artifact-verification", verify_handoff)

# SkillFlow

SkillFlow is a local Python workflow engine for composing agent skills into resumable directed acyclic graphs (DAGs). Define the steps in YAML, register Python adapters, and run dependency-ready work in parallel with checkpointed recovery and manual review.

![SkillFlow architecture showing a YAML plan, parallel inspections, a review gate, final verification and a SQLite checkpoint](docs/images/workflow.svg)

## Quick start

Use Python 3.11 or later. From the repository root, install the package and preview the example. The plan validates the YAML and shows dependency levels without loading an adapter or creating a run.

```powershell
python -m pip install -e .
python -m skillflow plan examples/project-handoff.yml
```

Start the example in a fresh run directory. It uses the bundled sample project and runs locally without an API key.

```powershell
python -m skillflow run examples/project-handoff.yml --project examples/sample-project --adapter skillflow.handoff --run-dir .skillflow/demo --workers 2
```

The example snapshots the sample Markdown, checks relative Markdown links and inventories Python source in two parallel steps, then generates a draft. The sample contains one deliberate broken link. A run waiting for review exits with code `3`. Read the draft, approve it, then resume the run.

```powershell
Get-Content -Encoding UTF8 .skillflow/demo/artifacts/step-handoff/attempt-1/handoff.md
python -m skillflow approve .skillflow/demo review --by demo-reviewer --note "Checked the sample handoff."
python -m skillflow resume .skillflow/demo
python -m skillflow status .skillflow/demo --json
```

Open the verified Markdown and verification record in `.skillflow/demo/artifacts/step-verify/attempt-1/`. The JSON record includes the reviewer label and the SHA-256 digest of the verified document.

![Terminal output from the sample run, showing the review gate and the completed verification](docs/images/demo-terminal.png)

## Workflow format

See [project-handoff.yml](examples/project-handoff.yml) for the full example.

```yaml
workflow: review-example
steps:
  - id: draft
    skill: write-draft
    with:
      title: A new document
  - id: review
    approval: Review the draft.
    depends_on: [draft]
  - id: publish
    skill: export-draft
    depends_on: [draft, review]
```

Each step has a unique `id` and either a registered `skill` or an `approval` prompt. `depends_on` lists prerequisites. Use `with` for skill parameters made of JSON-compatible values. Include a producer as a direct dependency to access its result or files. The planner rejects unknown dependencies, duplicate IDs and cycles.

## Execution and recovery

| Command | Behavior |
| --- | --- |
| `plan WORKFLOW` | Validate YAML and display dependency levels. Add `--json` for structured output. |
| `run WORKFLOW --run-dir PATH` | Start a fresh run. Set `--project`, `--adapter` and `--workers` as needed. Add `--dry-run` to preview. |
| `status PATH` | Read the checkpoint. Add `--json` for per-step statuses, timestamps, attempt directories and decisions. |
| `approve PATH STEP --by NAME` | Record an approval. Add `--note` for the review outcome. Resume to schedule downstream work. |
| `reject PATH STEP --by NAME` | Record a rejection and block dependent steps for this run. |
| `resume PATH` | Continue from the saved workflow and retry failed or interrupted steps once per command. |

The executor schedules each ready step as a worker becomes available. A waiting approval or failure only prevents its dependent steps from starting. SQLite records each attempt before execution and saves its result afterward. Successful steps and decisions survive a restart. Each retry gets its own directory, so you can inspect output from earlier attempts.

`run` and `resume` return `0` for success, `3` when paused for approval, `1` when a failure or rejection blocks completion, and `2` for invalid input or an execution setup error. After an abrupt exit, `status` may still show running work until `resume` records the interrupted attempt.

## Write an adapter

An adapter is an importable Python module with a `register(registry)` function. Load it explicitly with `--adapter your_module`.

```python
from skillflow.adapters import Registry, SkillContext


def write_draft(context: SkillContext) -> dict:
    name = "draft.md"
    title = context.params["title"]
    with (context.output_dir / name).open("x", encoding="utf-8") as draft:
        draft.write(f"# {title}\n")
    return {"file": name}


def register(registry: Registry) -> None:
    registry.register("write-draft", write_draft)
```

`SkillContext` supplies the project path, step ID, attempt number, parameters, and the outputs and attempt directories of direct dependencies. Return a JSON object and place artifacts in `output_dir`. Treat input artifacts as read-only. Adapters may run in parallel, so coordinate any shared resources they use.

SkillFlow ships a [local adapter implementation](skillflow/handoff.py). Codex, Claude Code and other runtimes can be integrated through trusted adapters written for their execution interfaces. Adapters run in the executor process with its permissions. For a skill with external side effects, use an idempotency key or reconcile prior effects before repeating an interrupted attempt. The reviewer name is a local audit label. The example checks UTF-8 Markdown snapshots, inline relative links to Markdown files, and Python source structure. Start a fresh run after changing the workflow declaration or when you need all steps to reread their inputs.

## Development

```powershell
python -m unittest discover -s tests -v
```

Tests exercise graph validation, true parallel execution, approval and rejection, failure recovery, process interruption, dry runs, and artifact verification.

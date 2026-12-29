import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from skillflow.adapters import Registry
from skillflow.engine import decide, inspect, resume, start
from skillflow.workflow import WorkflowError, load_workflow, parse_workflow


def workflow(*steps):
    return parse_workflow({"workflow": "test-run", "steps": list(steps)})


class EngineTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="SkillFlow ")
        self.addCleanup(temp.cleanup)
        self.project = Path(temp.name)
        self.run = self.project / "工作流 #100% [test]"

    def test_validates_graph_and_yaml(self):
        with self.assertRaisesRegex(WorkflowError, "cycle"):
            workflow(
                {"id": "a", "skill": "test", "depends_on": ["b"]},
                {"id": "b", "skill": "test", "depends_on": ["a"]},
            )
        with self.assertRaisesRegex(WorkflowError, "unknown dependencies"):
            workflow({"id": "a", "approval": "Review", "depends_on": ["missing"]})
        yaml_path = self.project / "workflow.yml"
        yaml_path.write_text("workflow: example\nworkflow: duplicate\nsteps: []\n", encoding="utf-8")
        with self.assertRaisesRegex(WorkflowError, "Duplicate YAML key"):
            load_workflow(yaml_path)

    def test_parallel_branches_join_before_review_and_do_not_replay(self):
        barrier = threading.Barrier(2)
        registry = Registry()

        def branch(context):
            barrier.wait(timeout=5)
            return {"completed": context.step_id}

        def join(context):
            self.assertEqual(set(context.inputs), {"a", "b", "review"})
            self.assertEqual(context.inputs["review"]["by"], "reviewer")
            return {}

        registry.register("branch", branch)
        registry.register("join", join)
        plan = workflow(
            {"id": "a", "skill": "branch"},
            {"id": "b", "skill": "branch"},
            {"id": "review", "approval": "Review", "depends_on": ["a", "b"]},
            {"id": "join", "skill": "join", "depends_on": ["a", "b", "review"]},
        )
        with patch("skillflow.engine.load_registry", return_value=registry):
            self.assertEqual(start(plan, self.run, self.project, [], 2)["status"], "waiting")
            self.assertEqual(inspect(self.run)["steps"]["join"]["status"], "pending")
            with self.assertRaisesRegex(WorkflowError, "already exists"):
                start(plan, self.run, self.project, [], 2)
            decide(self.run, "review", "approved", "reviewer", "checked")
            result = resume(self.run)
            self.assertEqual(resume(self.run), result)
        self.assertEqual(result["status"], "succeeded")
        self.assertEqual(len(result["steps"]["a"]["attempts"]), 1)
        self.assertEqual(len(result["steps"]["b"]["attempts"]), 1)

    def test_failure_blocks_only_descendants_and_retries_to_a_new_directory(self):
        registry = Registry()

        def fail_once(context):
            (context.output_dir / "result.txt").write_text(str(context.attempt), encoding="utf-8")
            if context.attempt == 1:
                raise RuntimeError("simulated failure")
            return {}

        registry.register("always", lambda context: {})
        registry.register("retry", fail_once)
        plan = workflow(
            {"id": "retry", "skill": "retry"},
            {"id": "other", "skill": "always"},
            {"id": "after", "skill": "always", "depends_on": ["retry"]},
        )
        with patch("skillflow.engine.load_registry", return_value=registry):
            first = start(plan, self.run, self.project, [], 1)
            self.assertEqual(first["status"], "failed")
            self.assertEqual(first["steps"]["after"]["blocked_by"], ["retry"])
            self.assertEqual(first["steps"]["other"]["status"], "succeeded")
            second = resume(self.run)
        self.assertEqual(second["status"], "succeeded")
        self.assertEqual(len(second["steps"]["other"]["attempts"]), 1)
        attempts = second["steps"]["retry"]["attempts"]
        self.assertEqual([row["status"] for row in attempts], ["failed", "succeeded"])
        for index, row in enumerate(attempts, 1):
            self.assertEqual((self.run / row["output_dir"] / "result.txt").read_text(), str(index))

    def test_rejection_is_audited_and_blocks_descendants(self):
        plan = workflow(
            {"id": "review", "approval": "Review"},
            {"id": "second-review", "approval": "Review again", "depends_on": ["review"]},
        )
        start(plan, self.run, self.project, [], 1)
        result = decide(self.run, "review", "rejected", "reviewer", "Incomplete")
        self.assertEqual(result["steps"]["review"]["decision"]["note"], "Incomplete")
        self.assertEqual(result["steps"]["second-review"]["status"], "blocked")
        self.assertEqual(resume(self.run)["status"], "rejected")

    def test_recovers_after_executor_process_exits_during_attempt(self):
        adapter = self.project / "crash_adapter.py"
        adapter.write_text(
            "import os\n"
            "def run(context):\n"
            "    if context.attempt == 1:\n"
            "        os._exit(23)\n"
            "    return {}\n"
            "def register(registry):\n"
            "    registry.register('crash', run)\n",
            encoding="utf-8",
        )
        yaml_path = self.project / "workflow.yml"
        yaml_path.write_text(
            "workflow: crash-test\nsteps:\n  - id: task\n    skill: crash\n",
            encoding="utf-8",
        )
        python_paths = [str(self.project), str(Path(__file__).resolve().parents[1])]
        python_paths.extend(str(Path(path).resolve()) for path in sys.path if path)
        env = dict(os.environ, PYTHONPATH=os.pathsep.join(python_paths))
        command = [sys.executable, "-m", "skillflow"]
        crashed = subprocess.run(
            [*command, "run", str(yaml_path), "--run-dir", str(self.run),
             "--project", str(self.project), "--adapter", "crash_adapter"],
            env=env, capture_output=True, timeout=15,
        )
        self.assertEqual(crashed.returncode, 23, crashed.stderr.decode(errors="replace"))
        self.assertEqual(inspect(self.run)["status"], "running")
        recovered = subprocess.run(
            [*command, "resume", str(self.run), "--json"], env=env,
            capture_output=True, text=True, timeout=15, check=True,
        )
        result = json.loads(recovered.stdout)
        self.assertEqual(result["status"], "succeeded")
        self.assertEqual(
            [row["status"] for row in result["steps"]["task"]["attempts"]],
            ["interrupted", "succeeded"],
        )

    def test_cli_dry_run_does_not_create_directory_or_import_adapter(self):
        yaml_path = self.project / "workflow.yml"
        yaml_path.write_text(
            "workflow: dry-run\nsteps:\n  - id: task\n    skill: unknown\n",
            encoding="utf-8",
        )
        result = subprocess.run(
            [sys.executable, "-m", "skillflow", "run", str(yaml_path),
             "--run-dir", str(self.run), "--adapter", "nonexistent_demo", "--dry-run"],
            capture_output=True, text=True, timeout=15, check=True,
        )
        self.assertIn("execution plan", result.stdout)
        self.assertFalse(self.run.exists())

import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from skillflow.engine import decide, resume, start
from skillflow.workflow import load_workflow

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"


class HandoffTests(unittest.TestCase):
    def test_artifact_is_verified_after_review_and_edits_are_detected(self):
        with tempfile.TemporaryDirectory() as temp:
            run_dir = Path(temp) / "run"
            plan = load_workflow(EXAMPLES / "project-handoff.yml")
            report = start(plan, run_dir, EXAMPLES / "sample-project", ["skillflow.handoff"], 2)
            self.assertEqual(report["status"], "waiting")
            draft_dir = report["steps"]["handoff"]["attempts"][0]["output_dir"]
            draft = run_dir / draft_dir / "handoff.md"
            original = draft.read_bytes()
            self.assertIn(b"Markdown target is missing (deployment.md)", original)
            self.assertIn(b"src/notes.py", original)
            decide(run_dir, "review", "approved", "reviewer", "")
            draft.write_bytes(original + b"\nChanged after review.\n")
            failed = resume(run_dir)
            self.assertEqual(failed["status"], "failed")
            self.assertIn("differs", failed["steps"]["verify"]["attempts"][0]["error"])

            draft.write_bytes(original)
            completed = resume(run_dir)
            self.assertEqual(completed["status"], "succeeded")
            output = run_dir / completed["steps"]["verify"]["attempts"][-1]["output_dir"]
            self.assertEqual((output / "handoff.md").read_bytes(), original)
            metadata = json.loads((output / "verification.json").read_text(encoding="utf-8"))
            self.assertEqual(metadata["sha256"], hashlib.sha256(original).hexdigest())
            self.assertEqual(metadata["reviewed_by"], "reviewer")

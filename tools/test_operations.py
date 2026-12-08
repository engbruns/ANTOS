import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import operations
import runtime

class OperationsTests(unittest.TestCase):
    def test_dependencies(self):
        with tempfile.TemporaryDirectory() as directory:
            Path(directory, "a.py").write_text("import os\nfrom .x import y", encoding="utf-8")
            self.assertEqual(len(operations.dependencies(directory)["edges"]), 2)

    def test_dashboard(self):
        with tempfile.TemporaryDirectory() as directory, runtime.open_db(Path(directory, "db")) as db:
            runtime.record(db, "<script>", "code", 1)
            path = Path(directory, "report.html")
            operations.dashboard(db, path)
            self.assertIn("&lt;script&gt;", path.read_text(encoding="utf-8"))

    def test_dispatch(self):
        with tempfile.TemporaryDirectory() as directory, runtime.open_db(Path(directory, "db")) as db:
            events = [
                {"type": "item.completed", "item": {"type": "agent_message", "text": "first commentary"}},
                {"type": "item.completed", "item": {"type": "agent_message", "text": "391"}},
                {"type": "turn.completed", "usage": {"input_tokens": 10, "output_tokens": 1}},
            ]
            with patch("operations.shutil.which", return_value="codex"), patch("operations.subprocess.run") as run:
                run.return_value.returncode = 0
                run.return_value.stdout = "\n".join(map(json.dumps, events))
                result = operations.dispatch(db, "gigachad_worker", "test", None)
                command = run.call_args.args[0]
                self.assertIn("--ephemeral", command)
                self.assertIn("--ignore-user-config", command)
            self.assertTrue(result["success"])
            self.assertEqual(result["answer"], "391")
            self.assertIsNone(result["actual_model"])
            self.assertEqual(runtime.report(db)[0]["input_tokens"], 10)

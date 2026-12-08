"""Saved status exposes input failures without the complete delivery manifest."""

import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from council_runtime.jobs import read_status


class JobLimitStatusTests(unittest.TestCase):
    def test_input_failure_and_delivery_capabilities_are_visible(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            delivery = {"method": "files", "logical_prompt_bytes": 247507, "inline_prompt_bytes": 700,
                        "effective_limits": {"max_context_bytes": 1000000},
                        "capabilities": {"inline_transport": {"max_prompt_bytes": 180000}},
                        "source_manifest": [{"path": "complete-input.txt"}], "artifact_path": "request-inputs/seat"}
            row = {"participant_id": "seat", "stage": 2, "status": "input_incomplete",
                   "error": "The complete request was not read.", "delivery": delivery}
            result = {"status": "partial", "pipeline_status": "awaiting_chairman",
                      "chairman": {"status": "awaiting_codex"}, "stage2": [row]}
            (root / "run.json").write_text(json.dumps(result), encoding="utf-8")
            status = read_status(root)
            self.assertEqual(status["input_issues"][0]["status"], "input_incomplete")
            saved = status["participant_progress"][0]["delivery"]
            self.assertEqual(saved["capabilities"], delivery["capabilities"])
            self.assertEqual(saved["effective_limits"], delivery["effective_limits"])
            self.assertNotIn("source_manifest", saved)
            result["stage2"][0]["status"] = "input_unavailable"
            (root / "run.json").write_text(json.dumps(result), encoding="utf-8")
            self.assertEqual(read_status(root)["input_issues"][0]["status"], "input_unavailable")


if __name__ == "__main__":
    unittest.main()

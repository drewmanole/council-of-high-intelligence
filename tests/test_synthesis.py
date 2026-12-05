"""Exercise source traceability and the independent-review finalization gate."""

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from council_runtime.common import RouteError
from council_runtime.runner import finalize
from council_runtime.synthesis import file_hash, saved_sources
from synthesis_fixtures import gate_inputs


class SynthesisTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="council-synthesis-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.run = self.root / "run"
        self.run.mkdir()
        self.result = {"status": "partial", "collection_status": "partial", "mode": "architecture",
                       "pipeline_status": "awaiting_chairman", "chairman": {"status": "awaiting_codex"},
                       "question": "Compare all options and keep uncertainty.",
                       "stage1": [{"participant_id": "alpha", "status": "ok", "model": "fixture-a",
                                   "route": {"type": "fixture"}, "text": "A has a verified rate. B has unknown eligibility."}],
                       "stage2": [{"participant_id": "alpha", "status": "invalid_review",
                                   "text": "B still matters for large purchases; do not claim its eligibility."}],
                       "counts": {"answers": 1, "valid_reviews": 0}, "ranking": [], "label_map": {}, "disagreements": []}
        (self.run / "run.json").write_text(json.dumps(self.result))
        (self.run / "initial-context.txt").write_text("Use the same criteria for A and B.")
        self.report = self.root / "synthesis.md"
        self.report.write_text("A has a verified rate.\nB remains conditional: eligibility is unknown.\n")
        self.verification = self.root / "verification.json"
        self.verification.write_text(json.dumps([
            {"finding": "A rate", "sources": ["alpha"], "status": "confirmed", "evidence": "Fixture rate."},
            {"finding": "B eligibility", "sources": ["alpha"], "status": "unverified", "evidence": "No eligibility evidence."}]))
        self.coverage, self.fidelity = gate_inputs(self.run, self.report, self.verification)

    def update(self, path, action):
        value = json.loads(path.read_text())
        action(value)
        path.write_text(json.dumps(value))

    def finish(self):
        return finalize(self.run, self.report, self.verification, self.coverage, self.fidelity)

    def assert_pending(self):
        self.assertEqual(json.loads((self.run / "run.json").read_text())["chairman"]["status"], "awaiting_codex")
        self.assertFalse((self.run / "final.md").exists())

    def test_invalid_ballot_text_remains_a_source_without_a_vote(self):
        sources = saved_sources(self.run, self.result)
        self.assertIn("stage2/alpha", [row["id"] for row in sources["sources"]])
        final = self.finish()
        self.assertEqual(final["counts"]["valid_reviews"], 0)
        self.assertEqual((self.run / "final.md").read_bytes(), self.report.read_bytes())
        for name, key in (("final.md", "synthesis_sha256"), ("verification.json", "verification_sha256"),
                          ("coverage.json", "coverage_sha256")):
            self.assertEqual(file_hash(self.run / name), final["chairman"]["fidelity"][key])
        self.assertEqual((self.run / "fidelity.json").read_bytes(), self.fidelity.read_bytes())

    def test_missing_review_does_not_publish(self):
        self.fidelity.unlink()
        with self.assertRaises(OSError):
            self.finish()
        self.assert_pending()

    def test_removed_option_or_qualification_invalidates_review(self):
        for text in ("A has a verified rate.\n", "A has a verified rate. B is eligible.\n"):
            with self.subTest(text=text):
                self.report.write_text(text)
                with self.assertRaises(RouteError):
                    self.finish()
                self.assert_pending()

    def test_unresolved_material_issue_prevents_publication(self):
        self.update(self.fidelity, lambda x: x["issues"].append({"finding": "Unsupported recommendation",
                    "evidence": "The report accepts B without eligibility evidence.", "severity": "material", "resolved": False}))
        with self.assertRaisesRegex(RouteError, "material fidelity"):
            self.finish()
        self.assert_pending()

    def test_reviewer_must_read_invalid_ballot_and_all_sources(self):
        self.update(self.fidelity, lambda x: x["reviewed_sources"].remove("stage2/alpha"))
        with self.assertRaisesRegex(RouteError, "every saved source"):
            self.finish()
        self.assert_pending()

    def test_forged_quote_or_missing_verification_entry_is_rejected(self):
        original = self.coverage.read_bytes()
        for change in (lambda x: x["items"][0]["source_refs"][0].update(quote="An invented promise."),
                       lambda x: x["items"].pop()):
            self.coverage.write_bytes(original)
            self.update(self.coverage, change)
            with self.assertRaises(RouteError):
                self.finish()
            self.assert_pending()

    def test_collection_verification_and_coverage_changes_require_new_review(self):
        for name in ("collection", "source_manifest", "verification", "coverage"):
            with self.subTest(name=name):
                original = {path: path.read_bytes() for path in
                            (self.run / "run.json", self.verification, self.coverage)}
                if name == "collection":
                    self.update(self.run / "run.json", lambda x: x["stage2"][0].update(text="Changed peer evidence."))
                elif name == "source_manifest":
                    self.update(self.run / "run.json", lambda x: x.update(source_files=[{"id": "M001", "sha256": "changed"}]))
                elif name == "verification":
                    self.verification.write_text(self.verification.read_text() + "\n")
                else:
                    self.coverage.write_text(self.coverage.read_text() + "\n")
                with self.assertRaises(RouteError):
                    self.finish()
                self.assert_pending()
                for path, content in original.items():
                    path.write_bytes(content)

    def test_source_export_is_read_only_and_rejects_overwrite(self):
        script = Path(__file__).resolve().parents[1] / "scripts/council.py"
        destination = self.root / "sources.json"
        before = (self.run / "run.json").read_bytes()
        command = [sys.executable, "-B", str(script), "synthesis-sources", "--run-dir", str(self.run),
                   "--output-file", str(destination)]
        process = subprocess.run(command, capture_output=True, text=True)
        self.assertEqual(process.returncode, 0, process.stderr)
        self.assertEqual((self.run / "run.json").read_bytes(), before)
        self.assertEqual(json.loads(destination.read_text()), saved_sources(self.run, self.result))
        self.assertNotEqual(subprocess.run(command, capture_output=True).returncode, 0)


if __name__ == "__main__":
    unittest.main()

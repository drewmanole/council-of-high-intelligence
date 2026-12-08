"""Offline integration tests for per-route request delivery."""
from __future__ import annotations

import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from council_runtime import runner
from council_runtime.common import ParsedResponse, PreparedCommand, ProcessResult
from council_runtime.context import ContextError

BALLOT = json.dumps({"ranked_critiques": [
    {"label": "Response A", "assessment": "Check the first source."},
    {"label": "Response B", "assessment": "Check the second source."}], "disagreements": []})


def participant(identifier, kind="opencode", limits=None):
    result = {"id": identifier, "type": kind, "model": "fixture/model",
              "command": [sys.executable], "auth": {"mode": "env", "env": "FIXTURE_KEY"}}
    if limits is not None:
        result["limits"] = limits
    return result


class RequestDeliveryIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.snapshot = self.root / "snapshot"
        self.snapshot.mkdir()
        self.manifest = {"scope": "no repository supplied", "files": []}
        self.limits = {"max_context_bytes": 100_000, "max_prompt_bytes": None,
                       "max_input_tokens": None, "max_output_bytes": 100_000}
        self.preparations = []
        self.requests = []

    def fake_adapter(self, *, verified_inline_limit=None):
        def prepare(selected, stage, workspace, state, env, source_env, **options):
            source_files = options.get("source_files")
            self.preparations.append({"participant": selected["id"], "source_files": source_files,
                                      "workspace": workspace})
            reads = []
            for identifier, relative in (source_files or {}).items():
                data = (workspace / relative).read_bytes()
                lines = data.count(b"\n") + int(bool(data) and not data.endswith(b"\n"))
                reads.append({"source_id": identifier, "status": "completed", "start_line": 1, "end_line": lines})
            metadata = {}
            if verified_inline_limit is not None:
                metadata["transport_capabilities"] = {"max_prompt_bytes": verified_inline_limit,
                                                      "source": "offline_fixture"}
            return PreparedCommand([selected["id"]], env, workspace, metadata=metadata,
                                   parse_response=lambda output, model, request_stage: ParsedResponse(
                                       BALLOT, tools=reads))
        return SimpleNamespace(prepare=prepare)

    def process(self, argv, **options):
        self.requests.append({"participant": argv[0], "prompt": options["prompt"]})
        return ProcessResult("fixture-output", "", 0, "ok", 0.001)

    def stage(self, participants, *, overflow_policy="continue_partial"):
        return runner.run_stage(participants, 2, "Original anonymous input.\n" * 150,
                                self.root / "run", self.snapshot, {}, self.limits, self.manifest,
                                ["Response A", "Response B"], overflow_policy=overflow_policy)

    def test_two_routes_complete_when_the_third_cannot_deliver_the_full_input(self):
        selected = [participant("file-reviewer", limits={"max_prompt_bytes": 1_000}),
                    participant("inline-reviewer"),
                    participant("unsupported-reviewer", "gemini", {"max_prompt_bytes": 1_000})]
        with patch.object(runner, "adapter_for", return_value=self.fake_adapter()), patch.object(
                runner, "run_process", side_effect=self.process):
            records = self.stage(selected)
        by_id = {row["participant_id"]: row for row in records}
        self.assertEqual(by_id["file-reviewer"]["status"], "ok")
        self.assertEqual(by_id["inline-reviewer"]["status"], "ok")
        self.assertEqual(by_id["unsupported-reviewer"]["status"], "input_unavailable")
        self.assertEqual(by_id["unsupported-reviewer"]["attempts"], 0)
        self.assertEqual(by_id["file-reviewer"]["delivery"]["method"], "files")
        self.assertEqual(by_id["inline-reviewer"]["delivery"]["method"], "inline")
        self.assertEqual(by_id["file-reviewer"]["delivery"]["canonical_sha256"],
                         by_id["inline-reviewer"]["delivery"]["canonical_sha256"])
        self.assertEqual(sorted(row["participant"] for row in self.requests), ["file-reviewer", "inline-reviewer"])
        self.assertTrue(all(by_id[name]["attempts"] == 1 for name in ("file-reviewer", "inline-reviewer")))

    def test_require_all_stops_before_any_real_request_when_one_route_is_unavailable(self):
        selected = [participant("ready-one"), participant("ready-two"),
                    participant("unsupported", "gemini", {"max_prompt_bytes": 1_000})]
        checkpoints = []
        with patch.object(runner, "adapter_for", return_value=self.fake_adapter()), patch.object(
                runner, "run_process", side_effect=self.process):
            with self.assertRaises(ContextError):
                runner.run_stage(selected, 2, "Original input.\n" * 300, self.root / "run", self.snapshot,
                                 {}, self.limits, self.manifest, ["Response A", "Response B"],
                                 overflow_policy="require_all", checkpoint=checkpoints.append)
        self.assertFalse(self.requests)
        saved = {row["participant_id"]: row for row in checkpoints[-1]}
        self.assertEqual(saved["ready-one"]["status"], "skipped")
        self.assertEqual(saved["ready-two"]["status"], "skipped")
        self.assertEqual(saved["unsupported"]["status"], "input_unavailable")

    def test_verified_inline_downgrade_replans_to_files_before_one_paid_request(self):
        with patch.object(runner, "adapter_for", return_value=self.fake_adapter(verified_inline_limit=1_000)), patch.object(
                runner, "run_process", side_effect=self.process):
            records = self.stage([participant("reviewer")])
        self.assertEqual(records[0]["status"], "ok")
        self.assertEqual(records[0]["delivery"]["method"], "files")
        self.assertEqual(records[0]["attempts"], 1)
        self.assertEqual(len(self.requests), 1)
        self.assertLessEqual(len(self.requests[0]["prompt"].encode()), 1_000)
        self.assertEqual(len(self.preparations), 2)
        self.assertIsNone(self.preparations[0]["source_files"])
        self.assertTrue(self.preparations[1]["source_files"])

    def test_a_valid_ballot_counts_only_after_complete_file_reads(self):
        source = self.snapshot / "full-request.txt"
        source.write_text("one\ntwo\nthree\nfour\n")
        manifest = {"scope": "selected source files", "files": [
            {"id": "M001", "path": source.name, "lines": 4,
             "sha256": hashlib.sha256(source.read_bytes()).hexdigest()}]}
        delivery = {"method": "files", "required_source_ids": ["M001"], "source_manifest": manifest["files"]}
        for ranges, expected in (([(1, 2), (4, 4)], "input_incomplete"), ([(3, 4), (1, 2)], "ok")):
            with self.subTest(ranges=ranges):
                reads = [{"source_id": "M001", "status": "completed", "start_line": start, "end_line": end}
                         for start, end in ranges]
                prepared = PreparedCommand(["reviewer"], {}, self.snapshot,
                    parse_response=lambda output, model, stage: ParsedResponse(BALLOT, tools=reads))
                with patch.object(runner, "run_process", side_effect=self.process):
                    record = runner._invoke(participant("reviewer"),
                                            {"participant_id": "reviewer", "stage": 2, "delivery": delivery},
                                            prepared, "Read the complete input.", self.limits, manifest,
                                            ["Response A", "Response B"])
                self.assertEqual(record["status"], expected)
                self.assertEqual("review" in record, expected == "ok")
                self.assertEqual(record["text"], BALLOT)


if __name__ == "__main__":
    unittest.main()

"""Request budgets and complete file delivery tests. No model calls."""
from __future__ import annotations

import hashlib
import json
import random
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from council_runtime import capabilities
from council_runtime.common import RouteError
from council_runtime.protocol import anonymous_ballot, review_prompt


class RequestCapabilityTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.snapshot = self.root / "snapshot"
        self.snapshot.mkdir()
        self.manifest = {"scope": "no repository supplied", "files": []}
        self.participant = {"id": "reviewer", "type": "opencode", "model": "venice/example"}
        self.limits = {"max_context_bytes": 100_000, "max_prompt_bytes": None,
                       "max_input_tokens": None, "max_output_bytes": 100_000}

    def plan(self, prompt, *, stage=2, participant=None, limits=None, source_files=None):
        return capabilities.plan_request(participant or self.participant, stage, prompt,
                                         self.snapshot, self.manifest, source_files,
                                         limits or self.limits, self.root / "private", self.root / "events")

    def test_logical_and_transport_sizes_use_utf8_bytes(self):
        prompt = "é" * 400
        plan = self.plan(prompt)
        self.assertEqual(plan["delivery"]["logical_prompt_bytes"], 800)
        self.assertEqual(plan["delivery"]["inline_prompt_bytes"], 800)
        with self.assertRaisesRegex(RouteError, "800 bytes"):
            self.plan(prompt, limits={**self.limits, "max_context_bytes": 799})

    def test_participant_limits_override_values_and_can_clear_optional_limits(self):
        parent = {**self.limits, "max_prompt_bytes": 1_000, "max_input_tokens": 100}
        selected = {**self.participant, "limits": {"max_prompt_bytes": None, "max_input_tokens": None,
                                                 "max_output_bytes": 4_000}}
        plan = self.plan("x" * 2_000, participant=selected, limits=parent)
        self.assertEqual(plan["delivery"]["method"], "inline")
        self.assertEqual(plan["limits"]["max_output_bytes"], 4_000)
        self.assertIsNone(plan["limits"]["max_prompt_bytes"])
        self.assertEqual(parent["max_prompt_bytes"], 1_000)

    def test_file_packet_preserves_all_anonymous_answers_and_canonical_hash(self):
        answers = [{"participant_id": "private-author-one", "model": "private-provider/model-one",
                    "text": "First independent finding.\n" * 80},
                   {"participant_id": "private-author-two", "model": "private-provider/model-two",
                    "text": "Second independent finding.\n" * 80}]
        ballot, mapping = anonymous_ballot(answers, rng=random.Random(7))
        prompt = review_prompt("Check the evidence.", "Frozen materials.", ballot)
        limits = {**self.limits, "max_prompt_bytes": 1_000}
        plan = self.plan(prompt, limits=limits)
        self.assertEqual(plan["delivery"]["method"], "files")
        rows = plan["manifest"]["files"]
        self.assertEqual(len(rows), 1)
        data = (plan["snapshot"] / rows[0]["path"]).read_bytes()
        packet_text = data.decode("utf-8")
        restored = ("".join(json.loads(packet_text))
                    if plan["delivery"]["packet_encoding"] == "json_string_chunks" else packet_text)
        self.assertEqual(restored, prompt)
        self.assertEqual(plan["delivery"]["canonical_sha256"], hashlib.sha256(prompt.encode()).hexdigest())
        self.assertEqual(rows[0]["sha256"], hashlib.sha256(data).hexdigest())
        self.assertEqual(rows[0]["bytes"], len(data))
        self.assertLessEqual(len(plan["prompt"].encode("utf-8")), 1_000)
        for answer in answers:
            self.assertIn(answer["text"].replace("\n", "\\n"), restored)
        visible = data.decode() + plan["prompt"] + json.dumps(plan["manifest"])
        for private in [*mapping.values(), "private-provider", "model-one", "model-two"]:
            self.assertNotIn(private, visible)
        saved = self.root / "events" / plan["delivery"]["artifact_path"]
        self.assertEqual((saved / "full-request.txt").read_bytes(), prompt.encode("utf-8"))
        self.assertEqual((plan["snapshot"] / rows[0]["path"]).stat().st_mode & 0o777, 0o600)

    def test_file_transport_does_not_bypass_the_logical_budget(self):
        with self.assertRaisesRegex(RouteError, "max_context_bytes"):
            self.plan("x" * 3_000, limits={**self.limits, "max_prompt_bytes": 1_000,
                                           "max_context_bytes": 2_000})
        self.assertFalse((self.root / "private/request-inputs").exists())

    def test_unsupported_file_delivery_stops_before_preparation(self):
        selected = {**self.participant, "type": "openai-compatible"}
        with self.assertRaisesRegex(RouteError, "File delivery is unavailable"):
            self.plan("x" * 3_000, participant=selected,
                      limits={**self.limits, "max_prompt_bytes": 1_000})
        self.assertFalse((self.root / "private/request-inputs").exists())

    def test_input_token_limit_requires_an_exact_model_counter(self):
        limits = {**self.limits, "max_input_tokens": 10, "max_prompt_bytes": 1_000}
        with patch("council_runtime.config.adapter_for", return_value=SimpleNamespace()):
            with self.assertRaisesRegex(RouteError, "no verified model-specific"):
                self.plan("x" * 3_000, limits=limits)
        for count in (True, -1, "9"):
            with self.subTest(count=count), patch("council_runtime.config.adapter_for", return_value=
                    SimpleNamespace(count_input_tokens=lambda participant, prompt: count)):
                with self.assertRaisesRegex(RouteError, "verified count"):
                    self.plan("test", limits=limits)
        with patch("council_runtime.config.adapter_for", return_value=SimpleNamespace(
                count_input_tokens=lambda participant, prompt: 11)):
            with self.assertRaisesRegex(RouteError, "11 input tokens"):
                self.plan("x" * 3_000, limits=limits)
        with patch("council_runtime.config.adapter_for", return_value=SimpleNamespace(
                count_input_tokens=lambda participant, prompt: 10)):
            plan = self.plan("test", limits=limits)
        self.assertEqual(plan["delivery"]["input_tokens"], 10)
        self.assertEqual(plan["delivery"]["token_count_source"], "adapter_counter")

    def test_file_packet_preserves_selected_sources(self):
        source = "Keep this exact source.\n"
        (self.snapshot / "selected.txt").write_text(source)
        self.manifest = {"scope": "selected source files", "files": [
            {"id": "M001", "path": "selected.txt", "lines": 1, "bytes": len(source.encode()),
             "sha256": hashlib.sha256(source.encode()).hexdigest()}]}
        plan = self.plan("x" * 3_000, source_files={"M001": "selected.txt"},
                         limits={**self.limits, "max_prompt_bytes": 1_000})
        self.assertEqual((plan["snapshot"] / "selected.txt").read_text(), source)
        self.assertEqual(plan["source_files"]["M001"], "selected.txt")

    def test_stage_one_file_delivery_preserves_repository_sources(self):
        source = "Read this implementation.\n"
        (self.snapshot / "implementation.py").write_text(source)
        self.manifest = {"scope": "tracked working-tree files plus explicit includes", "files": [
            {"path": "implementation.py", "bytes": len(source.encode()),
             "sha256": hashlib.sha256(source.encode()).hexdigest()}]}
        plan = self.plan("Read implementation.py.\n" * 200, stage=1,
                         limits={**self.limits, "max_prompt_bytes": 1_000})
        self.assertEqual((plan["snapshot"] / "implementation.py").read_text(), source)
        row = next(item for item in plan["manifest"]["files"] if item["path"] == "implementation.py")
        self.assertEqual(row["lines"], 1)
        self.assertEqual(plan["source_files"][row["id"]], "implementation.py")
        from council_runtime.codex_exec import _verify_source_workspace
        _verify_source_workspace(plan["snapshot"], plan["source_files"])
        self.assertIn(f"{row['id']}: implementation.py", plan["prompt"])

    def test_request_line_count_matches_literal_lf_source_readers(self):
        prompt = ("First segment\u2028Second segment\u0085" * 10 + "\n") * 20
        plan = self.plan(prompt, limits={**self.limits, "max_prompt_bytes": 1_000})
        identifier, = plan["delivery"]["required_source_ids"]
        row = next(item for item in plan["manifest"]["files"] if item["id"] == identifier)
        self.assertEqual(row["lines"], 20)
        self.assertEqual(plan["delivery"]["packet_encoding"], "utf8_text")
        capabilities.require_full_reads([
            {"source_id": identifier, "status": "completed", "start_line": 1, "end_line": 20}],
            plan["delivery"])

    def test_giant_unicode_line_uses_lossless_small_json_string_chunks(self):
        prompt = "Task:\n" + ('🙂漢字e\u0301"\\\x00\u2028' * 900) + "\nRequired output: exact evidence."
        plan = self.plan(prompt, limits={**self.limits, "max_prompt_bytes": 1_000})
        delivery = plan["delivery"]
        self.assertEqual(delivery["packet_encoding"], "json_string_chunks")
        identifier, = delivery["required_source_ids"]
        row = next(item for item in plan["manifest"]["files"] if item["id"] == identifier)
        packet = (plan["snapshot"] / row["path"]).read_bytes()
        chunks = json.loads(packet)
        self.assertTrue(all(isinstance(chunk, str) and len(chunk) <= 256 for chunk in chunks))
        self.assertEqual("".join(chunks), prompt)
        self.assertTrue(all(len(line) <= 2_048 for line in packet.split(b"\n")))
        self.assertEqual(delivery["packet_bytes"], len(packet))
        self.assertEqual(delivery["packet_lines"], packet.count(b"\n"))
        self.assertEqual(row["lines"], delivery["packet_lines"])
        self.assertEqual(delivery["packet_sha256"], hashlib.sha256(packet).hexdigest())
        self.assertEqual(row["sha256"], delivery["packet_sha256"])
        self.assertEqual(delivery["canonical_sha256"], hashlib.sha256(prompt.encode()).hexdigest())
        self.assertNotEqual(delivery["canonical_sha256"], delivery["packet_sha256"])
        self.assertIn("Concatenate the decoded strings exactly in order", plan["prompt"])
        self.assertIn("at most 4 lines", plan["prompt"])
        self.assertIn("next.byte_offset", plan["prompt"])
        self.assertLessEqual(len(plan["prompt"].encode()), 1_000)
        saved = self.root / "events" / delivery["artifact_path"]
        self.assertEqual((saved / "full-request.txt").read_text(), prompt)
        self.assertEqual((saved / "full-request.json").read_bytes(), packet)
        stored = json.loads((saved / "delivery.json").read_text())
        self.assertEqual(stored["source_manifest"], plan["manifest"]["files"])
        self.assertEqual(stored["packet_sha256"], hashlib.sha256(packet).hexdigest())
        from council_runtime.codex_worker import _source_excerpt
        cursor = {"start_line": 1, "line_count": 4, "byte_offset": 0}
        excerpts, reads = [], []
        while cursor is not None:
            excerpt, coverage = _source_excerpt(packet, cursor["start_line"], cursor["line_count"], cursor["byte_offset"])
            excerpts.append(excerpt["text"])
            self.assertLessEqual(len(excerpt["text"].encode()), 8_192)
            reads.append({"source_id": identifier, "status": "completed", **coverage})
            cursor = excerpt["next"]
        self.assertEqual("".join(excerpts).encode(), packet)
        capabilities.require_full_reads(reads, delivery)

    def test_short_lines_keep_the_raw_packet_unchanged(self):
        prompt = ("x" * 2_047 + "\n") * 3
        plan = self.plan(prompt, limits={**self.limits, "max_prompt_bytes": 1_000})
        delivery = plan["delivery"]
        self.assertEqual(delivery["packet_encoding"], "utf8_text")
        row, = plan["manifest"]["files"]
        self.assertEqual((plan["snapshot"] / row["path"]).read_text(), prompt)
        self.assertEqual(delivery["packet_sha256"], delivery["canonical_sha256"])
        self.assertEqual(delivery["packet_lines"], 3)
        self.assertIn("at most 4 lines", plan["prompt"])

    def test_codex_encoded_packet_respects_the_verified_reader_bound(self):
        selected = {**self.participant, "type": "codex_exec"}
        with patch("council_runtime.codex_worker.MAX_SOURCE_BYTES", 1_024):
            described = capabilities.describe(selected)
            self.assertEqual(described["file_transport"],
                             {"max_file_bytes": 1_024, "source": "adapter_reader_bound"})
            with self.assertRaisesRegex(RouteError, "verified reader limit is 1024"):
                self.plan("🙂" * 1_000, participant=selected,
                          limits={**self.limits, "max_prompt_bytes": 1_000})
        self.assertFalse((self.root / "private/request-inputs").exists())
        self.assertEqual(capabilities.describe(self.participant)["file_transport"],
                         {"max_file_bytes": None, "source": "unknown"})

    def test_snapshot_file_budget_does_not_apply_to_the_derived_request_packet(self):
        plan = self.plan("x" * 4_000, limits={**self.limits, "max_prompt_bytes": 1_000,
                                             "max_file_bytes": 1_024})
        self.assertGreater(plan["delivery"]["packet_bytes"], 1_024)

    def test_complete_file_reads_require_gap_free_confirmed_ranges(self):
        delivery = {"required_source_ids": ["M001"], "source_manifest": [{"id": "M001", "lines": 6}]}
        def row(start, end, status="completed", source="M001"):
            return {"source_id": source, "status": status, "start_line": start, "end_line": end}
        for reads in ([], [row(1, 2), row(1, 2)], [row(1, 2), row(4, 6)],
                      [row(1, 6, "failed")], [row(1, 6, source="other")]):
            with self.subTest(reads=reads), self.assertRaises(RouteError):
                capabilities.require_full_reads(reads, delivery)
        capabilities.require_full_reads([row(5, 6), row(1, 3), row(3, 5), row(1, 3)], delivery)


if __name__ == "__main__":
    unittest.main()

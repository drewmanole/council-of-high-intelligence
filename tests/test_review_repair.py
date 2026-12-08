"""One same-author repair follows a saved invalid ballot and cannot add votes."""

import copy
import concurrent.futures
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from council_runtime.common import PreparedCommand, write_private as native_write_private
from council_runtime.runner import _invoke as native_invoke, _reserve_review_repair, interrupt_result, run_stage
from council_runtime.jobs import read_status, read_results


class ReviewRepairTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.snapshot = self.root / "snapshot"
        self.snapshot.mkdir()
        self.output = self.root / "output"
        self.output.mkdir()
        self.labels = ["Response A", "Response B"]
        self.participants = [
            {"id": "seat-alpha", "type": "openai-compatible", "model": "fixture/alpha",
             "auth": {"mode": "env", "env": "ALPHA_KEY"}, "web_search": True, "timeout_seconds": 17},
            {"id": "seat-beta", "type": "openai-compatible", "model": "fixture/beta",
             "auth": {"mode": "env", "env": "BETA_KEY"}, "timeout_seconds": 23},
        ]
        self.limits = {"max_context_bytes": 10000, "max_output_bytes": 10000}
        self.checkpoints, self.calls = [], []
        self.repair_status = "ok"
        self.initial_status = "invalid_review"
        self.auth_changed = False
        self.no_auth_identity = False
        self.cancel = threading.Event()

    def tearDown(self):
        self.temp.cleanup()

    def prepare(self, participant, stage, temporary, snapshot, source_env, sha256,
                cancel_event=None, **options):
        repair = "review-repairs" in temporary.parts
        record = {"participant_id": participant["id"], "model": participant["model"],
                  "stage": stage, "status": "preparing", "attempts": 0, "text": "", "exit_code": None}
        credential = "changed" if repair and self.auth_changed else participant["id"]
        return record, PreparedCommand(["repair" if repair else "initial"], {}, temporary,
                                       secrets=[] if self.no_auth_identity else [credential])

    def invoke(self, participant, record, prepared, prompt, limits, manifest, labels, cancel_event=None):
        repair = prepared.argv == ["repair"]
        if repair:
            saved = self.checkpoints[-1][0]
            self.assertEqual(saved["status"], "invalid_review")
            self.assertEqual(saved["review_attempts"][1]["status"], "reserved")
            self.assertFalse(participant["web_search"])
            self.assertEqual(manifest, {"files": []})
            self.assertEqual(participant["model"], "fixture/alpha")
            self.assertEqual(participant["timeout_seconds"], 17)
            self.assertNotIn("unshared source context", prompt)
            self.assertNotIn("fixture/beta", prompt)
        self.calls.append((participant["id"], repair, prompt))
        record.update(status=self.repair_status if repair else
                      self.initial_status if participant["id"] == "seat-alpha" else "ok",
                      attempts=1, exit_code=0, text="own invalid review" if not repair else "fixed review")
        if record["status"] == "ok":
            record.update(review={"ranking": self.labels, "critiques": [], "disagreements": []},
                          review_format="ranked_critiques")
        elif record["status"] == "invalid_review":
            record.update(error="Invalid rank order", review_error_code="ranking_invalid",
                          review_error_details={"expected_count": 2})
        return record

    def checkpoint(self, rows):
        self.checkpoints.append(copy.deepcopy(rows))

    def run_stage(self, max_requests=1):
        with patch("council_runtime.runner._prepare", side_effect=self.prepare), \
                patch("council_runtime.runner._invoke", side_effect=self.invoke):
            return run_stage(self.participants, 2, "unshared source context", self.root / "temporary",
                             self.snapshot, {}, self.limits, {"files": []}, self.labels,
                             checkpoint=self.checkpoint, cancel_event=self.cancel,
                             event_root=self.output, review_repair={"max_requests": max_requests})

    def test_one_saved_reservation_same_route_no_tools_and_one_effective_ballot(self):
        result = self.run_stage()
        self.assertEqual(len(self.calls), 3)
        self.assertEqual([row["status"] for row in result], ["ok", "ok"])
        repaired = result[0]
        self.assertEqual(repaired["effective_review_attempt"], 1)
        self.assertEqual(repaired["attempts"], 2)
        self.assertEqual(repaired["review_attempts"][0]["text"], "own invalid review")
        self.assertEqual(repaired["review_attempts"][0]["status"], "invalid_review")
        self.assertEqual(repaired["review_attempts"][1]["status"], "ok")
        saved = self.output / "review-repairs/seat-alpha/attempt-1/attempt.json"
        self.assertEqual(json.loads(saved.read_text())["status"], "ok")
        self.assertEqual(sum(row["status"] == "ok" for row in result), 2)
        before_reservation = [rows for rows in self.checkpoints
                              if rows and rows[0]["status"] == "invalid_review" and not rows[0].get("review_attempts")]
        self.assertTrue(before_reservation)

    def test_disabled_and_provider_failure_do_not_dispatch_repair(self):
        result = self.run_stage(0)
        self.assertEqual(len(self.calls), 2)
        self.assertNotIn("review_attempts", result[0])
        self.calls.clear()
        self.initial_status = "route_error"
        result = self.run_stage()
        self.assertEqual(len(self.calls), 2)
        self.assertNotIn("review_attempts", result[0])

    def test_repair_failure_keeps_original_review_without_a_second_repair(self):
        self.repair_status = "invalid_review"
        result = self.run_stage()
        self.assertEqual(len(self.calls), 3)
        self.assertEqual(result[0]["status"], "invalid_review")
        self.assertEqual(result[0]["text"], "own invalid review")
        self.assertEqual(len(result[0]["review_attempts"]), 2)

    def test_changed_or_unverifiable_account_never_reaches_provider(self):
        self.auth_changed = True
        result = self.run_stage()
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(result[0]["review_attempts"][1]["error_code"], "auth_identity_changed")
        self.calls.clear()
        self.no_auth_identity = True
        result = self.run_stage()
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(result[0]["review_attempts"][1]["error_code"], "auth_identity_unverified")

    def test_oversized_repair_prompt_is_not_cut_or_dispatched(self):
        self.limits["max_context_bytes"] = 100
        result = self.run_stage()
        self.assertEqual(len(self.calls), 2)
        attempt = result[0]["review_attempts"][1]
        self.assertEqual(attempt["status"], "input_too_large")
        self.assertGreater(attempt["prompt_bytes"], attempt["prompt_limit_bytes"])

    def test_cancel_before_reservation_prevents_provider_request(self):
        record = {"participant_id": "seat-alpha", "status": "invalid_review", "attempts": 1,
                  "exit_code": 0, "text": "own review"}
        self.cancel.set()
        result = _reserve_review_repair(record, self.labels, self.limits, self.participants[0],
                                       PreparedCommand([], {}, self.root, secrets=["selected"]),
                                       self.output, self.cancel)
        self.assertIsNone(result)
        self.assertEqual(record["review_attempts"][1]["status"], "interrupted")

    def test_cancel_after_reservation_prevents_process_dispatch(self):
        def checkpoint(rows):
            self.checkpoint(rows)
            if any(row.get("review_attempts", [{}])[-1].get("status") == "reserved" for row in rows):
                self.cancel.set()

        def invoke(participant, record, prepared, *args):
            if prepared.argv == ["repair"]:
                return native_invoke(participant, record, prepared, *args)
            return self.invoke(participant, record, prepared, *args)

        with patch("council_runtime.runner._prepare", side_effect=self.prepare), \
                patch("council_runtime.runner._invoke", side_effect=invoke), \
                patch("council_runtime.runner.run_process") as process:
            result = run_stage(self.participants, 2, "input", self.root / "temporary", self.snapshot,
                               {}, self.limits, {"files": []}, self.labels, checkpoint=checkpoint,
                               cancel_event=self.cancel, event_root=self.output,
                               review_repair={"max_requests": 1})
        process.assert_not_called()
        self.assertEqual(result[0]["review_attempts"][1]["status"], "interrupted")
        self.assertEqual(result[0]["review_attempts"][1]["attempts"], 0)

    def test_cancellation_during_repair_stops_process_without_another_request(self):
        def prepare(*args, **kwargs):
            record, command = self.prepare(*args, **kwargs)
            if command.argv == ["repair"]:
                command.argv = [sys.executable, "-c", "import time; time.sleep(10)"]
                command.cwd = self.root
            return record, command

        def invoke(participant, record, prepared, *args):
            if prepared.argv[0] == sys.executable:
                timer = threading.Timer(0.1, self.cancel.set)
                timer.start()
                try:
                    return native_invoke(participant, record, prepared, *args)
                finally:
                    timer.cancel()
            return self.invoke(participant, record, prepared, *args)

        with patch("council_runtime.runner._prepare", side_effect=prepare), \
                patch("council_runtime.runner._invoke", side_effect=invoke):
            result = run_stage(self.participants, 2, "input", self.root / "temporary", self.snapshot,
                               {}, self.limits, {"files": []}, self.labels, checkpoint=self.checkpoint,
                               cancel_event=self.cancel, event_root=self.output,
                               review_repair={"max_requests": 1})
        attempt = result[0]["review_attempts"][1]
        self.assertEqual(attempt["status"], "interrupted")
        self.assertEqual(attempt["attempts"], 1)
        self.assertLess(attempt["duration_seconds"], 2)
        self.assertEqual(result[0]["status"], "invalid_review")
        self.assertEqual(len(self.calls), 2)

    def test_other_seat_checkpoints_on_coordinator_thread_while_repair_waits(self):
        repair_started, beta_checkpoint = threading.Event(), threading.Event()
        coordinator = threading.get_ident()

        def checkpoint(rows):
            self.assertEqual(threading.get_ident(), coordinator)
            self.checkpoint(rows)
            if any(row["participant_id"] == "seat-beta" and row["status"] == "ok" for row in rows):
                beta_checkpoint.set()

        def invoke(participant, record, prepared, *args):
            if prepared.argv == ["repair"]:
                repair_started.set()
                self.assertTrue(beta_checkpoint.wait(2), "Other completed seats must save during repair")
            elif participant["id"] == "seat-beta":
                self.assertTrue(repair_started.wait(2), "Repair must overlap the other request")
            return self.invoke(participant, record, prepared, *args)

        with patch("council_runtime.runner._prepare", side_effect=self.prepare), \
                patch("council_runtime.runner._invoke", side_effect=invoke):
            result = run_stage(self.participants, 2, "input", self.root / "temporary", self.snapshot,
                               {}, self.limits, {"files": []}, self.labels, checkpoint=checkpoint,
                               cancel_event=self.cancel, event_root=self.output,
                               review_repair={"max_requests": 1})
        self.assertEqual([row["status"] for row in result], ["ok", "ok"])

    def test_unexpected_repair_failure_keeps_healthy_seat_and_spends_reservation(self):
        with patch("council_runtime.runner._execute_review_repair", side_effect=OSError("fixture")):
            result = self.run_stage()
        self.assertEqual(result[1]["status"], "ok")
        self.assertEqual(result[0]["status"], "invalid_review")
        self.assertEqual(result[0]["review_attempts"][1]["request_outcome"], "unknown")
        self.assertEqual(len(self.calls), 2)

    def test_submit_failure_does_not_stop_other_seats_or_reissue(self):
        native_submit = concurrent.futures.ThreadPoolExecutor.submit

        def submit(executor, function, *args, **kwargs):
            if getattr(function, "__name__", "") == "_execute_review_repair":
                raise RuntimeError("Fixture dispatcher failure")
            return native_submit(executor, function, *args, **kwargs)

        with patch.object(concurrent.futures.ThreadPoolExecutor, "submit", new=submit):
            result = self.run_stage()
        self.assertEqual(result[1]["status"], "ok")
        self.assertEqual(result[0]["status"], "invalid_review")
        self.assertEqual(result[0]["review_attempts"][1]["error_code"], "repair_dispatch_failed")
        self.assertEqual(len(self.calls), 2)

    def test_separate_artifact_failure_keeps_repaired_ballot_in_checkpoint(self):
        def write(path, data):
            if path.name == "attempt.json":
                raise OSError("Fixture write failure")
            return native_write_private(path, data)

        with patch("council_runtime.runner.write_private", side_effect=write):
            result = self.run_stage()
        self.assertEqual(result[0]["status"], "ok")
        self.assertIn("artifact_error", result[0]["review_attempts"][1])
        self.assertEqual(self.checkpoints[-1][0]["status"], "ok")

    def test_status_has_attempt_metadata_results_keep_raw_attempts_without_recount(self):
        attempt = {"attempt": 0, "kind": "initial", "status": "invalid_review", "text": "private raw review",
                   "stdout": "large transport transcript", "stderr": "raw diagnostics", "attempts": 1,
                   "review_error_code": "ranking_invalid", "review_error_details": {"expected_count": 2}}
        row = {"participant_id": "seat-alpha", "stage": 2, "status": "invalid_review", "review_attempts": [attempt]}
        result = {"status": "partial", "chairman": {"status": "awaiting_codex"},
                  "pipeline_status": "awaiting_chairman", "counts": {"valid_reviews": 0},
                  "stage1": [], "stage2": [row]}
        path = self.output / "run.json"
        path.write_text(json.dumps(result))
        before = path.read_bytes()
        status = read_status(self.output)
        summary = status["participant_progress"][0]["review_attempts"][0]
        self.assertEqual(summary["review_error_code"], "ranking_invalid")
        self.assertNotIn("text", summary)
        self.assertNotIn("stdout", summary)
        self.assertNotIn("stderr", summary)
        self.assertEqual(read_results(self.output)["stage2"][0]["review_attempts"][0], attempt)
        self.assertEqual(status["counts"], {"valid_reviews": 0})
        self.assertEqual(path.read_bytes(), before)

    def test_recovery_marks_reserved_repair_unknown_and_never_dispatches(self):
        record = {"participant_id": "seat-alpha", "status": "invalid_review", "stage": 2,
                  "text": "own review", "review_attempts": [{"attempt": 1, "status": "reserved"}]}
        result = {"status": "partial", "stage1": [], "stage2": [record], "label_map": {},
                  "counts": {"answers": 0, "valid_reviews": 0}, "ranking": [], "disagreements": [],
                  "chairman": {"status": "pending"}}
        with patch("council_runtime.runner.write_results"), patch("council_runtime.runner.run_process") as process:
            interrupt_result(self.output, result, "Worker lost")
        process.assert_not_called()
        self.assertEqual(record["review_attempts"][0]["request_outcome"], "unknown")
        self.assertEqual(record["review_attempts"][0]["status"], "interrupted")


if __name__ == "__main__":
    unittest.main()

"""Bounded durable evidence, safe recovery, and read-only overlays."""

import copy
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from council_runtime.event_journal import EventJournal, JournalError, merge_event_journals, read_event_journal


class EventJournalTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="council-journal-")
        self.root = Path(self.temp.name).resolve()
        self.path = self.root / "events" / "stage-1" / "seat-astra.jsonl"
        self.web = {"tool": "web_search", "id": "web-1", "status": "completed", "query": "Council evidence"}

    def tearDown(self):
        self.temp.cleanup()

    def writer(self, limit=4096):
        return EventJournal(self.path, limit, "seat-astra", 1)

    def read(self, **options):
        return read_event_journal(self.path, 4096, "seat-astra", 1, **options)

    def result(self):
        return {"configured_participants": ["seat-astra"], "event_journal_limit_bytes": 4096,
                "collection_status": "running", "stage1": [], "stage2": [],
                "counts": {"answers": 0, "valid_reviews": 0}}

    def test_private_complete_events_are_synced(self):
        journal = self.writer()
        with patch("council_runtime.event_journal.os.fsync", wraps=os.fsync) as sync:
            journal.append("web", self.web)
        self.assertEqual(sync.call_count, 1)
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.path.parent.stat().st_mode & 0o777, 0o700)
        self.assertEqual(self.path.parent.parent.stat().st_mode & 0o777, 0o700)
        events, issue = self.read()
        self.assertIsNone(issue)
        self.assertEqual(events[0]["data"], self.web)
        self.assertEqual(events[0]["sequence"], 1)

    def test_minimum_config_limit_accepts_one_event_then_fails_without_partial_write(self):
        journal = self.writer(1024)
        journal.append("web", self.web)
        before = self.path.read_bytes()
        with self.assertRaises(JournalError) as error:
            journal.append("web", {**self.web, "query": "x" * 1000})
        self.assertEqual(error.exception.code, "journal_limit")
        self.assertEqual(self.path.read_bytes(), before)

    def test_active_trailing_bytes_keep_the_complete_prefix(self):
        self.writer().append("web", self.web)
        with self.path.open("ab") as stream:
            stream.write(b'{"unfinished":')
        events, issue = self.read()
        self.assertEqual(len(events), 1)
        self.assertIsNone(issue)
        events, issue = self.read(allow_incomplete_tail=False)
        self.assertEqual(len(events), 1)
        self.assertEqual(issue["error_code"], "journal_incomplete")

    def test_complete_corrupt_line_does_not_hide_previous_evidence(self):
        self.writer().append("web", self.web)
        with self.path.open("ab") as stream:
            stream.write(b'{"invalid": true}\n')
        events, issue = self.read()
        self.assertEqual(len(events), 1)
        self.assertEqual(issue["error_code"], "journal_corrupt")

    def test_wrong_scope_duplicate_keys_and_nonfinite_values_are_rejected(self):
        self.writer().append("web", self.web)
        original = self.path.read_text()
        for corrupted in (original.replace('"stage":1', '"stage":2'),
                          original.replace('"sequence":1', '"sequence":1,"sequence":1'),
                          original.replace('"sequence":1', '"sequence":NaN')):
            with self.subTest(corrupted=corrupted):
                self.path.write_text(corrupted)
                events, issue = self.read()
                self.assertEqual(events, [])
                self.assertEqual(issue["error_code"], "journal_corrupt")

    def test_invalid_events_do_not_write_arguments_credentials_or_raw_data(self):
        journal = self.writer()
        for kind, data in (("failure", {"error_code": "policy_violation", "error_details": {"arguments": "secret"}}),
                           ("web", {**self.web, "raw": "secret"}),
                           ("read", {"source_id": "one", "status": "completed", "start_line": True, "end_line": 2}),
                           ("failure", {"error_code": "error", "error_details": {"stage": float("inf")}})):
            with self.subTest(kind=kind, data=data), self.assertRaises(JournalError):
                journal.append(kind, data)
        self.assertEqual(self.path.read_bytes(), b"")

    def test_query_tokens_and_url_credentials_are_removed(self):
        self.writer().append("web", {**self.web, "query": "token=private-key",
                                     "action": {"type": "openPage", "url": "https://alice:password@example.org/page?token=hidden#secret"}})
        raw = self.path.read_text()
        for secret in ("private-key", "alice", "password", "hidden", "#secret"):
            self.assertNotIn(secret, raw)

    def test_native_nullable_and_other_web_actions_are_accepted(self):
        journal = self.writer()
        for index, action in enumerate(({"type": "other"}, {"type": "search", "query": None, "queries": None},
                                        {"type": "openPage", "url": None})):
            journal.append("web", {**self.web, "id": f"web-{index}", "action": action})
        events, issue = self.read()
        self.assertIsNone(issue)
        self.assertEqual(len(events), 3)

    def test_reader_size_limit_keeps_the_complete_prefix(self):
        journal = self.writer()
        journal.append("web", self.web)
        first_size = self.path.stat().st_size
        journal.append("web", {**self.web, "id": "web-2"})
        events, issue = read_event_journal(self.path, first_size + 1, "seat-astra", 1)
        self.assertEqual(len(events), 1)
        self.assertEqual(issue["error_code"], "journal_limit")

    def test_symbolic_link_file_and_directory_are_not_followed(self):
        target = self.root / "target"
        target.write_text("private")
        self.path.parent.mkdir(parents=True, mode=0o700)
        self.path.symlink_to(target)
        with self.assertRaises(JournalError):
            self.writer()
        self.assertEqual(self.read()[1]["error_code"], "journal_corrupt")
        self.path.unlink()
        self.path.parent.rmdir()
        self.path.parent.symlink_to(self.root, target_is_directory=True)
        with self.assertRaises(JournalError):
            self.writer()
        self.assertEqual(target.read_text(), "private")

    def test_fifo_does_not_block_reader(self):
        self.path.parent.mkdir(parents=True, mode=0o700)
        os.mkfifo(self.path, 0o600)
        self.assertEqual(self.read()[1]["error_code"], "journal_corrupt")

    def test_io_failure_is_explicit(self):
        journal = self.writer()
        with patch("council_runtime.event_journal.os.fsync", side_effect=OSError):
            with self.assertRaises(JournalError) as error:
                journal.append("web", self.web)
        self.assertEqual(error.exception.code, "journal_io_error")

    def test_live_and_terminal_overlay_does_not_change_counts_or_double_evidence(self):
        self.writer().append("web", self.web)
        original = self.result()
        merged = merge_event_journals(self.root, original)
        self.assertEqual(original["stage1"], [])
        self.assertEqual(merged["counts"], original["counts"])
        self.assertEqual(merged["stage1"][0]["status"], "running")
        again = merge_event_journals(self.root, merged)
        self.assertEqual(len(again["stage1"][0]["tool_events"]), 1)
        merged["collection_status"] = "interrupted"
        merged["stage1"][0]["status"] = "interrupted"
        before = self.path.read_bytes()
        os.chmod(self.path.parent, 0o500)
        try:
            self.assertEqual(merge_event_journals(self.root, merged)["counts"], original["counts"])
            self.assertEqual(self.path.read_bytes(), before)
        finally:
            os.chmod(self.path.parent, 0o700)

    def test_final_web_output_uses_the_same_sanitation_for_deduplication(self):
        event = {**self.web, "action": {"type": "openPage", "url": "https://example.org/?q=one"}}
        self.writer().append("web", event)
        result = self.result()
        result["stage1"] = [{"participant_id": "seat-astra", "stage": 1, "status": "ok", "tool_events": [event]}]
        merged = merge_event_journals(self.root, result)
        self.assertEqual(len(merged["stage1"][0]["tool_events"]), 1)

    def test_killed_process_keeps_completed_web_and_read_events(self):
        script = """import os, signal, sys
from pathlib import Path
from council_runtime.event_journal import EventJournal
j = EventJournal(Path(sys.argv[1]), 4096, 'seat-astra', 1)
j.append('web', {'tool':'web_search','id':'web-1','status':'completed','query':'evidence'})
j.append('read', {'source_id':'source-1','status':'completed','start_line':1,'end_line':3})
os.kill(os.getpid(), signal.SIGKILL)
"""
        env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "scripts")}
        process = subprocess.run([sys.executable, "-B", "-c", script, str(self.path)], env=env, capture_output=True)
        self.assertLess(process.returncode, 0)
        events, issue = self.read()
        self.assertIsNone(issue)
        self.assertEqual([event["kind"] for event in events], ["web", "read"])

    def test_run_root_alias_is_resolved_but_journal_links_are_not(self):
        self.writer().append("web", self.web)
        alias = self.root.parent / (self.root.name + "-alias")
        alias.symlink_to(self.root, target_is_directory=True)
        try:
            merged = merge_event_journals(alias, self.result())
            self.assertEqual(merged["stage1"][0]["tool_events"], [self.web])
            self.assertNotIn("journal_issue", merged["stage1"][0])
            self.path.unlink()
            target = self.root / "external.jsonl"
            target.write_text("untrusted")
            self.path.symlink_to(target)
            merged = merge_event_journals(alias, self.result())
            self.assertEqual(merged["stage1"][0]["journal_issue"]["error_code"], "journal_corrupt")
        finally:
            alias.unlink()

    def test_missing_journals_through_root_alias_preserve_saved_records(self):
        alias = self.root.parent / (self.root.name + "-alias")
        alias.symlink_to(self.root, target_is_directory=True)
        self.addCleanup(alias.unlink)
        original = self.result()
        original["collection_status"] = "partial"
        original["counts"] = {"answers": 1, "valid_reviews": 0}
        original["stage1"] = [{"participant_id": "seat-astra", "stage": 1, "status": "ok",
                               "route": {"type": "codex_exec"}, "text": "Saved answer."}]
        self.assertEqual(merge_event_journals(alias, original), original)
        self.assertEqual(original["stage2"], [])

    def test_run_root_alias_does_not_follow_linked_stage_directory(self):
        self.writer().append("web", self.web)
        stage = self.path.parent
        target = stage.with_name("saved-stage")
        stage.rename(target)
        stage.symlink_to(target, target_is_directory=True)
        alias = self.root.parent / (self.root.name + "-alias")
        alias.symlink_to(self.root, target_is_directory=True)
        self.addCleanup(alias.unlink)
        original = self.result()
        merged = merge_event_journals(alias, original)
        row = merged["stage1"][0]
        self.assertEqual(row["journal_issue"]["error_code"], "journal_corrupt")
        self.assertNotIn("tool_events", row)
        self.assertEqual(merged["counts"], original["counts"])
        self.assertEqual(original["stage1"], [])
        self.assertEqual(read_event_journal(target / self.path.name, 4096, "seat-astra", 1)[0][0]["data"], self.web)

    def test_explicit_journal_participants_exclude_other_routes(self):
        self.writer().append("web", self.web)
        result = self.result()
        result["configured_participants"].append("seat-http")
        result["event_journal_participants"] = ["seat-astra"]
        other = self.path.with_name("seat-http.jsonl")
        other.write_text("corrupt")
        merged = merge_event_journals(self.root, result)
        self.assertEqual([row["participant_id"] for row in merged["stage1"]], ["seat-astra"])
        self.assertEqual(merged["stage2"], [])

    def test_participant_output_budget_controls_journal_recovery(self):
        writer = self.writer()
        for index in range(3):
            writer.append("web", {**self.web, "id": f"web-{index}"})
        self.assertGreater(self.path.stat().st_size, 512)
        result = self.result()
        result["event_journal_limit_bytes"] = 512
        result["event_journal_participant_limits"] = {"seat-astra": 4096}
        recovered = merge_event_journals(self.root, result)
        row = recovered["stage1"][0]
        self.assertEqual(row["journal_events"], 3)
        self.assertNotIn("journal_issue", row)
        result["event_journal_limit_bytes"] = 4096
        result["event_journal_participant_limits"]["seat-astra"] = 512
        row = merge_event_journals(self.root, result)["stage1"][0]
        self.assertLess(row["journal_events"], 3)
        self.assertEqual(row["journal_issue"]["error_code"], "journal_limit")
        result.pop("event_journal_participant_limits")
        self.assertEqual(merge_event_journals(self.root, result)["stage1"][0]["journal_events"], 3)

    def test_invalid_participant_journal_budgets_are_reported(self):
        for limits in ([], None, {"seat-astra": True}, {"seat-astra": 0}, {"seat-astra": 100_000_001}):
            result = self.result()
            result["event_journal_participant_limits"] = limits
            with self.subTest(limits=limits):
                self.assertIn("journal_error", merge_event_journals(self.root, result))

    def test_legacy_other_route_rows_do_not_receive_codex_evidence(self):
        self.writer().append("web", self.web)
        result = self.result()
        result["stage1"] = [{"participant_id": "seat-astra", "route": {"type": "opencode"}, "status": "ok"}]
        self.assertEqual(merge_event_journals(self.root, result), result)

    def test_old_artifacts_without_journals_remain_unchanged(self):
        original = self.result()
        original.pop("event_journal_limit_bytes")
        self.assertEqual(merge_event_journals(self.root, copy.deepcopy(original)), original)


if __name__ == "__main__":
    unittest.main()

"""Request history, right-censored durations, and local storage failures."""

import concurrent.futures
import copy
from contextlib import closing
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from council_runtime.latency import LatencyHistory, MAX_AGE_SECONDS, route_key


class LatencyTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="council-latency-")
        self.path = Path(self.temporary.name) / "state" / "latency.sqlite3"
        self.history = LatencyHistory(self.path)
        self.participant = {"type": "openai-compatible", "model": "test-model",
                            "base_url": "https://example.invalid/v1", "web_search": True,
                            "auth": {"env": "DO_NOT_STORE"}}

    def tearDown(self):
        self.temporary.cleanup()

    def test_opencode_provider_endpoint_separates_history_and_legacy_key_survives(self):
        participant = {"type": "opencode", "model": "venice/test", "command": ["/opt/bin/opencode"]}
        original = route_key(participant, mode="architecture", stage=1)
        participant["provider"] = {"id": "venice", "package": "@opencode/ai/providers/venice",
                                   "base_url": "https://API.VENICE.AI:443/api/v1/"}
        self.assertEqual(route_key(participant, mode="architecture", stage=1), original)
        for changes in ({"base_url": "https://other.invalid/v1"},
                        {"package": "@opencode/ai/providers/openai"}, {"id": "other"}):
            changed = copy.deepcopy(participant)
            changed["provider"].update(changes)
            with self.subTest(changes=changes):
                self.assertNotEqual(route_key(changed, mode="architecture", stage=1), original)

    def record(self, index, duration, outcome="completed", **changes):
        options = {"mode": "architecture", "stage": 1, "kind": "initial", "run_id": "run-1",
                   "request_id": str(index), "duration_seconds": duration, "outcome": outcome}
        options.update(changes)
        self.history.record(self.participant, **options)

    def estimate(self, **changes):
        options = {"mode": "architecture", "stage": 1}
        options.update(changes)
        return self.history.estimate(self.participant, **options)

    def test_absent_history_is_read_only_and_uses_state_home(self):
        self.assertEqual(self.estimate(), {"estimate_seconds": None, "samples": 0, "reason": "insufficient_history"})
        self.assertFalse(self.path.parent.exists())
        with patch.dict(os.environ, {"XDG_STATE_HOME": self.temporary.name}):
            self.assertEqual(LatencyHistory().path, Path(self.temporary.name) / "council" / "latency.sqlite3")

    def test_complete_sample_has_empirical_p95_and_private_files(self):
        for index in range(1, 31):
            self.record(index, index)
        self.assertEqual(self.estimate(), {"estimate_seconds": 29.0, "samples": 30, "reason": "ready"})
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.path.parent.stat().st_mode & 0o777, 0o700)
        self.assertNotIn(b"DO_NOT_STORE", self.path.read_bytes())
        self.assertNotIn(b"test-model", self.path.read_bytes())

    def test_insufficient_sample_does_not_choose_a_percentile(self):
        for index in range(29):
            self.record(index, 5)
        self.assertEqual(self.estimate()["reason"], "insufficient_history")

    def test_timeouts_are_lower_bounds_and_can_hide_the_percentile(self):
        for index in range(28):
            self.record(index, index + 1)
        self.record(28, 100, "timeout")
        self.record(29, 100, "timeout")
        self.assertEqual(self.estimate(), {"estimate_seconds": None, "samples": 30,
                                           "reason": "percentile_unavailable"})

    def test_completions_after_censoring_use_the_remaining_sample(self):
        # Ten timeouts leave the sample before twenty equal completions.
        for index in range(10):
            self.record(index, 10, "timeout")
        for index in range(10, 30):
            self.record(index, 20)
        self.assertEqual(self.estimate()["estimate_seconds"], 20)

    def test_equal_completion_and_timeout_times_process_completions_first(self):
        for index in range(28):
            self.record(index, 10)
        self.record(28, 10, "timeout")
        self.record(29, 20)
        self.assertEqual(self.estimate()["estimate_seconds"], 20)

    def test_all_timeout_history_has_no_identifiable_percentile(self):
        for index in range(30):
            self.record(index, 600, "timeout")
        self.assertIsNone(self.estimate()["estimate_seconds"])

    def test_execution_groups_are_separate_and_auth_does_not_change_group(self):
        original = route_key(self.participant, mode="architecture", stage=1)
        cases = [{"model": "different"}, {"reasoning_effort": "high"}, {"web_search": False},
                 {"base_url": "https://other.invalid/v1"}, {"type": "other-adapter"}]
        for changes in cases:
            with self.subTest(changes=changes):
                self.assertNotEqual(original, route_key({**self.participant, **changes}, mode="architecture", stage=1))
        for options in [{"mode": "review", "stage": 1}, {"mode": "architecture", "stage": 2},
                        {"mode": "architecture", "stage": 1, "kind": "format_repair"}]:
            self.assertNotEqual(original, route_key(self.participant, **options))
        renamed = copy.deepcopy(self.participant)
        renamed.update(id="new-seat", auth={"env": "NEW_SECRET"}, timeout_seconds=1200)
        self.assertEqual(original, route_key(renamed, mode="architecture", stage=1))
        normalized = {**self.participant, "base_url": "https://EXAMPLE.invalid:443/v1/"}
        self.assertEqual(original, route_key(normalized, mode="architecture", stage=1))

    def test_record_is_idempotent_and_reads_do_not_change_history(self):
        self.record(1, 5)
        self.record(1, 10)
        before = self.path.read_bytes()
        self.assertEqual(self.estimate()["samples"], 1)
        self.assertEqual(self.path.read_bytes(), before)
        with closing(sqlite3.connect(self.path)) as connection, connection:
            self.assertEqual(connection.execute("SELECT duration_seconds FROM observations").fetchone()[0], 5)

    def test_retention_uses_latest_200_and_excludes_old_observations(self):
        for index in range(205):
            self.record(index, index + 1)
        self.assertEqual(self.estimate()["samples"], 200)
        self.assertEqual(self.estimate()["estimate_seconds"], 195)
        with patch("council_runtime.latency.time.time", return_value=MAX_AGE_SECONDS + 100):
            with closing(sqlite3.connect(self.path)) as connection, connection:
                connection.execute("UPDATE observations SET recorded_at = 0")
            self.assertEqual(self.estimate()["samples"], 0)
            self.record(300, 20)
        with closing(sqlite3.connect(self.path)) as connection, connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM observations").fetchone()[0], 1)

    def test_parallel_writers_keep_all_unique_requests(self):
        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
            list(pool.map(lambda index: self.record(index, index + 1), range(60)))
        self.assertEqual(self.estimate()["samples"], 60)

    def test_invalid_inputs_and_storage_failures_are_reported(self):
        for value in [True, -1, float("nan"), float("inf")]:
            with self.subTest(duration=value), self.assertRaises(ValueError):
                self.record(1, value)
        with self.assertRaises(ValueError):
            self.record(1, 10, "cancelled")
        self.path.parent.mkdir()
        self.path.write_bytes(b"not a database")
        self.path.chmod(0o600)
        with self.assertRaises(sqlite3.DatabaseError):
            self.estimate()
        self.path.unlink()
        self.path.symlink_to(Path(self.temporary.name) / "missing")
        with self.assertRaises(OSError):
            self.estimate()
        with self.assertRaises(OSError):
            self.record(1, 10)


if __name__ == "__main__":
    unittest.main()

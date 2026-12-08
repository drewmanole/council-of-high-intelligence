"""Request budgets, live increases, and offline CLI collection checks."""

import concurrent.futures
import copy
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from council_runtime.common import PreparedCommand, ProcessResult, RouteError, run_process
from council_runtime.config import validate_config
from council_runtime.jobs import read_status, request_stop
from council_runtime.preflight import preflight
from council_runtime.runner import _execute_review_repair
from council_runtime.timeouts import (TimeoutController, extend_timeout, resolve_timeout,
                                      resolved_participants, timeout_status, validate_timeout)
from test_jobs import held_api

ROOT = Path(__file__).resolve().parents[1]


def config():
    return {"schema_version": 1, "participants": [
        {"id": "seat-alpha", "type": "openai-compatible", "model": "alpha",
         "base_url": "https://example.invalid/v1", "auth": {"mode": "env", "env": "FIXTURE_KEY"}},
        {"id": "seat-beta", "type": "openai-compatible", "model": "beta",
         "base_url": "https://example.invalid/v1", "auth": {"mode": "env", "env": "FIXTURE_KEY"}},
    ]}


class TimeoutTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.output = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def policy(self, seconds=0.4):
        return dict(config(), timeout_seconds=seconds)

    def test_defaults_priority_and_validation_preserve_source_config(self):
        c = config()
        self.assertEqual(resolve_timeout(c, c["participants"][0]), (600, "default"))
        c["timeout_seconds"] = 600
        c["participants"][0]["timeout_seconds"] = 900
        baseline = copy.deepcopy(c)
        validate_config(c)
        self.assertEqual(resolve_timeout(c, c["participants"][0]), (900, "participant"))
        self.assertEqual(resolve_timeout(c, c["participants"][1]), (600, "config"))
        self.assertEqual(resolve_timeout(c, c["participants"][0], 1200), (1200, "launch"))
        self.assertEqual([p["timeout_seconds"] for p in resolved_participants(c, 1200)], [1200, 1200])
        self.assertEqual(c, baseline)
        for value in [True, "300", None, 0, -1, 0.049, 3601, float("nan"), float("inf")]:
            with self.subTest(value=value), self.assertRaises(RouteError):
                validate_config(dict(c, timeout_seconds=value))
        self.assertEqual(validate_timeout(0.05), 0.05)
        self.assertEqual(validate_timeout(3600), 3600)

    def test_preflight_uses_launch_limit_without_executing_requests(self):
        c = dict(config(), timeout_seconds=600)
        with patch("council_runtime.preflight._check", side_effect=lambda p, *args: {
                "status": "ready", "observed_timeout": p["timeout_seconds"]}):
            result = preflight(validate_config(c), {}, timeout_override=900)
        self.assertEqual(result["provider_calls"], 0)
        for row in result["participants"]:
            self.assertEqual(row["observed_timeout"], 900)
            self.assertEqual(row["timeout_source"], "launch")

    def test_set_add_and_later_rounds_keep_individual_limits(self):
        c = self.policy(2)
        c["participants"][0]["timeout_seconds"] = 3
        with TimeoutController(self.output, c) as controller:
            with controller.request("seat-alpha", 1) as budget:
                receipt = extend_timeout(self.output, add_seconds=1)
                self.assertEqual(receipt["participants"]["seat-alpha"]["timeout_seconds"], 4)
                self.assertEqual(receipt["participants"]["seat-beta"]["timeout_seconds"], 3)
                self.assertGreater(budget.remaining(), 3)
                extend_timeout(self.output, timeout_seconds=5)
            with controller.request("seat-beta", 2) as later:
                self.assertGreater(later.remaining(), 4)
            self.assertEqual(extend_timeout(self.output, timeout_seconds=5)["revision"], 2)
            state = timeout_status(self.output)
            self.assertEqual(len(state["history"]), 2)
            self.assertTrue(all(p["source"] == "runtime" for p in state["participants"].values()))
        self.assertFalse(timeout_status(self.output)["owner_alive"])
        with self.assertRaisesRegex(RouteError, "not active"):
            extend_timeout(self.output, add_seconds=1)

    def test_invalid_changes_and_credential_limit_are_atomic(self):
        with TimeoutController(self.output, self.policy(2)) as controller:
            with controller.request("seat-alpha", 1, time.time() + 64):
                before = (self.output / "timeouts.json").read_bytes()
                for kwargs in [{}, {"timeout_seconds": 3, "add_seconds": 1},
                               {"timeout_seconds": 1}, {"timeout_seconds": 3601},
                               {"add_seconds": 0}, {"add_seconds": -1},
                               {"add_seconds": float("nan")}, {"add_seconds": True},
                               {"timeout_seconds": 10}]:
                    with self.subTest(kwargs=kwargs), self.assertRaises(RouteError):
                        extend_timeout(self.output, **kwargs)
                    self.assertEqual((self.output / "timeouts.json").read_bytes(), before)

    def test_concurrent_additions_are_not_lost(self):
        with TimeoutController(self.output, self.policy(2)):
            with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
                receipts = list(pool.map(lambda _: extend_timeout(self.output, add_seconds=1), range(4)))
            self.assertEqual(sorted(r["revision"] for r in receipts), [1, 2, 3, 4])
            self.assertEqual(timeout_status(self.output)["participants"]["seat-alpha"]["timeout_seconds"], 6)

    def test_expiry_and_extension_have_one_serial_order(self):
        with TimeoutController(self.output, self.policy(0.05)) as controller:
            with controller.request("seat-alpha", 1) as budget:
                time.sleep(0.07)
                barrier = threading.Barrier(2)

                def race(operation):
                    barrier.wait(2)
                    return operation()

                with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                    expiry = pool.submit(race, budget.remaining)
                    change = pool.submit(race, lambda: extend_timeout(self.output, add_seconds=1))
                    remaining = expiry.result(timeout=2)
                    change.result(timeout=2)
                row = next(iter(timeout_status(self.output)["requests"].values()))
                if remaining <= 0:
                    self.assertEqual(row["status"], "timeout")
                    self.assertEqual(budget.remaining(), 0)
                else:
                    self.assertEqual(row["status"], "running")
                    self.assertGreater(budget.remaining(), 0.8)

    def test_format_repair_uses_the_increased_budget_and_same_credential(self):
        c = self.policy(2)
        labels = ["Response A", "Response B"]
        text = json.dumps({"ranked_critiques": [{"label": label, "assessment": "Check this result."}
                                               for label in labels], "disagreements": []})
        response = json.dumps({"model": "alpha", "choices": [{"finish_reason": "stop", "message": {"content": text}}]})
        original = PreparedCommand(["unused"], {}, self.output, secrets=["fixture-key"])

        def process(*args, **kwargs):
            self.assertEqual(kwargs["timeout"], 5)
            self.assertGreater(kwargs["time_budget"].remaining(), 4)
            return ProcessResult(response, "", 0, "ok", 0.01)

        with TimeoutController(self.output, c) as controller:
            extend_timeout(self.output, timeout_seconds=5)
            with patch("council_runtime.runner.run_process", side_effect=process):
                repaired = _execute_review_repair(c["participants"][0], original, "Repair the ballot.",
                                                 self.output / "temp", self.output / "snapshot",
                                                 {"FIXTURE_KEY": "fixture-key"}, {"max_output_bytes": 10000},
                                                 labels, None, None, controller)
            self.assertEqual(repaired["status"], "ok", repaired)
            row = next(iter(timeout_status(self.output)["requests"].values()))
            self.assertEqual(row["stage"], 2)
            self.assertEqual(row["timeout_seconds"], 5)

    def test_unknown_owner_and_damaged_state_do_not_acknowledge_an_increase(self):
        with TimeoutController(self.output, self.policy(2)):
            before = (self.output / "timeouts.json").read_bytes()
            with patch("council_runtime.timeouts._owner_alive", side_effect=OSError("Fixture lock error")):
                with self.assertRaises(OSError):
                    extend_timeout(self.output, add_seconds=1)
            self.assertEqual((self.output / "timeouts.json").read_bytes(), before)
            try:
                (self.output / "timeouts.json").write_text('{"schema_version": 1, "run_id": "fixture"}')
                with self.assertRaises(RouteError):
                    extend_timeout(self.output, add_seconds=1)
            finally:
                (self.output / "timeouts.json").write_bytes(before)

    def test_expiry_is_claimed_once_and_cannot_be_revived(self):
        with TimeoutController(self.output, self.policy(0.05)) as controller:
            with controller.request("seat-alpha", 1) as budget:
                time.sleep(0.07)
                self.assertLessEqual(budget.remaining(), 0)
                extend_timeout(self.output, add_seconds=1)
                self.assertEqual(budget.remaining(), 0)
                state = timeout_status(self.output)
                self.assertEqual(next(iter(state["requests"].values()))["status"], "timeout")
            with controller.request("seat-beta", 2) as later:
                self.assertGreater(later.remaining(), 0.8)

    def test_write_failure_does_not_acknowledge_or_change_limits(self):
        with TimeoutController(self.output, self.policy(2)):
            before = (self.output / "timeouts.json").read_bytes()
            with patch("council_runtime.timeouts.write_private", side_effect=OSError("Fixture write failure")):
                with self.assertRaises(OSError):
                    extend_timeout(self.output, add_seconds=1)
            self.assertEqual((self.output / "timeouts.json").read_bytes(), before)

    def test_cancel_terminal_and_old_runs_cannot_be_extended(self):
        with TimeoutController(self.output, self.policy(2)) as controller:
            (self.output / "cancel.json").write_text(json.dumps({"run_id": controller.run_id}))
            with self.assertRaisesRegex(RouteError, "cancellation"):
                extend_timeout(self.output, add_seconds=1)
            (self.output / "cancel.json").unlink()
            (self.output / "run.json").write_text(json.dumps({"pipeline_status": "awaiting_chairman"}))
            with self.assertRaisesRegex(RouteError, "finished"):
                extend_timeout(self.output, add_seconds=1)
        with tempfile.TemporaryDirectory() as old:
            with self.assertRaisesRegex(RouteError, "may not support"):
                extend_timeout(Path(old), add_seconds=1)

    def process(self, code, budget, cancelled=None):
        return run_process([sys.executable, "-c", code], cwd=self.output, env={"PATH": os.defpath},
                           timeout=0.1, time_budget=budget, cancel_event=cancelled)

    def test_process_survives_initial_limit_after_an_increase(self):
        with TimeoutController(self.output, self.policy(0.4)) as controller:
            with controller.request("seat-alpha", 1) as budget:
                timer = threading.Timer(0.15, lambda: extend_timeout(self.output, timeout_seconds=1.2))
                timer.start()
                try:
                    result = self.process("import time; time.sleep(0.65); print('done')", budget)
                finally:
                    timer.join()
            self.assertEqual(result.status, "ok")
            self.assertEqual(result.stdout.strip(), "done")

    def test_closed_pipes_still_observe_the_extended_deadline(self):
        with TimeoutController(self.output, self.policy(0.25)) as controller:
            with controller.request("seat-alpha", 1) as budget:
                timer = threading.Timer(0.1, lambda: extend_timeout(self.output, timeout_seconds=0.6))
                timer.start()
                try:
                    result = self.process("import os,time; os.close(1); os.close(2); time.sleep(5)", budget)
                finally:
                    timer.join()
            self.assertEqual(result.status, "timeout")
            self.assertGreaterEqual(result.duration_seconds, 0.5)
            self.assertLess(result.duration_seconds, 2)

    def test_cancellation_still_stops_an_extended_request(self):
        cancelled = threading.Event()
        with TimeoutController(self.output, self.policy(2)) as controller:
            with controller.request("seat-alpha", 1) as budget:
                extend_timeout(self.output, add_seconds=1)
                timer = threading.Timer(0.1, cancelled.set)
                timer.start()
                try:
                    result = self.process("import time; time.sleep(5)", budget, cancelled)
                finally:
                    timer.join()
            self.assertEqual(result.status, "interrupted")


class TimeoutCliTests(unittest.TestCase):
    def wait_for(self, check, timeout=5):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if check():
                return
            time.sleep(0.02)
        self.fail("The fixture condition did not become true.")

    def test_foreground_and_detached_increases_preserve_one_http_request_per_round(self):
        for mode in ("run", "start"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as temporary, held_api() as server:
                root = Path(temporary)
                c = config()
                c["timeout_seconds"] = 20
                for participant in c["participants"]:
                    participant.update(base_url=f"http://127.0.0.1:{server.server_port}/v1", allow_http_loopback=True,
                                       timeout_seconds=30)
                config_path, question, output = root / "config.json", root / "question.txt", root / "run"
                config_path.write_text(json.dumps(c))
                question.write_text("Compare the supplied alternatives.")
                baseline = config_path.read_bytes()
                command = [sys.executable, str(ROOT / "scripts/council.py"), mode,
                           "--config", str(config_path), "--question-file", str(question),
                           "--mode", "architecture", "--output", str(output), "--timeout-seconds", "1"]
                proc = subprocess.Popen(command, env={**os.environ, "FIXTURE_KEY": "fixture-key"},
                                        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                try:
                    self.wait_for(lambda: len(server.requests) == 2)
                    status = read_status(output)
                    self.assertTrue(status["timeouts"]["owner_alive"])
                    self.assertEqual(status["timeouts"]["participants"]["seat-alpha"]["source"], "launch")
                    changed = subprocess.run([sys.executable, str(ROOT / "scripts/council.py"), "extend",
                                              "--run-dir", str(output), "--timeout-seconds", "3"],
                                             capture_output=True, text=True, timeout=3)
                    self.assertEqual(changed.returncode, 0, changed.stderr)
                    time.sleep(1.1)
                    server.gates[1].set()
                    self.wait_for(lambda: len(server.requests) == 4)
                    rows = list(read_status(output)["timeouts"]["requests"].values())
                    self.assertEqual(len([r for r in rows if r["stage"] == 2 and r["timeout_seconds"] == 3]), 2)
                    extend_timeout(output, add_seconds=0.1)
                    server.gates[2].set()
                    self.wait_for(lambda: (not read_status(output)["timeouts"]["owner_alive"]))
                    stdout, stderr = proc.communicate(timeout=4)
                    self.assertEqual(proc.returncode, 0, stderr)
                    saved = json.loads((output / "run.json").read_text())
                    self.assertEqual(saved["counts"]["answers"], 2)
                    self.assertEqual(saved["counts"]["valid_reviews"], 2)
                    self.assertEqual(len(saved["timeouts"]["history"]), 2)
                    self.assertFalse(saved["timeouts"]["active"])
                    self.assertEqual(config_path.read_bytes(), baseline)
                    self.assertEqual(len(server.requests), 4)
                finally:
                    for gate in server.gates.values():
                        gate.set()
                    if mode == "start" and (output / "job.json").exists():
                        request_stop(output)
                    if proc.poll() is None:
                        proc.terminate()
                    proc.communicate(timeout=5)


if __name__ == "__main__":
    unittest.main()

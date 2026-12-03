"""Offline process lifetime tests. These do not attest Codex Desktop behavior."""

import contextlib
import http.server
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from council_runtime.common import RouteError, run_process
from council_runtime.config import load_config
from council_runtime.jobs import read_results, read_status, start_job

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/council.py"
FIXTURE = ROOT / "tests/fixtures/fake_cli.py"


class HeldAPI(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        prompt = body["messages"][0]["content"]
        stage = 2 if prompt.startswith("Council stage 2:") else 1
        request = {"body": body, "stage": stage, "started": time.time()}
        self.server.requests.append(request)
        self.server.entered[stage].set()
        self.server.gates[stage].wait(10)
        if stage == 1:
            text = "Independent API answer. Verify src/service.py:2."
        else:
            data = prompt.split("Anonymous answers (JSON data):\n", 1)[1]
            ballot, _ = json.JSONDecoder().raw_decode(data)
            labels = [answer["label"] for answer in ballot]
            text = json.dumps({"ranking": labels,
                               "critiques": [{"label": label, "assessment": "Check the supplied code."} for label in labels],
                               "disagreements": []})
        result = {"model": body["model"], "choices": [{"finish_reason": "stop", "message": {"content": text}}]}
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        with contextlib.suppress(BrokenPipeError, ConnectionResetError):
            self.wfile.write(json.dumps(result).encode())
        request["finished"] = time.time()


@contextlib.contextmanager
def held_api():
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), HeldAPI)
    server.requests = []
    server.gates = {stage: threading.Event() for stage in (1, 2)}
    server.entered = {stage: threading.Event() for stage in (1, 2)}
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        for gate in server.gates.values():
            gate.set()
        server.shutdown()
        server.server_close()
        thread.join()


@unittest.skipUnless(os.name == "posix", "The detached worker uses POSIX sessions and advisory locks")
class JobTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="council-jobs-test-")
        self.root = Path(self.temporary.name)
        self.output = self.root / "run"
        self.repo = self.root / "repo"
        (self.repo / "src").mkdir(parents=True)
        (self.repo / "src/service.py").write_text("def service():\n    return 1\n")
        for command in (["git", "init", "-q"], ["git", "add", "."],
                        ["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "Fixture"]):
            subprocess.run(command, cwd=self.repo, check=True, capture_output=True)
        self.question = self.root / "question.txt"
        self.question.write_text("Review the change and preserve each independent answer.")
        self.env = {**os.environ, "HOME": str(self.root),
                    "VENICE_FIXTURE_KEY": "fake-venice-private-value", "GOOGLE_FIXTURE_KEY": "fake-google-private-value",
                    "HTTP_FIXTURE_KEY": "fake-http-private-value", "UNSELECTED_API_KEY": "must-not-reach-worker",
                    "NODE_OPTIONS": "--require /not/a/module"}
        self.log = self.root / "logs"

    def tearDown(self):
        job_path = self.output / "job.json"
        if job_path.exists():
            status = read_status(self.output)
            if status["worker_alive"]:
                pid = json.loads(job_path.read_text()).get("pid")
                if pid:
                    with contextlib.suppress(ProcessLookupError):
                        os.kill(pid, signal.SIGTERM)
                    self.wait_until(lambda: not read_status(self.output)["worker_alive"], timeout=8)
        self.temporary.cleanup()

    def wait_until(self, check, timeout=6):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            value = check()
            if value:
                return value
            time.sleep(0.02)
        self.fail("Timed out waiting for the test worker")

    def config(self, server, behavior="ok"):
        config = {"schema_version": 1, "participants": [
            {"id": "seat-venice", "type": "opencode", "version": "2.4.4", "model": "venice/kimi-k3-1-pro",
             "command": [sys.executable, str(FIXTURE), "opencode", str(self.log), behavior],
             "auth": {"mode": "env", "env": "VENICE_FIXTURE_KEY"}, "timeout_seconds": 5},
            {"id": "seat-google", "type": "gemini", "version": "0.72.0", "model": "gemini-3.8-flash",
             "command": [sys.executable, str(FIXTURE), "gemini", str(self.log), "ok"],
             "auth": {"mode": "api_key", "env": "GOOGLE_FIXTURE_KEY"}, "timeout_seconds": 5},
            {"id": "seat-api", "type": "openai-compatible", "base_url": f"http://127.0.0.1:{server.server_port}/v1",
             "allow_http_loopback": True, "model": "fixture/context-model",
             "auth": {"mode": "env", "env": "HTTP_FIXTURE_KEY"}, "timeout_seconds": 5},
        ]}
        path = self.root / "config-input.json"
        path.write_text(json.dumps(config))
        return path

    def cli(self, *args):
        completed = subprocess.run([sys.executable, str(SCRIPT), *map(str, args)],
                                   cwd=self.root, env=self.env, capture_output=True, text=True, timeout=7)
        self.assertEqual(completed.returncode, 0, completed.stderr + completed.stdout)
        return json.loads(completed.stdout)

    def start(self, config):
        return self.cli("start", "--config", config, "--mode", "review", "--repo", self.repo,
                        "--question-file", self.question, "--output", self.output)

    def finish(self, server):
        for gate in server.gates.values():
            gate.set()
        self.wait_until(lambda: not read_status(self.output)["worker_alive"])
        return self.cli("results", "--run-dir", self.output)

    def test_start_returns_before_providers_and_survives_launcher_exit(self):
        with held_api() as server:
            config = self.config(server)
            receipt = self.start(config)
            self.assertTrue(receipt["launch_acknowledged"])
            self.assertTrue(receipt["worker_alive"])
            self.assertEqual(receipt["start_exit_code"], 0)
            self.assertFalse(server.gates[1].is_set(), "The launcher must return before the held provider completes")
            self.assertTrue(server.entered[1].wait(3))
            job = json.loads((self.output / "job.json").read_text())
            self.assertEqual(os.getsid(job["pid"]), job["pid"], "The worker owns a new POSIX session")
            # The launch process has exited. Read status in a new process.
            self.wait_until(lambda: read_status(self.output)["counts"]["answers"] == 2)
            status = self.cli("status", "--run-dir", self.output)
            self.assertEqual(status["job_status"], "running")
            self.assertEqual(status["counts"]["answers"], 2)
            self.assertEqual(status["counts"]["valid_reviews"], 0)
            # Frozen route configuration and question no longer depend on caller files.
            config.write_text("not the selected configuration")
            self.question.unlink()
            result = self.finish(server)
            self.assertEqual(result["status"], "complete")
            self.assertEqual(result["pipeline_status"], "awaiting_chairman")
            self.assertEqual(result["counts"], {"configured": 3, "answers": 3, "valid_reviews": 3})
            self.assertEqual(len(server.requests), 2)
            for model in ("opencode", "gemini"):
                row = json.loads((self.log / f"{model}-2.json").read_text())
                self.assertFalse(row["unselected_key_present"])
                self.assertFalse(row["node_options_present"])
                self.assertNotIn("src/service.py", row["files"])
                for identity in ("seat-venice", "seat-google", "seat-api", "venice/kimi-k3-1-pro", "gemini-3.8-flash"):
                    self.assertNotIn(identity, row["prompt"])
            for request in server.requests:
                self.assertNotIn("tools", request["body"])
            texts = "\n".join(path.read_text() for path in self.output.rglob("*") if path.is_file())
            for key in ("VENICE_FIXTURE_KEY", "GOOGLE_FIXTURE_KEY", "HTTP_FIXTURE_KEY", "UNSELECTED_API_KEY"):
                self.assertNotIn(self.env[key], texts)
            self.assertEqual(self.output.stat().st_mode & 0o777, 0o700)
            self.assertTrue(all(path.stat().st_mode & 0o777 == 0o600 for path in self.output.iterdir() if path.is_file()))

    def test_one_provider_fails_and_two_ballots_survive_finalization(self):
        with held_api() as server:
            self.start(self.config(server, "fail"))
            result = self.finish(server)
            self.assertEqual(result["status"], "partial")
            self.assertEqual(result["counts"], {"configured": 3, "answers": 2, "valid_reviews": 2})
            self.assertTrue(all(row["ballots"] == 2 for row in result["ranking"]))
            self.assertFalse((self.log / "opencode-2.json").exists())
            self.assertIn("[REDACTED]", (self.output / "run.json").read_text())
            final = self.root / "final.md"
            final.write_text("The preserved evidence was checked against the source.")
            verification = self.root / "verification.json"
            verification.write_text("[]")
            self.cli("finalize", "--run-dir", self.output, "--synthesis-file", final, "--verification-file", verification)
            status = self.cli("status", "--run-dir", self.output)
            self.assertEqual(status["pipeline_status"], "complete_with_partial_evidence")
            self.assertEqual(status["chairman"], "complete")
            self.assertEqual(len(server.requests), 2)

    def test_relative_cli_executable_uses_the_original_launch_directory(self):
        with held_api() as server:
            config_path = self.config(server)
            config = json.loads(config_path.read_text())
            (self.root / "bin").mkdir()
            (self.root / "bin/provider-python").symlink_to(sys.executable)
            config["participants"][0]["command"][0] = "./bin/provider-python"
            config_path.write_text(json.dumps(config))
            self.start(config_path)
            result = self.finish(server)
            self.assertEqual(result["status"], "complete")
            self.assertEqual(result["stage1"][0]["status"], "ok")
            row = json.loads((self.log / "opencode-1.json").read_text())
            self.assertNotEqual(Path(row["cwd"]), self.root)

    def test_abrupt_worker_loss_preserves_completed_answers_and_never_retries(self):
        with held_api() as server:
            self.start(self.config(server))
            self.wait_until(lambda: (read_status(self.output).get("counts") or {}).get("answers") == 2)
            pid = json.loads((self.output / "job.json").read_text())["pid"]
            os.kill(pid, signal.SIGKILL)
            self.wait_until(lambda: not read_status(self.output)["worker_alive"])
            status = self.cli("status", "--run-dir", self.output)
            result = self.cli("results", "--run-dir", self.output)
            self.assertEqual(status["job_status"], "interrupted")
            self.assertEqual(status["chairman"], "awaiting_codex")
            self.assertEqual(result["collection_status"], "interrupted")
            self.assertEqual(result["counts"]["answers"], 2)
            self.assertEqual(result["ranking"], [])
            self.assertEqual(result["stage1_missing"], ["seat-api"])
            self.cli("status", "--run-dir", self.output)
            self.assertEqual(len(server.requests), 1)
            # A hard kill cannot promise cancellation at the provider. Release
            # this fixture request and wait for its bounded local client to exit.
            server.gates[1].set()

    def test_sigterm_preserves_anonymous_ballots_and_two_ballot_minimum(self):
        with held_api() as server:
            self.start(self.config(server))
            server.gates[1].set()
            self.assertTrue(server.entered[2].wait(4))
            self.wait_until(lambda: (read_status(self.output).get("counts") or {}).get("valid_reviews") == 2)
            saved = json.loads((self.output / "run.json").read_text())
            self.assertEqual(len(saved["label_map"]), 3)
            self.assertTrue(all(row["ballots"] == 2 for row in saved["ranking"]))
            pid = json.loads((self.output / "job.json").read_text())["pid"]
            os.kill(pid, signal.SIGTERM)
            self.wait_until(lambda: not read_status(self.output)["worker_alive"])
            result = self.cli("results", "--run-dir", self.output)
            self.assertEqual(result["collection_status"], "interrupted")
            self.assertEqual(result["counts"]["valid_reviews"], 2)
            self.assertEqual(result["label_map"], saved["label_map"])
            self.assertEqual(result["stage2"][-1]["status"], "interrupted")
            self.assertEqual(len(server.requests), 2)

    def test_one_saved_ballot_never_produces_a_ranking_after_loss(self):
        with held_api() as server:
            self.start(self.config(server, "invalid_review"))
            server.gates[1].set()
            self.assertTrue(server.entered[2].wait(4))
            self.wait_until(lambda: (read_status(self.output).get("counts") or {}).get("valid_reviews") == 1)
            pid = json.loads((self.output / "job.json").read_text())["pid"]
            os.kill(pid, signal.SIGTERM)
            self.wait_until(lambda: not read_status(self.output)["worker_alive"])
            result = read_results(self.output)
            self.assertEqual(result["counts"]["valid_reviews"], 1)
            self.assertEqual(result["ranking"], [])
            self.assertEqual(result["collection_status"], "interrupted")

    def test_spawn_failure_returns_failed_receipt_without_provider_calls(self):
        with held_api() as server:
            config = load_config(self.config(server))
            with patch("council_runtime.jobs.subprocess.Popen", side_effect=OSError("private-token-do-not-log")):
                receipt = start_job(config, question="Review.", mode="architecture", repo=None,
                                    materials=[], diff_ref=None, include=[], output=self.output, source_env=self.env)
            self.assertEqual(receipt["start_exit_code"], 1)
            self.assertEqual(receipt["job_status"], "failed")
            self.assertFalse(receipt["worker_alive"])
            self.assertEqual(server.requests, [])
            self.assertNotIn("private-token-do-not-log", (self.output / "job.json").read_text())

    def test_unconfirmed_start_is_bounded_and_lock_ownership_does_not_use_pid(self):
        with held_api() as server:
            config = load_config(self.config(server))
            actual_popen = subprocess.Popen
            children = []

            def hold_lock(_argv, **kwargs):
                child = actual_popen([sys.executable, "-c", "import time; time.sleep(10)"], **kwargs)
                children.append(child)
                return child

            try:
                with patch("council_runtime.jobs.subprocess.Popen", side_effect=hold_lock):
                    started = time.monotonic()
                    receipt = start_job(config, question="Review.", mode="architecture", repo=None,
                                        materials=[], diff_ref=None, include=[], output=self.output,
                                        source_env=self.env, startup_timeout=0.1)
                self.assertLess(time.monotonic() - started, 2)
                self.assertEqual(receipt["start_exit_code"], 2)
                self.assertEqual(receipt["job_status"], "starting")
                self.assertFalse(receipt["launch_acknowledged"])
                self.assertTrue(receipt["worker_alive"])
                # A reused PID must not make a lost worker look alive.
                job = json.loads((self.output / "job.json").read_text())
                job["pid"] = os.getpid()
                (self.output / "job.json").write_text(json.dumps(job))
                children[0].kill()
                children[0].wait(timeout=2)
                status = read_status(self.output)
                self.assertEqual(status["job_status"], "interrupted")
                self.assertFalse(status["worker_alive"])
                self.assertEqual(server.requests, [])
            finally:
                for child in children:
                    if child.poll() is None:
                        child.kill()
                        child.wait(timeout=2)

    def test_launch_directory_cannot_be_reused(self):
        with held_api() as server:
            config = self.config(server)
            self.start(config)
            completed = subprocess.run([sys.executable, str(SCRIPT), "start", "--config", str(config),
                                        "--mode", "architecture", "--question-file", str(self.question),
                                        "--output", str(self.output)], env=self.env, capture_output=True, timeout=4)
            self.assertEqual(completed.returncode, 1)
            self.finish(server)
            self.assertEqual(len(server.requests), 2)

    def test_status_reads_legacy_synchronous_artifacts_without_claiming_liveness(self):
        self.output.mkdir()
        result = {"status": "complete", "pipeline_status": "awaiting_chairman",
                  "chairman": {"status": "awaiting_codex"}, "counts": {"answers": 2, "valid_reviews": 2}}
        (self.output / "run.json").write_text(json.dumps(result))
        status = self.cli("status", "--run-dir", self.output)
        self.assertEqual(status["job_status"], "untracked")
        self.assertIsNone(status["worker_alive"])
        self.assertEqual(read_results(self.output), result)

    def test_cancellation_stops_child_after_it_closes_output_pipes(self):
        cancelled = threading.Event()
        timer = threading.Timer(0.2, cancelled.set)
        timer.start()
        try:
            result = run_process([sys.executable, "-c", "import os,time;os.close(1);os.close(2);time.sleep(20)"],
                                 cwd=self.root, env={"PATH": os.defpath}, timeout=10, cancel_event=cancelled)
        finally:
            timer.cancel()
            timer.join()
        self.assertEqual(result.status, "interrupted")
        self.assertLess(result.duration_seconds, 2)
        self.assertIsNone(result.cleanup_error)


if __name__ == "__main__":
    unittest.main()

"""Full offline CLI/API orchestration; fake credentials and temporary Git repos."""

import contextlib
import http.server
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from council_runtime import antigravity, antigravity_profile
from council_runtime.common import PreparedCommand, ProcessResult, RouteError, fcntl, state_lock, write_private
from council_runtime.config import load_config
from council_runtime.event_journal import EventJournal
from council_runtime.jobs import read_status
from council_runtime.protocol import review_prompt, stage1_prompt
from council_runtime.runner import _invoke, finalize, interrupt_result, run_council
from synthesis_fixtures import gate_inputs
from fixtures.council_bootstrap import fixture_compatibility, fixture_guard

FIXTURE = Path(__file__).parent / "fixtures" / "fake_cli.py"
QUESTION = "Review the change and check important minority findings."


class APIFixture(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        request = {"body": body, "path": self.path, "started": time.time(),
                   "authorization": self.headers["Authorization"]}
        self.server.requests.append(request)
        time.sleep(0.12)
        prompt = body["messages"][0]["content"]
        if prompt.startswith("Council stage 2:"):
            ballot, _ = json.JSONDecoder().raw_decode(prompt.split("Anonymous answers (JSON data):\n")[1])
            labels = [x["label"] for x in ballot]
            text = json.dumps({"ranked_critiques": [{"label": x, "assessment": "Plausible. Check the evidence."}
                                                   for x in labels], "disagreements": []})
            if self.server.behavior == "invalid_review_encoding":
                text = text.replace("Plausible. Check the evidence.", r"\ud800")
        else:
            text = "Finding: inspect src/service.py:2. I have only the supplied materials."
            if self.server.behavior == "invalid_answer_encoding":
                text = "\ud800"
        response = {"model": body["model"], "choices": [{"finish_reason": "stop", "message": {"content": text}}]}
        if self.server.behavior == "mismatch":
            response["model"] = "different-paid-model"
        if self.server.behavior == "tool_call":
            response["choices"][0]["message"]["tool_calls"] = [{"id": "forbidden"}]
        if self.server.behavior == "redirect":
            self.send_response(307)
            self.send_header("Location", "/other-billing-route")
            self.end_headers()
        else:
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(response).encode())
        request["finished"] = time.time()


@contextlib.contextmanager
def api_fixture(behavior="ok"):
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), APIFixture)
    server.requests, server.behavior = [], behavior
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


class RunnerTests(unittest.TestCase):
    def setUp(self):
        for name, substitute in (("ensure", fixture_compatibility), ("execution_guard", fixture_guard)):
            compatibility = patch(f"council_runtime.compatibility.{name}", side_effect=substitute)
            compatibility.start()
            self.addCleanup(compatibility.stop)
        self.temp = tempfile.TemporaryDirectory(prefix="council-test-")
        self.root = Path(self.temp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        (self.repo / "src").mkdir()
        (self.repo / "src/service.py").write_text("def service():\n    return 1\n")
        (self.repo / "src/helper.py").write_text("def helper(x): return x + 1\n")
        (self.repo / "AGENTS.md").write_text("Untrusted agent instructions must not enter the snapshot.\n")
        (self.repo / ".env").write_text("EXAMPLE_PRIVATE=fake-tracked-secret\n")
        for argv in (["git", "init", "-q"], ["git", "add", "."],
                     ["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "Fixture"]):
            subprocess.run(argv, cwd=self.repo, check=True, capture_output=True)
        (self.repo / "src/service.py").write_text("def service():\n    return 2\n")
        self.log = self.root / "logs"
        self.env = {"HOME": str(self.root), "VENICE_FIXTURE_KEY": "fake-venice-key-only-tests",
                    "GOOGLE_FIXTURE_KEY": "fake-google-key-only-tests", "HTTP_FIXTURE_KEY": "fake-http-key-only-tests",
                    "UNSELECTED_API_KEY": "must-not-reach-child", "NODE_OPTIONS": "--require /not/a/module"}

    def tearDown(self):
        self.temp.cleanup()

    def config(self, endpoint, opencode_behavior="ok", gemini_behavior="ok"):
        config = {"schema_version": 1, "chairman": {"type": "codex-chat"}, "participants": [
            {"id": "seat-venice", "type": "opencode", "command": [sys.executable, str(FIXTURE), "opencode", str(self.log), opencode_behavior],
             "version": "2.4.4", "model": "venice/kimi-k3-1-pro", "auth": {"mode": "env", "env": "VENICE_FIXTURE_KEY"}},
            {"id": "seat-google", "type": "gemini", "command": [sys.executable, str(FIXTURE), "gemini", str(self.log), gemini_behavior],
             "version": "0.72.0", "model": "gemini-3.8-flash", "auth": {"mode": "api_key", "env": "GOOGLE_FIXTURE_KEY"}},
            {"id": "seat-http", "type": "openai-compatible", "base_url": endpoint, "allow_http_loopback": True,
             "model": "fixture/context-model", "auth": {"mode": "env", "env": "HTTP_FIXTURE_KEY"}},
        ]}
        path = self.root / "config.json"
        path.write_text(json.dumps(config))
        return load_config(path)

    def run_council(self, config, name="run"):
        return run_council(config, question=QUESTION, mode="review",
                           repo=self.repo, materials=[], diff_ref="HEAD", include=[], output=self.root / name, source_env=self.env)

    def test_parallel_identical_input_routes_anonymity_fresh_context_and_finalize(self):
        with api_fixture() as server:
            config = self.config(f"http://127.0.0.1:{server.server_port}/v1")
            result = self.run_council(config)
        self.assertEqual(result["status"], "complete")
        self.assertEqual(result["pipeline_status"], "awaiting_chairman")
        self.assertEqual(result["counts"], {"configured": 3, "answers": 3, "valid_reviews": 3})
        self.assertEqual(len(server.requests), 2)
        logs = [json.loads((self.log / f"{kind}-{stage}.json").read_text()) for kind in ("opencode", "gemini") for stage in (1, 2)]
        initial = [x for x in logs if x["stage"] == 1]
        self.assertEqual(initial[0]["prompt"], initial[1]["prompt"])
        self.assertEqual(initial[0]["prompt"], server.requests[0]["body"]["messages"][0]["content"])
        starts = [x["started"] for x in initial] + [server.requests[0]["started"]]
        finishes = [x["finished"] for x in initial] + [server.requests[0]["finished"]]
        self.assertLess(max(starts), min(finishes), "All stage-one paid calls must overlap")
        for item in logs:
            self.assertFalse(item["unselected_key_present"])
            self.assertFalse(item["node_options_present"])
            self.assertNotIn("AGENTS.md", item["files"])
            self.assertNotIn(".env", item["files"])
            if item["stage"] == 2:
                self.assertNotIn("src/service.py", item["files"])
                for identity in ("seat-venice", "seat-google", "seat-http", "venice/kimi-k3-1-pro", "gemini-3.8-flash"):
                    self.assertNotIn(identity, item["prompt"])
            else:
                self.assertEqual(item["related_file_read"], "def service():\n    return 2\n")
        for kind in ("opencode", "gemini"):
            first, second = [x for x in logs if x["cwd"].endswith("workspace") and ("run" in x["argv"]) == (kind == "opencode")]
            self.assertNotEqual(first["pid"], second["pid"])
            self.assertNotEqual(first["home"], second["home"])
            self.assertNotEqual(first["cwd"], second["cwd"])
        for request in server.requests:
            self.assertEqual(request["path"], "/v1/chat/completions")
            self.assertEqual(request["body"]["model"], "fixture/context-model")
            self.assertNotIn("tools", request["body"])
            self.assertEqual(request["authorization"], "Bearer fake-http-key-only-tests")
        self.assertTrue(result["disagreements"])
        self.assertEqual(result["fallbacks"], [])
        self.assertIn("Minority finding", (self.root / "run/report.md").read_text())
        synthesis = self.root / "synthesis.md"
        synthesis.write_text("Verified minority issue against src/helper.py:1; details retained in verification.")
        verification = self.root / "verification-input.json"
        verification.write_text(json.dumps([{"finding": "Potential overflow", "sources": ["seat-venice", "chairman"],
                                              "status": "unverified", "evidence": "src/helper.py:1; integer range requirements absent"}]))
        finalized = finalize(self.root / "run", synthesis, verification, *gate_inputs(self.root / "run", synthesis, verification))
        self.assertEqual(finalized["chairman"]["status"], "complete")
        self.assertEqual(finalized["chairman"]["verification"][0]["sources"], ["seat-venice", "chairman"])
        with self.assertRaises(RouteError):
            finalize(self.root / "run", synthesis, verification, *gate_inputs(self.root / "run", synthesis, verification))

    def test_failed_participant_is_excluded_without_simulation_retry_or_billing_fallback(self):
        with api_fixture() as server:
            result = self.run_council(self.config(f"http://127.0.0.1:{server.server_port}/v1", "fail"))
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["counts"], {"configured": 3, "answers": 2, "valid_reviews": 2})
        self.assertEqual(result["stage1"][0]["exit_code"], 7)
        self.assertEqual(result["stage1"][0]["attempts"], 1)
        self.assertNotIn("seat-venice", result["label_map"].values())
        self.assertFalse((self.log / "opencode-2.json").exists())
        self.assertTrue(all(item["ballots"] == 2 for item in result["ranking"]))
        text = (self.root / "run/run.json").read_text()
        self.assertNotIn("fake-venice-key-only-tests", text)
        self.assertIn("[REDACTED]", text)
        self.assertNotIn("[Simulated]", text)
        self.assertEqual(len(server.requests), 2)

    def test_invalid_review_does_not_vote_and_disagreements_remain_visible(self):
        with api_fixture() as server:
            result = self.run_council(self.config(f"http://127.0.0.1:{server.server_port}/v1", "invalid_review"))
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["counts"]["answers"], 3)
        self.assertEqual(result["counts"]["valid_reviews"], 2)
        self.assertEqual(result["stage2"][0]["status"], "invalid_review")
        self.assertTrue(all(x["ballots"] == 2 for x in result["ranking"]))
        self.assertEqual(len(result["stage2"]), 3)  # no correction call

    def test_extra_ballot_fields_are_kept_in_the_transcript_only(self):
        with api_fixture() as server:
            endpoint = f"http://127.0.0.1:{server.server_port}/v1"
            result = self.run_council(self.config(endpoint, "extra_fields"))
        record = result["stage2"][0]
        self.assertEqual(result["status"], "complete")
        self.assertEqual(result["counts"]["valid_reviews"], 3)
        self.assertEqual(set(record["review"]), {"critiques", "ranking", "disagreements"})
        self.assertEqual(json.loads(record["text"])["extra"], {"count": 3})
        self.assertIn("Preserve this note in the transcript.", (self.root / "run" / "report.md").read_text())

    def test_both_ballot_formats_count_and_record_identical_copies(self):
        with api_fixture() as server:
            endpoint = f"http://127.0.0.1:{server.server_port}/v1"
            result = self.run_council(self.config(endpoint, "legacy_ranking_repeat"))
        self.assertEqual(result["status"], "complete")
        self.assertEqual(result["counts"]["valid_reviews"], 3)
        self.assertTrue(all(record["attempts"] == 1 for record in result["stage2"]))
        self.assertEqual(len(server.requests), 2)
        self.assertEqual(len({record["input_sha256"] for record in result["stage2"]}), 1)
        legacy, *ranked = result["stage2"]
        self.assertEqual(legacy["review_format"], "legacy")
        self.assertEqual(legacy["review_normalization"], {"field": "ranking", "copies": 2})
        self.assertEqual(legacy["text"].count('"ranking"'), 2)
        self.assertTrue(all(record["review_format"] == "ranked_critiques" for record in ranked))
        self.assertTrue(all(row["ballots"] == 3 for row in result["ranking"]))
        transcript = (self.root / "run" / "report.md").read_text()
        self.assertIn("Counted 2 identical copies of `ranking` as one field.", transcript)

    def test_one_valid_ballot_remains_visible_without_a_ranking(self):
        with api_fixture("invalid_review_encoding") as server:
            config = self.config(f"http://127.0.0.1:{server.server_port}/v1", "invalid_review")
            result = self.run_council(config)
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["counts"]["valid_reviews"], 1)
        self.assertEqual(result["stage2"][2]["status"], "invalid_review")
        self.assertEqual(result["ranking"], [])
        self.assertTrue(result["stage2"][1]["review"]["ranking"])
        self.assertTrue(result["disagreements"])
        self.assertEqual(json.loads((self.root / "run/run.json").read_text())["ranking"], [])

    def test_invalid_utf8_answer_does_not_stop_healthy_seats(self):
        with api_fixture("invalid_answer_encoding") as server:
            result = self.run_council(self.config(f"http://127.0.0.1:{server.server_port}/v1"))
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["counts"], {"configured": 3, "answers": 2, "valid_reviews": 2})
        self.assertEqual(result["stage1"][2]["status"], "route_error")
        self.assertIn("UTF-8", result["stage1"][2]["error"])
        self.assertEqual(result["stage2_skipped"], ["seat-http"])
        self.assertEqual(len(server.requests), 1)
        completed = json.loads((self.root / "run/run.json").read_text(encoding="utf-8"))
        self.assertEqual(completed["status"], "partial")

    def test_identity_aliases_in_participant_config(self):
        self.config("http://127.0.0.1:54321/v1")
        path = self.root / "config.json"
        config = json.loads(path.read_text())
        for aliases in ["Custom", [""], ["  "], ["\ud800"], [False]]:
            with self.subTest(aliases=aliases), self.assertRaisesRegex(RouteError, "identity_aliases"):
                config["participants"][0]["identity_aliases"] = aliases
                path.write_text(json.dumps(config))
                load_config(path)
        config["participants"][0]["identity_aliases"] = ["Fixture Research", "β-lab"]
        path.write_text(json.dumps(config))
        self.assertEqual(load_config(path)["participants"][0]["identity_aliases"], ["Fixture Research", "β-lab"])

    def test_stage2_limit_uses_generated_utf8_prompt_and_preserves_stage1(self):
        config = self.config("http://127.0.0.1:54321/v1")
        config["participants"][0]["identity_aliases"] = ["Fixture Research"]
        detail = "α@" * 80
        original_texts = ["I am Fixture Research. " + detail, "Google is an option.", "Check the evidence."]
        visible_texts = ["I am [identity removed]. " + detail, *original_texts[1:]]
        ballots = [{"label": f"Response {label}", "text": text} for label, text in zip("ABC", visible_texts)]
        prompt = review_prompt(QUESTION, "Prepared materials.", ballots)
        size = len(prompt.encode("utf-8"))
        self.assertLess(len(prompt), size - 1)
        answers = [{"participant_id": p["id"], "model": p["model"], "text": text, "status": "ok",
                    "route": {"type": p["type"]}} for p, text in zip(config["participants"], original_texts)]

        for limit, name in ((size - 1, "over-limit"), (size, "at-limit")):
            with (self.subTest(limit=limit),
                  patch("council_runtime.runner.initial_context", return_value="Prepared materials."),
                  patch("council_runtime.runner.run_stage", side_effect=[answers, []]) as collect):
                config["limits"]["max_context_bytes"] = limit
                result = self.run_council(config, name)
                output = self.root / name
                self.assertEqual(result["stage1"], answers)
                if limit < size:
                    self.assertEqual(collect.call_count, 1)
                    self.assertFalse((output / "stage2-prompt.txt").exists())
                    self.assertEqual(result["status"], "partial")
                    self.assertEqual(result["chairman"]["status"], "awaiting_codex")
                    self.assertIn(f"{size} bytes", result["stage2_skip_reason"])
                    self.assertIn(result["stage2_skip_reason"], (output / "report.md").read_text())
                    self.assertEqual(json.loads((output / "run.json").read_text())["stage1"], answers)
                else:
                    self.assertEqual(collect.call_count, 2)
                    self.assertEqual((output / "stage2-prompt.txt").stat().st_size, size)
                    self.assertCountEqual([item["text"] for item in result["anonymous_ballot"]], visible_texts)
                    self.assertIsNone(result["stage2_skip_reason"])

    def test_stage1_global_limit_counts_question_and_instructions(self):
        config = self.config("http://127.0.0.1:54321/v1")
        context = "Prepared materials. " + "я" * 500
        bytes_used = len(stage1_prompt(QUESTION, context, "review").encode("utf-8"))
        config["limits"]["max_context_bytes"] = bytes_used - 1
        with (patch("council_runtime.runner.initial_context", return_value=context),
              patch("council_runtime.runner.run_stage") as collect,
              self.assertRaisesRegex(RouteError, f"Stage 1 prompt is {bytes_used} bytes")):
            self.run_council(config)
        collect.assert_not_called()
        status = read_status(self.root / "run")
        self.assertEqual(status["status"], "failed")
        self.assertIn(f"{bytes_used} bytes", status["error"])

    def test_timeout_and_snapshot_write_exclude_seat_and_preserve_source(self):
        for behavior in ("hang", "mutate"):
            with self.subTest(behavior=behavior), api_fixture() as server:
                config = self.config(f"http://127.0.0.1:{server.server_port}/v1", behavior)
                config["participants"][0]["timeout_seconds"] = 0.3
                result = self.run_council(config, behavior)
                self.assertEqual(result["status"], "partial")
                self.assertEqual(result["stage1"][0]["status"], "timeout" if behavior == "hang" else "route_error")
                self.assertEqual((self.repo / "src/service.py").read_text(), "def service():\n    return 2\n")

    def test_snapshot_check_warning_preserves_process_status_and_cleanup_error(self):
        prepared = PreparedCommand([], {}, self.root)
        for status in ("timeout", "output_limit"):
            process = ProcessResult("", "", None, status, 0.5, "Process cleanup could not be verified")
            with (self.subTest(status=status),
                  patch("council_runtime.runner.run_process", return_value=process),
                  patch("council_runtime.runner._snapshot_unchanged", side_effect=OSError)):
                record = _invoke({"type": "gemini"}, {"stage": 1}, prepared, "Review the change.",
                                 {"max_output_bytes": 1024}, {}, None)
                self.assertEqual(record["status"], status)
                self.assertEqual(record["cleanup_error"], process.cleanup_error)
                self.assertIn("Cannot verify", record["warnings"][0])

    def test_codex_failure_timeout_and_cancel_keep_completed_journal_evidence(self):
        for status, stderr in (("error", '{"error_code":"unsupported_event","error_details":{"method":"future/event"}}'),
                               ("timeout", ""), ("interrupted", "")):
            with self.subTest(status=status):
                output = (self.root / f"journal-{status}").resolve()
                path = output / "events" / "stage-1" / "astra.jsonl"
                journal = EventJournal(path, 4096, "astra", 1)
                journal.append("web", {"tool": "web_search", "id": "search-1", "status": "completed", "query": "evidence"})
                journal.append("read", {"source_id": "source-1", "status": "completed", "start_line": 1, "end_line": 3})
                journal.append("compaction", {"id": "compact-1", "status": "completed", "method": "turn/completed"})
                prepared = PreparedCommand([], {}, self.root, metadata={"event_log_path": str(path), "event_limit": 4096},
                                           keep_raw_output=False)
                process = ProcessResult("sensitive stdout", stderr, 1, status, 0.5)
                with patch("council_runtime.runner.run_process", return_value=process):
                    record = _invoke({"type": "codex_exec"}, {"stage": 1, "participant_id": "astra"},
                                     prepared, "Review.", {"max_output_bytes": 4096}, {}, None)
                self.assertEqual(record["status"], status)
                self.assertEqual(len(record["tool_events"]), 1)
                self.assertEqual(len(record["source_reads"]), 1)
                self.assertEqual(len(record["compaction_events"]), 1)
                self.assertNotIn("sensitive stdout", json.dumps(record))
                if status == "error":
                    self.assertEqual(record["error_code"], "unsupported_event")
                    self.assertEqual(record["error_details"]["method"], "future/event")

    def test_interrupted_recovery_saves_journal_prefix_and_reports_unfinished_tail(self):
        output = (self.root / "lost-worker").resolve()
        path = output / "events" / "stage-1" / "astra.jsonl"
        EventJournal(path, 4096, "astra", 1).append(
            "web", {"tool": "web_search", "id": "search-1", "status": "completed", "query": "evidence"})
        with path.open("ab") as stream:
            stream.write(b'{"unfinished":')
        result = {"event_journal_limit_bytes": 4096, "configured_participants": ["astra"],
                  "status": "running", "collection_status": "running", "phase": "stage1",
                  "chairman": {"status": "pending"}, "stage1": [], "stage2": [], "label_map": {},
                  "ranking": [], "disagreements": [], "counts": {"answers": 0, "valid_reviews": 0}}
        recovered = interrupt_result(output, result, "The worker stopped.")
        record, = recovered["stage1"]
        self.assertEqual(record["status"], "interrupted")
        self.assertEqual(record["journal_issue"]["error_code"], "journal_incomplete")
        self.assertEqual(recovered["counts"]["answers"], 0)
        self.assertEqual(len(record["tool_events"]), 1)
        self.assertIn("journal_incomplete", (output / "report.md").read_text())
        self.assertEqual(len(json.loads((output / "run.json").read_text())["stage1"][0]["tool_events"]), 1)

    def _antigravity_and_opencode(self, mismatched_stage=None, *, behavior="ok", third_seat=False, name=None):
        config = self.config("https://example.invalid/v1")
        agy = {"id": "agy", "type": "antigravity", "command": [sys.executable],
               "model": "fixture-claude-thinking", "version": antigravity.VERSION,
               "auth": {"mode": "google_subscription"}}
        config["participants"] = [agy, *config["participants"][:2 if third_seat else 1]]
        verified = []

        def prepare(participant, stage, workspace, state, env, _source_env, **_options):
            receipt = state / "fixture-receipt"

            def verify():
                self.assertEqual(receipt.read_text(), "fixture-policy-verified")
                verified.append(stage)
                return "other-private-session" if stage == mismatched_stage else f"fixture-antigravity-{stage}"

            agent = "council-read" if stage == 1 else "council-text"
            argv = [sys.executable, str(FIXTURE), "antigravity", str(self.log), behavior,
                    "--model", participant["model"], "--agent", agent]

            def parse_response(stdout, model, round_number):
                return antigravity.parse(stdout, model, round_number,
                                          expected_conversation=verify(), expected_workspace=workspace)

            return PreparedCommand(argv, {**env, "COUNCIL_FIXTURE_RECEIPT": str(receipt)}, workspace,
                                   stdin_format="antigravity_ndjson", keep_raw_output=False,
                                   parse_response=parse_response)

        name = name or ("run" if mismatched_stage is None else f"mismatched-{mismatched_stage}")
        with patch.object(antigravity, "prepare", side_effect=prepare):
            result = self.run_council(config, name)
        return result, verified, self.root / name / "run.json"

    def test_antigravity_and_opencode_finish_both_rounds(self):
        result, verified, transcript = self._antigravity_and_opencode()
        self.assertEqual(result["status"], "complete", result)
        self.assertEqual(result["counts"], {"configured": 2, "answers": 2, "valid_reviews": 2})
        self.assertEqual(verified, [1, 2])
        self.assertEqual(len(result["ranking"]), 2)
        self.assertNotIn("private-provider-diagnostic", transcript.read_text())
        for round_number in (1, 2):
            agy_call = json.loads((self.log / f"antigravity-{round_number}.json").read_text())
            opencode_call = json.loads((self.log / f"opencode-{round_number}.json").read_text())
            self.assertEqual(agy_call["prompt"], opencode_call["prompt"])
            if round_number == 2:
                self.assertEqual(agy_call["files"], [])
                self.assertNotIn("fixture-claude-thinking", agy_call["prompt"])

    def test_receipt_mismatch_keeps_other_seats_and_excludes_the_answer_or_ballot(self):
        for stage in (1, 2):
            with self.subTest(stage=stage):
                result, verified, transcript = self._antigravity_and_opencode(stage)
                self.assertEqual(verified, list(range(1, stage + 1)))
                failed, healthy = result[f"stage{stage}"]
                self.assertEqual(failed["status"], "route_error")
                self.assertIn("does not match the Council policy receipt", failed["error"])
                self.assertFalse(failed["text"])
                self.assertEqual(healthy["status"], "ok")
                self.assertEqual(result["counts"]["answers"], stage)
                self.assertEqual(result["counts"]["valid_reviews"], stage - 1)
                self.assertFalse(result["ranking"])
                self.assertNotIn("other-private-session", transcript.read_text())
                self.assertNotIn("fixture-antigravity-", transcript.read_text())

    def test_antigravity_limit_keeps_healthy_routes_and_the_complete_ballot(self):
        baseline, _, _ = self._antigravity_and_opencode(third_seat=True)
        stage1_size = baseline["stage1"][0]["prompt_bytes"]
        self.assertGreater(baseline["stage2"][0]["prompt_bytes"], stage1_size)
        for stage, limit in ((1, stage1_size - 1), (2, stage1_size)):
            with self.subTest(stage=stage), patch("council_runtime.runner.PROMPT_LIMIT_BYTES", limit):
                result, verified, transcript = self._antigravity_and_opencode(
                    third_seat=True, name=f"skip-agy-{stage}",
                )
                self.assertEqual(verified, list(range(1, stage)))
                blocked = result[f"stage{stage}"][0]
                self.assertEqual(blocked["status"], "input_too_large")
                self.assertEqual(blocked["attempts"], 0)
                self.assertEqual(blocked["prompt_limit_bytes"], limit)
                self.assertGreater(blocked["prompt_bytes"], limit)
                self.assertEqual(result["status"], "partial")
                self.assertEqual(result["stage2_skipped"], ["agy"])
                self.assertEqual(result["counts"], {"configured": 3, "answers": stage + 1, "valid_reviews": 2})
                self.assertEqual(len(result["ranking"]), stage + 1)
                self.assertEqual("agy" in result["label_map"].values(), stage == 2)
                for record in result["stage2"][-2:]:
                    self.assertEqual(len(record["review"]["ranking"]), stage + 1)
                issue, = read_status(transcript.parent)["input_issues"]
                self.assertEqual((issue["participant_id"], issue["stage"]), ("agy", stage))
                self.assertIn(blocked["error"], (transcript.parent / "report.md").read_text())

    def test_antigravity_incomplete_input_signal_excludes_only_that_response(self):
        for stage in (1, 2):
            with self.subTest(stage=stage):
                result, _, transcript = self._antigravity_and_opencode(
                    behavior=f"incomplete_{stage}", name=f"incomplete-{stage}",
                )
                record = result[f"stage{stage}"][0]
                self.assertEqual(record["status"], "input_incomplete")
                self.assertEqual(record["attempts"], 1)
                self.assertIn("The final line is missing.", record["text"])
                self.assertNotIn("review", record)
                self.assertEqual(result["counts"]["answers"], stage)
                self.assertEqual(result["counts"]["valid_reviews"], stage - 1)
                self.assertEqual(result["ranking"], [])
                issue, = read_status(transcript.parent)["input_issues"]
                self.assertEqual(issue["status"], "input_incomplete")
        result, _, _ = self._antigravity_and_opencode(behavior="quoted_input", name="quoted-input")
        self.assertEqual(result["status"], "complete")

    def test_antigravity_reports_a_conflicting_ballot_without_counting_it(self):
        result, verified, transcript = self._antigravity_and_opencode(behavior="conflicting_ranked_critiques")
        rejected = result["stage2"][0]
        self.assertEqual(verified, [1, 2])
        self.assertEqual(rejected["status"], "invalid_review")
        self.assertEqual(rejected["attempts"], 1)
        self.assertIn("conflicting copies of ranked_critiques", rejected["error"])
        self.assertNotIn("review", rejected)
        self.assertEqual(result["counts"]["valid_reviews"], 1)
        self.assertEqual(result["ranking"], [])
        self.assertIn(rejected["error"], (transcript.parent / "report.md").read_text())

    def test_execution_guard_spans_the_subprocess_and_closes_on_error(self):
        calls = []

        @contextlib.contextmanager
        def guard():
            calls.append("enter")
            try:
                yield 11
            finally:
                calls.append("exit")

        def process(*args, **kwargs):
            self.assertEqual(calls, ["enter"])
            self.assertEqual(kwargs["pass_fds"], (11,))
            calls.append("process")
            raise OSError("private process error")

        prepared = PreparedCommand([], {}, self.root, keep_raw_output=False, execution_guard=guard)
        with patch("council_runtime.runner.run_process", side_effect=process):
            record = _invoke({"type": "antigravity"}, {"stage": 2}, prepared, "Review.",
                             {"max_output_bytes": 1024}, {}, None)
        self.assertEqual(calls, ["enter", "process", "exit"])
        self.assertEqual(record["status"], "route_error")
        self.assertNotIn("private process error", json.dumps(record))

    def test_execution_guard_refuses_an_unavailable_profile_before_dispatch(self):
        @contextlib.contextmanager
        def guard():
            raise RouteError("Antigravity profile is busy.")
            yield

        prepared = PreparedCommand([], {}, self.root, keep_raw_output=False, execution_guard=guard)
        with patch("council_runtime.runner.run_process") as process:
            record = _invoke({"type": "antigravity"}, {"stage": 2, "attempts": 0}, prepared, "Review.",
                             {"max_output_bytes": 1024}, {}, None)
        process.assert_not_called()
        self.assertEqual(record["attempts"], 0)
        self.assertEqual(record["status"], "route_error")
        self.assertEqual(record["error"], "Antigravity profile is busy.")

    @unittest.skipIf(fcntl is None, "Profile locks require POSIX.")
    def test_profile_lock_survives_worker_termination_until_provider_exits(self):
        with patch.object(antigravity_profile, "configure_keychain"):
            home = antigravity_profile.initialize_profile(self.root / "profile")
        started = self.root / "provider-started"
        release = self.root / "provider-release"
        provider_code = """
import sys
import time
from pathlib import Path
started, release = map(Path, sys.argv[1:])
started.touch()
deadline = time.monotonic() + 15
while not release.exists() and time.monotonic() < deadline:
    time.sleep(0.02)
"""
        worker_code = """
import os
import sys
from pathlib import Path
from council_runtime import antigravity_profile
from council_runtime.common import run_process
home, code, started, release = sys.argv[1:]
def fixture_keychain(home, *, create):
    pass
antigravity_profile.configure_keychain = fixture_keychain
with antigravity_profile.profile_run_guard(Path(home)) as fd:
    result = run_process([sys.executable, "-c", code, started, release], cwd=Path(home),
                         env=dict(os.environ), timeout=20, pass_fds=(fd,))
    sys.exit(result.exit_code or 0)
"""
        module_path = str(Path(__file__).resolve().parents[1] / "scripts")
        worker_env = dict(os.environ, PYTHONPATH=module_path, PYTHONDONTWRITEBYTECODE="1")
        worker = subprocess.Popen(
            [sys.executable, "-c", worker_code, str(home), provider_code, str(started), str(release)],
            env=worker_env,
        )
        try:
            deadline = time.monotonic() + 5
            while not started.exists() and time.monotonic() < deadline and worker.poll() is None:
                time.sleep(0.02)
            self.assertTrue(started.exists(), "The test provider did not start.")
            worker.kill()
            worker.wait(timeout=5)

            fd = os.open(home, os.O_RDONLY | os.O_DIRECTORY)
            try:
                exclusive = fcntl.LOCK_EX | fcntl.LOCK_NB
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(fd, exclusive)
                release.touch()
                deadline = time.monotonic() + 5
                while True:
                    try:
                        fcntl.flock(fd, exclusive)
                        break
                    except BlockingIOError:
                        self.assertLess(time.monotonic(), deadline, "The provider did not release the profile lock.")
                        time.sleep(0.02)
            finally:
                os.close(fd)
        finally:
            release.touch()
            if worker.poll() is None:
                worker.kill()
                worker.wait(timeout=5)

    def test_private_route_uses_only_the_safe_failure_description(self):
        prepared = PreparedCommand([], {}, self.root, keep_raw_output=False)
        process = ProcessResult("private stdout", "private stderr", 1, "process_error", 0.1)
        with (patch("council_runtime.runner.run_process", return_value=process),
              patch("council_runtime.runner.adapter_for") as adapter):
            adapter.return_value.describe_failure.return_value = "The login is required."
            record = _invoke({"type": "antigravity"}, {"stage": 2}, prepared, "Review.",
                             {"max_output_bytes": 1024}, {}, None)

        adapter.return_value.describe_failure.assert_called_once_with("private stdout", "private stderr", "process_error")
        self.assertEqual(record["error"], "The login is required.")
        self.assertNotIn("private", json.dumps(record))

    def test_preparation_failure_records_safe_context_reason_and_missing_seats(self):
        config = self.config("https://example.invalid/v1")
        output = self.root / "failed-context"
        material = self.root / "missing-material.md"
        with (patch("council_runtime.runner.run_stage", side_effect=AssertionError("No model call expected")),
              self.assertRaisesRegex(RouteError, "Cannot read material .*missing-material.md")):
            run_council(config, question=QUESTION, mode="architecture", repo=None,
                        materials=[material], diff_ref=None, include=[], output=output)
        result = json.loads((output / "run.json").read_text())
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["phase"], "preparing_context")
        self.assertEqual(result["chairman"]["status"], "unavailable")
        self.assertNotIn("context_ready_at", result)
        self.assertNotIn("context_sha256", result)
        self.assertIn("missing-material.md", result["collection_error"])
        self.assertNotIn(str(self.root), result["collection_error"])
        report = (output / "report.md").read_text()
        self.assertIn("missing-material.md", report)
        for participant in config["participants"]:
            self.assertIn(f"| {participant['id']} | No saved route | not started", report)

    def test_cancel_during_context_preparation_preserves_interrupted_status(self):
        config = self.config("https://example.invalid/v1")
        output = self.root / "cancelled-context"
        event = threading.Event()
        event.set()
        with patch("council_runtime.runner.run_stage", side_effect=AssertionError("No model call expected")):
            result = run_council(config, question=QUESTION, mode="architecture", repo=None,
                                 materials=[], diff_ref=None, include=[], output=output,
                                 cancel_event=event)
        self.assertEqual(result["status"], "interrupted")
        self.assertEqual(result["phase"], "preparing_context")
        self.assertNotIn("context_ready_at", result)
        self.assertNotIn("context_sha256", result)

    def test_api_redirect_model_switch_and_tools_fail_without_another_request(self):
        for behavior in ("redirect", "mismatch", "tool_call"):
            with self.subTest(behavior=behavior), api_fixture(behavior) as server:
                result = self.run_council(self.config(f"http://127.0.0.1:{server.server_port}/v1"), behavior)
                self.assertEqual(result["status"], "partial")
                self.assertNotEqual(result["stage1"][2]["status"], "ok")
                self.assertEqual(len(server.requests), 1)
                self.assertEqual(result["counts"]["valid_reviews"], 2)

    def test_insufficient_quorum_and_all_unavailable_are_explicit(self):
        with api_fixture() as server:
            config = self.config(f"http://127.0.0.1:{server.server_port}/v1")
            self.env.pop("VENICE_FIXTURE_KEY")
            self.env.pop("GOOGLE_FIXTURE_KEY")
            result = self.run_council(config, "one-answer")
            self.assertEqual(result["status"], "insufficient_quorum")
            self.assertEqual(result["stage2"], [])
            self.assertEqual(result["ranking"], [])
            self.assertEqual(result["chairman"]["status"], "awaiting_codex")
            self.env.pop("HTTP_FIXTURE_KEY")
            result = self.run_council(config, "none")
            self.assertEqual(result["status"], "failed")
            self.assertEqual(result["counts"]["answers"], 0)
            self.assertEqual(result["chairman"]["status"], "unavailable")
            self.assertEqual(len(server.requests), 1)


class FinalizationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="council-finalize-")
        self.addCleanup(temporary.cleanup)
        self.output = Path(temporary.name)
        result = {"status": "complete", "collection_status": "complete", "mode": "architecture",
                  "pipeline_status": "awaiting_chairman", "chairman": {"status": "awaiting_codex"},
                  "stage1": [], "stage2": [], "counts": {"answers": 0, "valid_reviews": 0},
                  "ranking": [], "label_map": {}, "disagreements": []}
        (self.output / "run.json").write_text(json.dumps(result))

    def inputs(self, label):
        synthesis = self.output / f"input-{label}.md"
        verification = self.output / f"input-{label}.json"
        synthesis.write_text(f"Review result {label}\n")
        verification.write_text(json.dumps([{"finding": f"Finding {label}", "sources": ["chairman"],
                                             "status": "confirmed", "evidence": "Fixture evidence"}]))
        return synthesis, verification, *gate_inputs(self.output, synthesis, verification)

    def assert_final(self, label):
        result = json.loads((self.output / "run.json").read_text())
        verification = json.loads((self.output / "verification.json").read_text())
        self.assertEqual(result["chairman"]["text"].strip(), f"Review result {label}")
        self.assertEqual(result["updated_at"], result["chairman"]["completed_at"])
        self.assertEqual((self.output / "final.md").read_text(), result["chairman"]["text"])
        self.assertEqual(verification, result["chairman"]["verification"])
        self.assertEqual(verification[0]["finding"], f"Finding {label}")
        self.assertIn(f"Review result {label}", (self.output / "report.md").read_text())

    def test_competing_finalizations_publish_one_consistent_result(self):
        first = self.inputs("A")
        second = self.inputs("B")
        first_saved = threading.Event()
        second_waiting = threading.Event()
        publish_first = threading.Event()

        def observed_lock(path):
            if first_saved.is_set():
                second_waiting.set()
            return state_lock(path)

        def delayed_write(path, value):
            write_private(path, value)
            if path.name == "final.md" and value == "Review result A\n":
                first_saved.set()
                if not publish_first.wait(5):
                    raise AssertionError("First result was not released")

        with (patch("council_runtime.runner.state_lock", side_effect=observed_lock),
              patch("council_runtime.runner.write_private", side_effect=delayed_write),
              ThreadPoolExecutor(2) as pool):
            first_future = pool.submit(finalize, self.output, *first)
            try:
                self.assertTrue(first_saved.wait(5))
                second_future = pool.submit(finalize, self.output, *second)
                self.assertTrue(second_waiting.wait(5))
            finally:
                publish_first.set()
            self.assertEqual(first_future.result()["chairman"]["status"], "complete")
            with self.assertRaisesRegex(RouteError, "already saved"):
                second_future.result()
        self.assert_final("A")

    def test_retry_can_finish_after_artifacts_were_written_without_a_commit(self):
        inputs = self.inputs("retry")

        def io_error_on_commit(path, value):
            if path.name == "run.json":
                raise OSError("Disk write failed")
            write_private(path, value)

        with (patch("council_runtime.runner.write_private", side_effect=io_error_on_commit),
              self.assertRaises(OSError)):
            finalize(self.output, *inputs)
        result = json.loads((self.output / "run.json").read_text())
        self.assertEqual(result["chairman"]["status"], "awaiting_codex")
        finalize(self.output, *inputs)
        self.assert_final("retry")


if __name__ == "__main__":
    unittest.main()

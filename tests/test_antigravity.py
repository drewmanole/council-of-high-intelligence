"""Test the Antigravity adapter offline and run optional version and help probes."""

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from council_runtime import antigravity
from council_runtime.common import CollectionCancelled, ProcessResult, RouteError
from council_runtime.config import load_config
from council_runtime.preflight import preflight
from council_runtime.runner import run_council


def seat(command="agy", *, profile_home=None):
    auth = {"mode": "google_subscription"}
    if profile_home is not None:
        auth["profile_home"] = str(profile_home)
    return {"id": "seat-antigravity", "type": "antigravity", "command": [command],
            "version": antigravity.VERSION, "model": "claude-fixture-reasoning", "auth": auth}


def stream(stage, steps=(), *, init=None, result=None):
    events = [
        {"event": "init", "conversation_id": "fixture-session",
         "init": {"cwd": "/workspace", "agent": antigravity.AGENT_BY_STAGE[stage], "model": seat()["model"],
                  "tools": ["unfiltered_registry_item"], **(init or {})}},
        *steps,
        {"event": "result", "result": {"conversation_id": "fixture-session", "status": "SUCCESS",
                                       "response": "Candidate answer", "num_turns": 1, **(result or {})}},
    ]
    return "\n".join(json.dumps(event) for event in events) + "\n"


def tool(name, state, *, parameters=None, error=None, output=None):
    info = {"name": name}
    if parameters is not None:
        info["parameters"] = parameters
    if error is not None:
        info["error"] = error
    if output is not None:
        info["output"] = output
    return {"event": "step_update", "step_update": {"conversation_id": "fixture-session", "step_type": "tool",
                                                    "step_index": 2, "state": state, "tool_name": name,
                                                    "tool_info": info}}


class AntigravityTests(unittest.TestCase):
    def test_explicit_native_model_version_and_subscription_contract(self):
        antigravity.validate(seat())
        antigravity.validate(seat(profile_home="/private/profile"))
        antigravity.validate(seat(profile_home="~/profile"))
        cases = [("version", "1.5.16"), ("version", "latest"),
                 ("model", "auto"), ("model", "gemini-pro-orchestrator"),
                 ("model", "--model=other"), ("command", ["agy", "--settings", "{}"]),
                 ("command", ["sh", "agy"]), ("command", []),
                 ("auth", {"mode": "api_key", "env": "GEMINI_API_KEY"}),
                 ("auth", {"mode": "adc"}), ("auth", {"mode": "auto"}),
                 ("auth", {"mode": "google_subscription", "token": "SECRET"}),
                 ("auth", {"mode": "google_subscription", "profile_home": "relative"}),
                 ("auth", {"mode": "google_subscription", "profile_home": "~/"})]
        for name, value in cases:
            with self.subTest(name=name, value=value), self.assertRaises(RouteError):
                antigravity.validate({**seat(), name: value})

    def test_unknown_executable_never_runs_even_when_it_claims_the_version(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cli = root / "agy"
            marker = root / "forbidden-shell-or-write"
            cli.write_text(f"#!/bin/sh\ntouch '{marker}'\necho {antigravity.VERSION}\n")
            cli.chmod(0o700)
            with patch("council_runtime.common.subprocess.Popen", side_effect=AssertionError("No executable may start")), \
                    patch.object(antigravity.platform, "system", return_value="Darwin"), \
                    patch.object(antigravity.platform, "machine", return_value="arm64"):
                for stage in (1, 2):
                    workspace = root / f"workspace-{stage}"
                    workspace.mkdir()
                    with self.assertRaisesRegex(RouteError, "Unrecognized Antigravity CLI build"):
                        antigravity.prepare(seat(str(cli), profile_home=root / "profile"), stage,
                                            workspace, root / f"state-{stage}", {}, {})
            self.assertFalse(marker.exists())

    def probe(self, root, version=None, help_flags=None, failure=None):
        calls = []
        version = version or antigravity.VERSION
        flags = antigravity.REQUIRED_FLAGS if help_flags is None else help_flags

        def invoke(argv, **kwargs):
            calls.append((argv, kwargs))
            self.assertIn(argv[1:], [["--version"], ["--help"]])
            self.assertEqual(Path(argv[0]), Path(kwargs["cwd"]).parent / "agy")
            self.assertNotIn("prompt", kwargs)
            self.assertFalse(any(Path(kwargs["cwd"]).iterdir()))
            for key in ("AGY_ADC_AUTH", "GEMINI_API_KEY", "GOOGLE_API_KEY", "GOOGLE_APPLICATION_CREDENTIALS",
                        "GOOGLE_CLOUD_PROJECT", "GOOGLE_CLOUD_QUOTA_PROJECT", "GOOGLE_GEMINI_BASE_URL",
                        "DBUS_SESSION_BUS_ADDRESS", "NODE_OPTIONS", "HTTP_PROXY"):
                self.assertNotIn(key, kwargs["env"])
            if failure == argv[-1]:
                return ProcessResult("", "sensitive-token-from-probe", 1, "process_error", 0)
            if argv[-1] == "--version":
                return ProcessResult(version + "\n", "", 0, "ok", 0)
            return ProcessResult("", "Usage of agy:\n" + "\n".join("  " + flag + "  option" for flag in flags),
                                 0, "ok", 0)

        return calls, invoke

    def test_probes_do_not_read_user_auth_or_authorize_a_legacy_route(self):
        class UnreadableEnvironment(dict):
            def get(self, *args):
                raise AssertionError("Original credentials must not be accessed")

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            original = root / "original"
            original.mkdir()
            settings = original / "settings.json"
            settings.write_text('{"useG1Credits":true,"modelProvider":"gemini"}')
            credentials = original / "credentials.json"
            credentials.write_text('{"access_token":"DO_NOT_READ_TOKEN"}')
            before = {path.name: path.read_bytes() for path in original.iterdir()}
            calls, invoke = self.probe(root)
            with patch.object(antigravity, "_copy_verified_probe"), \
                    patch.object(antigravity, "run_process", side_effect=invoke), \
                    patch("council_runtime.common.run_process", side_effect=invoke), \
                    patch.dict(os.environ, {"AGY_ADC_AUTH": "true", "GEMINI_API_KEY": "DO_NOT_READ_KEY"}):
                antigravity.inspect_cli(seat("test-agy"), root / "inspection")
                for stage in (1, 2):
                    with self.assertRaisesRegex(RouteError, "Set auth.profile_home") as raised:
                        antigravity.prepare(seat("test-agy"), stage, root, root / f"state-{stage}",
                                            {"GEMINI_API_KEY": "DO_NOT_READ_KEY"},
                                            UnreadableEnvironment(HOME=str(original), GEMINI_API_KEY="DO_NOT_READ_KEY"))
                    self.assertNotIn("DO_NOT_READ", str(raised.exception))
            self.assertEqual(len(calls), 2)
            self.assertEqual({path.name: path.read_bytes() for path in original.iterdir()}, before)
            self.assertTrue(all("--print" not in argv and "--settings" not in argv for argv, _ in calls))
            for path in root.glob("state-*/**/*"):
                if path.is_file():
                    self.assertNotIn(b"DO_NOT_READ", path.read_bytes())

    def test_version_help_failures_are_clear_and_do_not_echo_diagnostics(self):
        cases = [({"version": "1.5.24"}, "version contract mismatch"),
                 ({"failure": "--version"}, "version contract mismatch"),
                 ({"failure": "--help"}, "help contract check failed"),
                 ({"help_flags": antigravity.REQUIRED_FLAGS - {"--settings"}}, "flag contract mismatch")]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for changes, expected in cases:
                calls, invoke = self.probe(root, **changes)
                with self.subTest(changes=changes), patch.object(antigravity, "_copy_verified_probe"), \
                        patch.object(antigravity, "run_process", side_effect=invoke), \
                        patch("council_runtime.common.run_process", side_effect=invoke):
                    with self.assertRaisesRegex(RouteError, expected) as raised:
                        antigravity.inspect_cli(seat("test-agy"), root / "state")
                    self.assertNotIn("sensitive-token", str(raised.exception))

    def test_probes_use_the_verified_copy_if_the_original_changes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "original-agy"
            contents = b"Fixture executable"
            source.write_bytes(contents)
            digest = hashlib.sha256(contents).hexdigest()
            calls, fixture = self.probe(root)

            def invoke(argv, **kwargs):
                if argv[-1] == "--version":
                    source.write_bytes(b"Updated executable")
                self.assertEqual(Path(argv[0]).read_bytes(), contents)
                return fixture(argv, **kwargs)

            build = ("Darwin", "arm64")
            with patch.dict(antigravity.PROBE_SHA256, {build: digest}), \
                    patch.object(antigravity.platform, "system", return_value=build[0]), \
                    patch.object(antigravity.platform, "machine", return_value=build[1]), \
                    patch.object(antigravity, "run_process", side_effect=invoke), \
                    patch("council_runtime.common.run_process", side_effect=invoke):
                result = antigravity.inspect_cli(seat(str(source)), root / "state")
            self.assertEqual(result["binary_sha256"], digest)
            self.assertEqual(len(calls), 2)
            self.assertFalse(list((root / "state").iterdir()))

    def test_pre_cancelled_probe_never_starts_the_executable(self):
        cancelled = threading.Event()
        cancelled.set()
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(antigravity.platform, "system", return_value="Darwin"), \
                patch.object(antigravity.platform, "machine", return_value="arm64"), \
                patch("council_runtime.common.subprocess.Popen", side_effect=AssertionError("No executable may start")):
            with self.assertRaisesRegex(RouteError, "probe was cancelled"):
                antigravity.inspect_cli(seat(), Path(directory), cancel_event=cancelled)

    def test_prepares_one_streamed_turn_with_the_verified_executable(self):
        class HomeOnlyEnvironment(dict):
            def get(self, key, default=None):
                if key != "HOME":
                    raise AssertionError("Only HOME is needed to expand the profile path")
                return super().get(key, default)

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "original-agy"
            source.write_bytes(b"Fixture executable")
            calls, invoke = self.probe(root)
            profile = root / "account"
            workspace = root / "workspace"
            workspace.mkdir()
            state = root / "state"
            managed_home = root / "managed-account"
            expected_env = {"HOME": str(managed_home), "PRIVATE_FIXTURE": "ready"}

            def validate_receipt():
                return "fixture-session"

            build = ("Darwin", "arm64")
            digest = hashlib.sha256(source.read_bytes()).hexdigest()
            with patch.dict(antigravity.PROBE_SHA256, {build: digest}), \
                    patch.object(antigravity.platform, "system", return_value=build[0]), \
                    patch.object(antigravity.platform, "machine", return_value=build[1]), \
                    patch.object(antigravity, "run_process", side_effect=invoke), \
                    patch("council_runtime.common.run_process", side_effect=invoke), \
                    patch.object(antigravity, "prepare_profile", return_value=(expected_env, validate_receipt)) as setup:
                prepared = antigravity.prepare(seat(str(source), profile_home="~/account"), 2,
                                              workspace, state, {}, HomeOnlyEnvironment(HOME=str(root)))
            self.assertEqual(len(calls), 2)
            self.assertEqual(Path(prepared.argv[0]).read_bytes(), source.read_bytes())
            self.assertNotEqual(prepared.argv[0], str(source))
            self.assertEqual(prepared.argv[prepared.argv.index("--model") + 1], seat()["model"])
            self.assertEqual(prepared.argv[prepared.argv.index("--agent") + 1], "council-text")
            self.assertEqual(prepared.argv[prepared.argv.index("--input-format") + 1], "stream-json")
            self.assertIn("--disable-slash-commands", prepared.argv)
            self.assertNotIn("--continue", prepared.argv)
            self.assertNotIn("--dangerously-skip-permissions", prepared.argv)
            settings = json.loads(prepared.argv[-1])
            self.assertFalse(settings["useG1Credits"])
            self.assertFalse(settings["allowNonWorkspaceAccess"])
            self.assertIn("read_file(*)", settings["permissions"]["deny"])
            self.assertNotIn("read_file(*)", antigravity._settings(1)["permissions"]["deny"])
            self.assertEqual(prepared.env, expected_env)
            self.assertEqual(prepared.cwd, workspace)
            self.assertEqual(prepared.stdin_format, "antigravity_ndjson")
            self.assertFalse(prepared.keep_raw_output)
            reply = prepared.parse_response(stream(2, init={"cwd": str(workspace)}), seat()["model"], 2)
            self.assertEqual(reply.text, "Candidate answer")
            with patch.object(antigravity, "profile_run_guard") as guard:
                with prepared.execution_guard():
                    pass
            guard.assert_called_once_with(managed_home, require_file_mode=False)
            setup.assert_called_once_with(profile, {}, stage=2, workspace=workspace, state=state, source_files=None, web_search=False)

    def test_pre_cancelled_runtime_stops_collection(self):
        cancelled = threading.Event()
        cancelled.set()
        with patch.object(antigravity, "_copy_verified_probe", side_effect=AssertionError("No executable may start")):
            with self.assertRaises(CollectionCancelled):
                antigravity.prepare(seat(profile_home="/profile"), 1, Path("/workspace"), Path("/state"),
                                    {}, {}, cancel_event=cancelled)

    def test_parser_keeps_only_response_selected_model_and_safe_tool_record(self):
        args = {"Path": "/workspace/private-file.txt"}
        steps = [tool("read_file", "ACTIVE", parameters={"Path": "private-file.txt"}),
                 tool("read_file", "DONE", parameters=args, output="UNPUBLISHED_TOOL_OUTPUT")]
        parsed = antigravity.parse(stream(1, steps), seat()["model"], 1,
                                   expected_conversation="fixture-session", expected_workspace=Path("/workspace"))
        self.assertEqual(parsed.text, "Candidate answer")
        self.assertEqual(parsed.observed_models, [seat()["model"]])
        self.assertEqual(parsed.tools, [{"name": "read_file", "status": "completed"}])
        self.assertNotIn("private-file", repr(parsed))
        self.assertNotIn("UNPUBLISHED_TOOL_OUTPUT", repr(parsed))

    def test_anonymous_review_records_only_a_managed_tool_denial(self):
        error = {"type": "TOOL_ERROR", "message": antigravity.DENIED_TOOL_MESSAGE}
        stages = [tool("manage_task", "ACTIVE"), tool("manage_task", "ERROR", error=error)]
        parsed = antigravity.parse(stream(2, stages), seat()["model"], 2, expected_conversation="fixture-session")
        self.assertEqual(parsed.tools, [{"name": "manage_task", "status": "denied"}])

    def test_selected_source_reads_record_only_the_source_id_and_result(self):
        parameters = {"Path": "materials/M001.md", "StartLine": 2, "EndLine": 2}
        steps = [tool("read_file", "ACTIVE", parameters=parameters),
                 tool("read_file", "DONE", parameters=parameters, output="3 lines, 29 bytes")]
        for stage in (1, 2):
            with self.subTest(stage=stage):
                output = stream(stage, steps, init={"agent": "council-read"})
                parsed = antigravity.parse(output, seat()["model"], stage, expected_conversation="fixture-session",
                                           source_files={"M001": "materials/M001.md"})
                self.assertEqual(parsed.tools, [{"name": "read_file", "source_id": "M001", "status": "completed"}])
                with self.assertRaisesRegex(RouteError, "outside"):
                    antigravity.parse(output, seat()["model"], stage, expected_conversation="fixture-session",
                                      source_files={"M002": "materials/M002.md"})

    def test_parser_rejects_unapproved_activity_and_unverified_denials(self):
        error = {"type": "TOOL_ERROR", "message": antigravity.DENIED_TOOL_MESSAGE}
        outside = {"Path": "/private/file.txt"}
        inside = {"Path": "/workspace/file.txt"}
        cases = [
            (2, [tool("manage_task", "ACTIVE"), tool("manage_task", "DONE")]),
            (2, [tool("manage_task", "ACTIVE"), tool("manage_task", "ERROR", error={"message": "Unverified"})]),
            (2, [tool("manage_task", "ACTIVE"), tool("manage_task", "ERROR", error=error, output="Unexpected")]),
            (2, [tool("manage_task", "ACTIVE")]),
            (1, [tool("read_file", "ACTIVE", parameters=outside), tool("read_file", "DONE", parameters=outside)]),
            (1, [tool("read_file", "ACTIVE", parameters=outside), tool("read_file", "DONE", parameters=inside)]),
            (1, [tool("write_file", "ACTIVE"), tool("write_file", "DONE")]),
            (1, [tool("read_file", "DONE", parameters=inside)]),
            (1, [{"event": "step_update", "step_update": {"conversation_id": "fixture-session",
                  "step_type": "agent_response", "subagent_info": {"subagents": ["extra"]}}}]),
        ]
        for stage, steps in cases:
            with self.subTest(stage=stage, steps=steps), self.assertRaises(RouteError):
                antigravity.parse(stream(stage, steps), seat()["model"], stage, expected_conversation="fixture-session")

    def test_parser_requires_one_verified_session_and_result(self):
        success = stream(1)
        rejected = ["text", "[]", "{}", success + success, "\n".join(success.splitlines()[:-1]),
                    stream(1, init={"model": "other-model"}), stream(1, init={"agent": "council-text"}),
                    stream(1, init={"cwd": "/other"}), stream(1, result={"conversation_id": "other-session"}),
                    stream(1, result={"num_turns": 2}), stream(1, result={"response": "  "}),
                    stream(1, result={"denied_actions": [{"details": "SECRET_TOKEN"}]}),
                    stream(1, result={"status": "ERROR", "error": "SECRET_TOKEN"})]
        for output in rejected:
            with self.subTest(output=output), self.assertRaises(RouteError) as raised:
                antigravity.parse(output, seat()["model"], 1,
                                  expected_conversation="fixture-session", expected_workspace=Path("/workspace"))
            self.assertNotIn("SECRET_TOKEN", str(raised.exception))

    def test_receipt_must_match_the_stream_in_both_rounds(self):
        for stage in (1, 2):
            for receipt in ("other-private-session", "", "  ", None, 123):
                with self.subTest(stage=stage, receipt=receipt), self.assertRaises(RouteError) as raised:
                    antigravity.parse(stream(stage), seat()["model"], stage, expected_conversation=receipt)
                self.assertNotIn("other-private-session", str(raised.exception))
                self.assertNotIn("fixture-session", str(raised.exception))

    def test_failure_diagnostics_are_actionable_without_provider_details(self):
        cases = [("authentication failed or timed out", "agy-login"),
                 ("HTTP 429: resource exhausted", "quota or rate limit"),
                 ("invalid model selection", "model is unavailable"),
                 ("unknown agent", "managed profile")]
        for private_error, visible in cases:
            with self.subTest(error=private_error):
                line = json.dumps({"event": "result", "result": {"error": private_error + " SECRET_TOKEN"}})
                message = antigravity.describe_failure(line, "AUTH_URL_SECRET", "process_error")
                self.assertIn(visible, message)
                self.assertNotIn("SECRET", message)

    def test_example_loads_as_separate_route_without_invocation(self):
        example = Path(__file__).resolve().parents[1] / "configs/council.antigravity.example.json"
        with patch.object(antigravity, "inspect_cli", side_effect=AssertionError("Loading must not probe")):
            config = load_config(example)
        self.assertEqual(len(config["participants"]), 2)
        self.assertEqual(config["participants"][0]["type"], "antigravity")

    def test_unavailable_agy_does_not_block_healthy_seats_or_leak_credentials(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo = root / "repo"
            repo.mkdir()
            (repo / "sample.txt").write_text("Review material\n")
            for arguments in (["git", "init", "-q"], ["git", "add", "."],
                              ["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "Fixture"]):
                subprocess.run(arguments, cwd=repo, capture_output=True, check=True)
            fixture = Path(__file__).parent / "fixtures/fake_cli.py"
            config_path = root / "council.json"
            config_path.write_text(json.dumps({"schema_version": 1, "participants": [
                seat(sys.executable),
                {"id": "seat-opencode", "type": "opencode", "version": "2.4.4", "model": "venice/kimi-k3-1-pro",
                 "command": [sys.executable, str(fixture), "opencode", str(root / "logs"), "ok"],
                 "auth": {"mode": "env", "env": "FIXTURE_VENICE"}},
                {"id": "seat-gemini", "type": "gemini", "version": "0.72.0", "model": "gemini-3.8-flash",
                 "command": [sys.executable, str(fixture), "gemini", str(root / "logs"), "ok"],
                 "auth": {"mode": "api_key", "env": "FIXTURE_GOOGLE"}},
            ]}))
            config = load_config(config_path)
            source_env = {"FIXTURE_VENICE": "fixture-venice-secret", "FIXTURE_GOOGLE": "fixture-google-secret",
                          "AGY_ADC_AUTH": "true", "GEMINI_API_KEY": "unselected-agy-secret"}
            check = preflight(config, source_env)
            self.assertEqual(check["participants"][0]["status"], "unavailable")
            self.assertEqual(check["participants"][0]["checks"]["policy_contract"], antigravity.CONTRACT_STATUS)
            result = run_council(config, question="Review the supplied file", mode="review", repo=repo,
                                 materials=[], diff_ref="HEAD", include=[], output=root / "run", source_env=source_env)
            self.assertEqual(result["status"], "partial")
            self.assertEqual(result["counts"], {"configured": 3, "answers": 2, "valid_reviews": 2})
            self.assertTrue(result["ranking"])
            self.assertTrue(all(item["ballots"] == 2 for item in result["ranking"]))
            self.assertEqual(result["stage1"][0]["attempts"], 0)
            self.assertNotIn("seat-antigravity", result["label_map"].values())
            self.assertEqual(result["fallbacks"], [])
            for artifact in (root / "run").glob("**/*"):
                if artifact.is_file():
                    text = artifact.read_text()
                    for secret in ("fixture-venice-secret", "fixture-google-secret", "unselected-agy-secret"):
                        self.assertNotIn(secret, text)


@unittest.skipUnless(os.environ.get("COUNCIL_NATIVE_AGY_COMMAND"),
                     "Set COUNCIL_NATIVE_AGY_COMMAND to an inspected official 1.5.23 binary for this platform")
class AntigravityNativeProbeTests(unittest.TestCase):
    def test_real_version_help_and_fail_closed_gate_without_a_prompt(self):
        command = json.loads(os.environ["COUNCIL_NATIVE_AGY_COMMAND"])
        participant = {**seat(), "command": command}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            inspected = antigravity.inspect_cli(participant, root / "inspect")
            self.assertEqual(inspected["version"], antigravity.VERSION)
            self.assertEqual(inspected["provider_calls"], 0)
            self.assertFalse(inspected["credentials_supplied"])
            with self.assertRaisesRegex(RouteError, "route unavailable"):
                antigravity.prepare(participant, 2, root, root / "prepare", {}, {})


if __name__ == "__main__":
    unittest.main()

"""Offline fail-closed tests and optional real agy version/help probes."""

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
from council_runtime.common import ProcessResult, RouteError
from council_runtime.config import load_config
from council_runtime.preflight import preflight
from council_runtime.runner import run_council


def seat(command="agy"):
    return {"id": "seat-antigravity", "type": "antigravity", "command": [command],
            "version": antigravity.VERSION, "model": "gemini-4-hydrogen-medium",
            "auth": {"mode": "google_subscription"}}


class AntigravityTests(unittest.TestCase):
    def test_explicit_native_model_version_and_subscription_contract(self):
        antigravity.validate(seat())
        cases = [("version", "1.5.16"), ("version", "latest"),
                 ("model", "auto"), ("model", "gemini-pro-orchestrator"),
                 ("model", "--model=other"), ("command", ["agy", "--settings", "{}"]),
                 ("command", ["sh", "agy"]), ("command", []),
                 ("auth", {"mode": "api_key", "env": "GEMINI_API_KEY"}),
                 ("auth", {"mode": "adc"}), ("auth", {"mode": "auto"}),
                 ("auth", {"mode": "google_subscription", "token": "SECRET"})]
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
                for stage in (1, 2, 3):
                    with self.assertRaisesRegex(RouteError, "Unrecognized Antigravity CLI build"):
                        antigravity.prepare(seat(str(cli)), stage, root, root / "state", {}, {})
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

    def test_verified_flags_still_do_not_authorize_tools_auth_or_billing(self):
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
                for stage in (1, 2, 3):
                    with self.assertRaisesRegex(RouteError, "zero-tool anonymous evaluation") as raised:
                        antigravity.prepare(seat("test-agy"), stage, root, root / f"state-{stage}",
                                            {"GEMINI_API_KEY": "DO_NOT_READ_KEY"},
                                            UnreadableEnvironment(HOME=str(original), GEMINI_API_KEY="DO_NOT_READ_KEY"))
                    self.assertNotIn("DO_NOT_READ", str(raised.exception))
            self.assertEqual(len(calls), 6)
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
                        antigravity.prepare(seat("test-agy"), 1, root, root / "state", {}, {})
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

    def test_json_status_is_diagnostic_not_permission_evidence(self):
        response = {"status": "SUCCESS", "response": "Answer with a private token", "conversation_id": "private-id"}
        self.assertEqual(antigravity.inspect_headless(json.dumps(response)),
                         {"status": "SUCCESS", "has_response": True, "has_error": False, "has_denied_actions": False})
        with self.assertRaisesRegex(RouteError, "does not verify"):
            antigravity.parse(json.dumps(response), seat()["model"], 2)
        for status in ("ERROR", "CANCELED", "INTERRUPTED", "INVALID", "WAITING", "RUNNING", "SUCCESS"):
            with self.subTest(status=status), self.assertRaises(RouteError) as raised:
                antigravity.parse(json.dumps({"status": status, "response": "", "error": "SECRET_TOKEN"}), seat()["model"], 1)
            self.assertNotIn("SECRET_TOKEN", str(raised.exception))
        for value in ("text", "[]", "{}", '{"status": [], "response": "x"}'):
            with self.subTest(value=value), self.assertRaises(RouteError):
                antigravity.inspect_headless(value)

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

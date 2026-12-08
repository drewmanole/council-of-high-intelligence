"""Session changes apply before route checks and do not change the base file."""

import contextlib
import copy
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import council
from council_runtime.common import RouteError
from council_runtime.config import apply_session_config, load_session_config, validate_config
from council_runtime.jobs import start_job
from test_config import cli_seat, valid_config


class SessionConfigTests(unittest.TestCase):
    def test_same_type_replaces_fields_and_merges_limit_keys(self):
        base = valid_config()
        base["limits"] = {"max_context_bytes": 5000, "max_prompt_bytes": 9000}
        base["participants"][0]["limits"] = {"max_context_bytes": 3000, "max_prompt_bytes": 4000}
        change = {"schema_version": 1, "limits": {"max_prompt_bytes": None},
                  "overflow_policy": "require_all", "participants": [
                      {"id": "seat-alpha", "model": "replacement", "auth": {"mode": "env", "env": "OTHER_KEY"},
                       "limits": {"max_prompt_bytes": 7000}}]}
        original, original_change = copy.deepcopy(base), copy.deepcopy(change)
        result = apply_session_config(base, change)
        self.assertEqual(base, original)
        self.assertEqual(change, original_change)
        self.assertEqual(result["participants"][0]["model"], "replacement")
        self.assertEqual(result["participants"][0]["auth"], {"mode": "env", "env": "OTHER_KEY"})
        self.assertEqual(result["participants"][0]["limits"],
                         {"max_context_bytes": 3000, "max_prompt_bytes": 7000})
        self.assertEqual(result["limits"]["max_context_bytes"], 5000)
        self.assertIsNone(result["limits"]["max_prompt_bytes"])
        self.assertEqual(result["overflow_policy"], "require_all")

    def test_auth_is_an_atomic_object(self):
        change = {"schema_version": 1, "participants": [{"id": "seat-alpha", "auth": {"mode": "env"}}]}
        with self.assertRaises(RouteError):
            apply_session_config(valid_config(), change)

    def test_provider_is_atomic_and_its_endpoint_identifies_a_route(self):
        base = valid_config()
        base["participants"] = [cli_seat("opencode"), cli_seat("opencode")]
        base["participants"][1]["id"] = "second-seat"
        provider = {"id": "venice", "package": "@opencode/ai/providers/venice",
                    "base_url": "https://other.invalid/v1"}
        base["participants"][1]["provider"] = provider
        self.assertEqual(validate_config(base)["participants"][1]["provider"], provider)
        change = {"schema_version": 1, "participants": [
            {"id": "second-seat", "provider": {"base_url": "https://third.invalid/v1"}}]}
        with self.assertRaises(RouteError):
            apply_session_config(base, change)

    def test_type_change_requires_a_full_route_and_does_not_inherit_fields(self):
        change = {"schema_version": 1, "participants": [{
            "id": "seat-alpha", "type": "gemini", "model": "replacement",
            "command": ["/missing/uninvoked/gemini"],
            "auth": {"mode": "oauth", "credentials_file": "~/.gemini/oauth_creds.json"}}]}
        result = apply_session_config(valid_config(), change)
        self.assertEqual(result["participants"][0], change["participants"][0])
        del change["participants"][0]["auth"]
        with self.assertRaises(RouteError):
            apply_session_config(valid_config(), change)

    def test_route_validation_occurs_after_session_changes(self):
        base = valid_config()
        base["participants"][0]["base_url"] = "invalid endpoint"
        result = apply_session_config(base, {"schema_version": 1, "participants": [
            {"id": "seat-alpha", "base_url": "https://other.invalid/v1"}]})
        self.assertEqual(result["participants"][0]["base_url"], "https://other.invalid/v1")

    def test_unknown_duplicate_and_malformed_session_fields_fail(self):
        cases = [None, [], {}, {"schema_version": True}, {"schema_version": 1, "extra": 2},
                 {"schema_version": 1, "participants": {}},
                 {"schema_version": 1, "participants": [{"id": "missing"}]},
                 {"schema_version": 1, "participants": [{"id": "seat-alpha"}, {"id": "seat-alpha"}]},
                 {"schema_version": 1, "overflow_policy": "ignore"}]
        for change in cases:
            with self.subTest(change=change), self.assertRaises(RouteError):
                apply_session_config(valid_config(), change)

    def test_limit_defaults_and_scope_are_explicit(self):
        result = validate_config(valid_config())
        self.assertEqual(result["limits"]["max_context_bytes"], 1_000_000)
        self.assertEqual(result["limits"]["max_output_bytes"], 4 * 1024 * 1024)
        self.assertIsNone(result["limits"]["max_prompt_bytes"])
        self.assertIsNone(result["limits"]["max_input_tokens"])
        for field in ("max_prompt_bytes", "max_input_tokens"):
            for value in (1, None):
                base = valid_config()
                base["limits"] = {field: value}
                self.assertEqual(validate_config(base)["limits"][field], value)
            for value in (True, 0, -1, 1.5, "100"):
                base = valid_config()
                base["limits"] = {field: value}
                with self.subTest(field=field, value=value), self.assertRaises(RouteError):
                    validate_config(base)
        for field in ("max_file_bytes", "max_snapshot_bytes"):
            base = valid_config()
            base["participants"][0]["limits"] = {field: 5000}
            with self.assertRaises(RouteError):
                validate_config(base)

    def test_files_are_read_strictly_and_base_bytes_do_not_change(self):
        with tempfile.TemporaryDirectory() as temporary:
            base, session = Path(temporary) / "base.json", Path(temporary) / "session.json"
            original = json.dumps(valid_config(), indent=2).encode()
            base.write_bytes(original)
            change = {"schema_version": 1, "participants": [{"id": "seat-alpha", "model": "replacement"}]}
            session.write_text(json.dumps(change), encoding="utf-8")
            result, provenance = load_session_config(base, session)
            self.assertEqual(provenance, change)
            self.assertEqual(result["participants"][0]["model"], "replacement")
            self.assertEqual(base.read_bytes(), original)
            for text in ('{"schema_version":1,"schema_version":1}',
                         '{"schema_version":1,"limits":{"max_prompt_bytes":NaN}}',
                         '{"schema_version":1,"limits":{"max_prompt_bytes":1e999}}'):
                for target in (base, session):
                    base.write_bytes(original)
                    session.write_text(json.dumps(change), encoding="utf-8")
                    target.write_text(text, encoding="utf-8")
                    with self.subTest(target=target.name, text=text), self.assertRaises(RouteError):
                        load_session_config(base, session)

    def test_cli_passes_effective_config_and_session_provenance(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            base, session, question = root / "base.json", root / "session.json", root / "question.txt"
            base.write_text(json.dumps(valid_config()), encoding="utf-8")
            change = {"schema_version": 1, "participants": [{"id": "seat-alpha", "model": "replacement"}]}
            session.write_text(json.dumps(change), encoding="utf-8")
            question.write_text("Compare the supplied options.", encoding="utf-8")
            for command, operation, result in (
                ("preflight", "preflight", {"status": "ready"}),
                ("start", "start_job", {"start_exit_code": 0}),
                ("run", "run_council", {"status": "complete", "pipeline_status": "awaiting_chairman",
                                         "chairman": {"status": "awaiting_codex"}, "counts": {}}),
            ):
                args = ["council.py", command, "--config", str(base), "--session-config", str(session)]
                if command != "preflight":
                    args += ["--mode", "architecture", "--question-file", str(question), "--output", str(root / "run")]
                with (self.subTest(command=command), patch.object(sys, "argv", args),
                      patch.object(council, operation, return_value=result) as invoke,
                      patch.object(council, "collection_exit_code", return_value=0),
                      contextlib.redirect_stdout(io.StringIO())):
                    self.assertEqual(council.main(), 0)
                self.assertEqual(invoke.call_args.args[0]["participants"][0]["model"], "replacement")
                self.assertEqual(invoke.call_args.kwargs["session_overrides"], change)

    def test_detached_launch_saves_private_effective_config_and_provenance(self):
        change = {"schema_version": 1, "participants": [{"id": "seat-alpha", "model": "replacement"}]}
        selected = apply_session_config(valid_config(), change)
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "run"
            with patch("council_runtime.jobs.subprocess.Popen", side_effect=OSError("Cannot start fixture")):
                receipt = start_job(selected, question="Compare the supplied options.", mode="architecture",
                                    repo=None, materials=[], diff_ref=None, include=[], output=output,
                                    source_env={}, session_overrides=change)
            self.assertEqual(receipt["job_status"], "failed")
            self.assertEqual(json.loads((output / "config.json").read_text()), selected)
            self.assertEqual(json.loads((output / "launch.json").read_text())["session_overrides"], change)
            self.assertEqual((output / "launch.json").stat().st_mode & 0o777, 0o600)


if __name__ == "__main__":
    unittest.main()

"""Test the Codex CLI route without a provider request."""

from __future__ import annotations

import base64
import io
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from contextlib import nullcontext

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from council_runtime import codex_exec, codex_probe, compatibility, runner
from council_runtime.common import RouteError, clean_environment, write_private


EXAMPLE_MODEL = "fixture-codex-model"


class CodexExecTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.root = Path(root.name)
        compatibility = {"version": "0.174.0", "binary_sha256": "checked-build",
                         "compatibility": {"status": "verified", "cached": False}}
        check = patch("council_runtime.compatibility.ensure", return_value=compatibility)
        self.ensure = check.start()
        self.addCleanup(check.stop)
        guard = patch("council_runtime.compatibility.execution_guard", side_effect=lambda _metadata: nullcontext())
        guard.start()
        self.addCleanup(guard.stop)
        self.auth = self.root / "original.json"
        self.participant = {
            "id": "seat-codex",
            "type": "codex_exec",
            "model": EXAMPLE_MODEL,
            "reasoning_effort": codex_exec.EFFORT,
            "version": '0.173.0',
            "command": ["/fixture/codex"],
            "auth": {"mode": "chatgpt_file", "path": str(self.auth)},
            "timeout_seconds": 60,
        }

    def login(self, seconds=600):
        payload = base64.urlsafe_b64encode(json.dumps({"exp": int(time.time()) + seconds}).encode()).decode()
        return {
            "auth_mode": "chatgpt", "last_refresh": "2026-12-03T00:00:00Z",
            "tokens": {"access_token": f"header.{payload}.signature",
                       "id_token": "fixture-identity", "account_id": "fixture-account",
                       "refresh_token": "fixture-refresh"},
        }

    def test_login_must_be_private_current_and_chatgpt_only(self):
        write_private(self.auth, json.dumps(self.login(seconds=1)))
        with self.assertRaisesRegex(RouteError, "near expiry"):
            codex_exec._read_login(self.auth, 120)
        source = self.login()
        write_private(self.auth, json.dumps(source))
        self.auth.chmod(0o644)
        with self.assertRaisesRegex(RouteError, "private ChatGPT login"):
            codex_exec._read_login(self.auth, 120)
        source["OPENAI_API_KEY"] = "fixture-key"
        write_private(self.auth, json.dumps(source))
        with self.assertRaisesRegex(RouteError, "private ChatGPT login"):
            codex_exec._read_login(self.auth, 120)

    def test_both_stages_use_an_empty_workspace_and_transient_login(self):
        original = json.dumps(self.login())
        write_private(self.auth, original)
        snapshot = self.root / "snapshot"
        snapshot.mkdir()
        (snapshot / "snapshot.txt").write_text("fixture")
        model = {"slug": EXAMPLE_MODEL, "supported_reasoning_levels": [{"effort": codex_exec.EFFORT}],
                 "tool_mode":"code_mode_only", "shell_type":"unified_exec", "supports_search_tool": True}
        local_outputs = [
            SimpleNamespace(status="ok", stdout=json.dumps({"models": [model]})),
        ] * 2
        with (patch.object(runner, "resolve_command", return_value=["/fixture/codex"]),
              patch.object(codex_exec, "_copy_binary", return_value=Path("/fixture/codex")),
              patch.object(codex_exec, "run_process", side_effect=local_outputs)):
            for stage in (1, 2):
                _, prepared = runner._prepare(self.participant, stage, self.root, snapshot, {}, "fixture",
                                              prompt_bytes=0)
                self.assertIsNotNone(prepared)
                self.assertEqual(list(prepared.cwd.iterdir()), [])
                isolated = Path(prepared.env["CODEX_HOME"])
                auth_json = isolated / "auth.json"
                self.assertFalse(auth_json.exists())
                with self.assertRaisesRegex(RuntimeError, "fixture"):
                    with prepared.execution_guard():
                        self.assertEqual(os.stat(auth_json).st_mode & 0o777, 0o600)
                        self.assertEqual(json.loads(auth_json.read_text())["tokens"]["refresh_token"], "")
                        raise RuntimeError("fixture")
                self.assertFalse(auth_json.exists())
                selected, = json.loads((isolated / "council-models.json").read_text())["models"]
                self.assertEqual(selected["tool_mode"], "direct")
                self.assertEqual(selected["shell_type"], "disabled")
                self.assertFalse(selected["supports_search_tool"])
                self.assertIsNone(selected["multi_agent_version"])
                self.assertTrue(selected["node_repl_disabled"])
        self.assertEqual(self.auth.read_text(), original)

    def test_live_search_keeps_shell_and_tool_lookup_disabled_and_passes_audit_contract(self):
        write_private(self.auth, json.dumps(self.login()))
        self.participant["web_search"] = True
        model = {"slug": EXAMPLE_MODEL, "supported_reasoning_levels": [{"effort": codex_exec.EFFORT}],
                 "tool_mode": "code_mode_only", "shell_type": "unified_exec", "supports_search_tool": False}
        workspace = self.root / "workspace"
        workspace.mkdir()
        state = self.root / "state"
        state.mkdir()
        with (patch.object(codex_exec, "_copy_binary", return_value=Path("/fixture/codex")),
              patch.object(codex_exec, "run_process", side_effect=[
                        SimpleNamespace(status="ok", stdout=json.dumps({"models": [model]})),
              ])):
            prepared = codex_exec.prepare(self.participant, 1, workspace, state, {}, {})
        selected, = json.loads((Path(prepared.env["CODEX_HOME"]) / "council-models.json").read_text())["models"]
        self.assertFalse(selected["supports_search_tool"])
        self.assertEqual(selected["shell_type"], "disabled")
        self.assertIn("--web-search", prepared.argv)
        self.assertEqual(prepared.metadata["web_search"], "live")
        event = {"tool": "web_search", "id": "web-1", "status": "completed", "query": "Fees",
                 "action": {"type": "openPage", "url": "https://example.org/fees"}}
        response = {"model": EXAMPLE_MODEL, "reasoning_effort": "high", "text": "Answer",
                    "web_events": [event]}
        self.assertEqual(prepared.parse_response(json.dumps(response), EXAMPLE_MODEL, 1).tools, [event])
        for change in ({"status": "failed"}, {"path": "outside"}, {"tool": "exec_command"}):
            with self.subTest(change=change), self.assertRaises(RouteError):
                prepared.parse_response(json.dumps({**response, "web_events": [{**event, **change}]}),
                                        EXAMPLE_MODEL, 1)
        with self.assertRaises(RouteError):
            codex_exec.parse(json.dumps(response), EXAMPLE_MODEL, 1)

    def test_configured_models_keep_their_explicit_route(self):
        write_private(self.auth, json.dumps(self.login()))
        for model in ("fixture-model-alpha", "different-model-beta"):
            with self.subTest(model=model):
                participant = {**self.participant, "model": model, "web_search": True}
                codex_exec.validate(participant)
                workspace = self.root / model
                workspace.mkdir()
                state = self.root / (model + "-state")
                state.mkdir()
                bundled = {"slug": model, "supported_reasoning_levels": [{"effort": "high"}]}
                with (patch.object(codex_exec, "_copy_binary", return_value=Path("/fixture/codex")),
                      patch.object(codex_exec, "run_process", side_effect=[
                                        SimpleNamespace(status="ok", stdout=json.dumps({"models": [bundled]})),
                      ])):
                    prepared = codex_exec.prepare(participant, 1, workspace, state, {}, {})
                catalog, = json.loads((Path(prepared.env["CODEX_HOME"]) / "council-models.json").read_text())["models"]
                self.assertEqual(catalog["slug"], model)
                self.assertEqual(prepared.metadata["model"], model)
                self.assertEqual(prepared.argv[4], model)
                result = {"model": model, "reasoning_effort": "high", "text": "Answer", "web_events": []}
                self.assertEqual(prepared.parse_response(json.dumps(result), model, 1).observed_models, [model])
                with self.assertRaises(RouteError):
                    prepared.parse_response(json.dumps(result), "unsupported-model", 1)

    def test_invalid_model_names_and_missing_catalog_models_are_rejected(self):
        for model in (None, "", "with whitespace", "bad\x00model", "x" * 201, "\ud800"):
            with self.subTest(model=repr(model)), self.assertRaises(RouteError):
                codex_exec.validate({**self.participant, "model": model})
        home = self.root / "catalog-home"
        home.mkdir()
        output = SimpleNamespace(status="ok", stdout=json.dumps({"models": [
            {"slug": "other-model", "supported_reasoning_levels": [{"effort": "high"}]}
        ]}))
        with patch.object(codex_exec, "run_process", return_value=output):
            with self.assertRaisesRegex(RouteError, "did not confirm"):
                codex_exec._write_tool_policy(Path("/fixture/codex"), home, self.root, {}, "missing-model")
        self.assertFalse((home / "council-models.json").exists())

    def test_selected_effort_is_preserved_in_both_stages_and_cache_profile(self):
        write_private(self.auth, json.dumps(self.login()))
        for stage, effort in ((1, "medium"), (2, "xhigh")):
            participant = {**self.participant, "reasoning_effort": effort}
            workspace, state = self.root / f"effort-{stage}", self.root / f"state-{stage}"
            workspace.mkdir()
            state.mkdir()
            bundled = {"slug": EXAMPLE_MODEL, "context_window": 123456,
                       "supported_reasoning_levels": [{"effort": "medium"}, {"effort": "xhigh"}]}
            with (patch.object(codex_exec, "_copy_binary", return_value=Path("/fixture/codex")),
                  patch.object(codex_exec, "run_process", return_value=SimpleNamespace(
                      status="ok", stdout=json.dumps({"models": [bundled]}))),
                  patch.object(codex_probe, "probe") as probe):
                prepared = codex_exec.prepare(participant, stage, workspace, state, {}, {})
                self.ensure.call_args.kwargs["probe"]()
                self.assertEqual(probe.call_args.kwargs["effort"], effort)
            self.assertEqual(prepared.argv[5], effort)
            self.assertEqual(prepared.metadata["reasoning_effort"], effort)
            self.assertEqual(prepared.metadata["model_capabilities"], {
                "source": "bundled_catalog", "supported_reasoning_levels": ["medium", "xhigh"],
                "context_window_tokens": 123456})
            self.assertEqual(self.ensure.call_args.kwargs["profile"]["reasoning_effort"], effort)
            response = {"model": EXAMPLE_MODEL, "reasoning_effort": effort, "text": "Answer"}
            self.assertEqual(prepared.parse_response(json.dumps(response), EXAMPLE_MODEL, stage).text, "Answer")
            with self.assertRaises(RouteError):
                prepared.parse_response(json.dumps({**response, "reasoning_effort": "high"}), EXAMPLE_MODEL, stage)

    def test_effort_requires_an_explicit_identifier_and_catalog_support(self):
        for effort in (None, "", "bad effort", "bad\n", 4, "x" * 201):
            with self.subTest(effort=effort), self.assertRaises(RouteError):
                codex_exec.validate({**self.participant, "reasoning_effort": effort})
        codex_exec.validate({**self.participant, "reasoning_effort": "future_effort-2"})
        codex_exec.validate({**self.participant, "reasoning_effort": "Future/Effort.2"})
        home = self.root / "unsupported-effort"
        home.mkdir()
        catalog = {"models": [{"slug": EXAMPLE_MODEL, "supported_reasoning_levels": [{"effort": "high"}]}]}
        with patch.object(codex_exec, "run_process", return_value=SimpleNamespace(status="ok", stdout=json.dumps(catalog))):
            with self.assertRaisesRegex(RouteError, "did not confirm"):
                codex_exec._write_tool_policy(Path("/fixture/codex"), home, self.root, {}, EXAMPLE_MODEL, effort="medium")
            capabilities = codex_exec._write_tool_policy(Path("/fixture/codex"), home, self.root, {}, EXAMPLE_MODEL)
        self.assertNotIn("context_window_tokens", capabilities)

    def test_native_probe_passes_selected_effort_to_child(self):
        workspace = self.root / "native-effort"
        workspace.mkdir()
        server = SimpleNamespace(effort="medium")
        result = SimpleNamespace(status="ok", stdout="{}")
        with (patch.object(codex_probe, "_fixture_config", return_value={}),
              patch.object(compatibility, "offline_command", side_effect=lambda command: command),
              patch.object(codex_probe, "run_process", return_value=result) as run,
              patch.object(codex_probe, "_inspect")):
            codex_probe._exercise(Path("/fixture/codex"), EXAMPLE_MODEL, 2, False, False,
                                  self.root, workspace, {}, server, None)
        self.assertEqual(run.call_args.args[0][-1], "medium")

    def test_native_probe_keeps_safe_failure_details_without_raw_stderr(self):
        diagnostic = {"error_code": "unsupported_event", "error_details": {
            "check": "notification_method", "method": "item/futureOperation", "phase": "collect",
            "token": "PRIVATE_TEST_CREDENTIAL", "command": "PRIVATE_TEST_COMMAND"}}
        result = SimpleNamespace(status="process_error", stdout="PRIVATE_TEST_STDOUT", stderr=json.dumps(diagnostic))
        workspace = self.root / "native-diagnostic"
        workspace.mkdir()
        with (patch.object(codex_probe, "_fixture_config", return_value={}),
              patch.object(compatibility, "offline_command", side_effect=lambda command: command),
              patch.object(codex_probe, "run_process", return_value=result)):
            with self.assertRaises(RouteError) as caught:
                codex_probe._exercise(Path("/fixture/codex"), EXAMPLE_MODEL, 1, False, False,
                                      self.root, workspace, {}, SimpleNamespace(effort="high"), None)
        message = str(caught.exception)
        self.assertIn("error_code=unsupported_event", message)
        self.assertIn("check=notification_method", message)
        self.assertIn("method=item/futureOperation", message)
        self.assertNotIn("PRIVATE_TEST", message)

    def test_native_probe_failure_fallback_does_not_echo_unstructured_or_oversized_output(self):
        invalid = ["PRIVATE_TEST_CREDENTIAL", "x" * (codex_probe.MAX_DIAGNOSTIC_BYTES + 1),
                   '{"error_code":"PRIVATE_TEST_CREDENTIAL","error_details":{}}']
        for stderr in invalid:
            result = SimpleNamespace(status="process_error", stderr=stderr)
            with self.subTest(stderr=stderr[:40]), self.assertRaises(RouteError) as caught:
                codex_probe._native_failure(result, 2, True, True)
            self.assertIn("error_code=process_error", str(caught.exception))
            self.assertNotIn("PRIVATE_TEST", str(caught.exception))
        with self.assertRaisesRegex(RouteError, "error_code=timeout"):
            codex_probe._native_failure(SimpleNamespace(status="timeout", stderr=""), 1, False, False)

    def test_native_probe_emits_only_filtered_json_worker_diagnostics(self):
        error = codex_probe.codex_worker.WorkerError("unsupported_event", method="item/futureOperation", check="notification_method")
        error.error_details["token"] = "PRIVATE_TEST_CREDENTIAL"
        with (patch.object(codex_probe, "_collect_native", side_effect=error),
              patch.object(sys, "stderr", io.StringIO()) as stderr):
            self.assertEqual(codex_probe.main(), 1)
        diagnostic = json.loads(stderr.getvalue())
        self.assertEqual(diagnostic["error_code"], "unsupported_event")
        self.assertEqual(diagnostic["error_details"]["method"], "item/futureOperation")
        self.assertNotIn("PRIVATE_TEST", stderr.getvalue())
        with (patch.object(codex_probe, "_collect_native", side_effect=RouteError("PRIVATE_TEST_CREDENTIAL")),
              patch.object(sys, "stderr", io.StringIO()) as stderr):
            self.assertEqual(codex_probe.main(), 1)
        self.assertEqual(json.loads(stderr.getvalue())["error_details"], {"check": "native_route"})
        self.assertNotIn("PRIVATE_TEST", stderr.getvalue())

    def test_signature_failure_stops_before_compatibility_or_login(self):
        workspace, state = self.root / "signature-workspace", self.root / "signature-state"
        workspace.mkdir()
        state.mkdir()
        with (patch.object(codex_exec, "_copy_binary", side_effect=RouteError("Signature verification failed.")),
              patch.object(codex_exec, "_read_login") as login):
            with self.assertRaisesRegex(RouteError, "Signature verification"):
                codex_exec.prepare(self.participant, 1, workspace, state, {}, {})
        self.ensure.assert_not_called()
        login.assert_not_called()

    def test_copy_keeps_signature_verification_without_a_version_allowlist(self):
        workspace, state = self.root / "copy-workspace", self.root / "copy-state"
        workspace.mkdir()
        state.mkdir()
        source = self.root / "unsigned"
        source.write_bytes(b"test binary")
        outputs = [SimpleNamespace(status="ok"), SimpleNamespace(status="process_error")]
        with (patch.object(codex_exec.platform, "system", return_value="Darwin"),
              patch.object(codex_exec.platform, "machine", return_value="arm64"),
              patch.object(codex_exec, "run_process", side_effect=outputs) as run):
            with self.assertRaisesRegex(RouteError, "signature verification"):
                codex_exec._copy_binary(source, state, workspace, {})
        signature = run.call_args_list[-1].args[0]
        self.assertEqual(signature[:3], ["/usr/bin/codesign", "--verify", "--strict"])
        self.assertIn("2DC432GLL2", signature[3])

    def test_response_requires_the_exact_model_and_effort(self):
        result = {"model": EXAMPLE_MODEL, "reasoning_effort": codex_exec.EFFORT, "text": "Fixture answer."}
        self.assertEqual(codex_exec.parse(json.dumps(result), EXAMPLE_MODEL, 1).text, "Fixture answer.")
        with self.assertRaisesRegex(RouteError, "different model"):
            codex_exec.parse(json.dumps({**result, "reasoning_effort": "medium"}), EXAMPLE_MODEL, 2)

    def test_failure_diagnostics_keep_legacy_codes_and_safe_details(self):
        for legacy, code in (("protocol", "protocol_error"), ("policy", "policy_violation"), ("quota", "quota")):
            with self.subTest(legacy=legacy):
                self.assertEqual(codex_exec.decode_failure(legacy), {"error_code": code, "error_details": {}})
                self.assertNotIn("could not complete", codex_exec.describe_failure("", legacy, "process_error"))
        diagnostic = {"error_code": "unsupported_event", "error_details": {
            "phase": "collect", "method": "item/newNotification", "item_type": "futureItem",
            "check": "notification_method", "command": "secret", "tool": "unsafe\nsecret"}}
        decoded = codex_exec.decode_failure(json.dumps(diagnostic))
        self.assertEqual(set(decoded["error_details"]), {"phase", "method", "item_type", "check"})
        message = codex_exec.describe_failure("", json.dumps(diagnostic), "process_error")
        self.assertIn("does not support", message)
        self.assertIn("method=item/newNotification", message)
        self.assertNotIn("secret", message)
        for text in ("private stderr", '{"error_code":"unknown","error_details":{}}',
                     '{"error_code":[],"error_details":{}}', '{"error_code":"policy_violation"}'):
            with self.subTest(text=text):
                self.assertEqual(codex_exec.decode_failure(text), {})
        self.assertEqual(codex_exec.describe_failure("", "policy", "timeout"),
                         "The Codex request reached its time limit.")
        journal_failure = json.dumps({"error_code": "journal_invalid_event", "error_details": {"check": "schema"}})
        self.assertEqual(codex_exec.decode_failure(journal_failure)["error_code"], "journal_invalid_event")
        self.assertIn("journal event", codex_exec.describe_failure("", journal_failure, "process_error"))

    def test_prepare_passes_the_private_event_journal_contract_in_both_rounds(self):
        write_private(self.auth, json.dumps(self.login()))
        workspace = self.root / "journal-workspace"
        workspace.mkdir()
        for stage in (1, 2):
            state = self.root / f"journal-state-{stage}"
            state.mkdir()
            path = state / "events.jsonl"
            with (patch.object(codex_exec, "_copy_binary", return_value=Path("/fixture/codex")),
                  patch.object(codex_exec, "run_process", return_value=SimpleNamespace(status="ok", stdout="codex-cli 0.173.0")),
                  patch.object(codex_exec, "_write_tool_policy")):
                prepared = codex_exec.prepare(self.participant, stage, workspace, state, {}, {},
                                              event_log_path=path, event_limit=65536)
            self.assertEqual(prepared.env["COUNCIL_CODEX_EVENT_LOG"], str(path))
            self.assertEqual(prepared.env["COUNCIL_CODEX_EVENT_LIMIT"], "65536")
            self.assertEqual(prepared.env["COUNCIL_CODEX_PARTICIPANT_ID"], self.participant["id"])
            self.assertEqual(prepared.metadata["event_log_path"], str(path))
            self.assertEqual(prepared.metadata["event_limit"], 65536)

    def test_file_mode_stages_only_the_selected_source_manifest(self):
        original = json.dumps(self.login())
        write_private(self.auth, original)
        workspace = self.root / "workspace"
        workspace.mkdir()
        (workspace / "one.md").write_text("Fixture\n", encoding="utf-8")
        files = {"M001": "one.md"}
        for stage in (1, 2):
            state = self.root / f"stage-{stage}"
            state.mkdir()
            with (patch.object(codex_exec, "_copy_binary", return_value=Path("/fixture/codex")),
                  patch.object(codex_exec, "run_process", return_value=SimpleNamespace(status="ok", stdout="codex-cli 0.173.0")),
                  patch.object(codex_exec, "_write_tool_policy")):
                prepared = codex_exec.prepare(self.participant, stage, workspace, state, {}, {}, source_files=files)
            manifest = Path(prepared.argv[-1])
            self.assertEqual(manifest.parent, state)
            self.assertEqual(json.loads(manifest.read_text()), files)
            self.assertEqual(prepared.metadata["context_scope"], "selected_sources")
            self.assertEqual(prepared.metadata["environment_access"], "disabled")
            with prepared.execution_guard():
                self.assertTrue((Path(prepared.env["CODEX_HOME"]) / "auth.json").is_file())
            self.assertFalse((Path(prepared.env["CODEX_HOME"]) / "auth.json").exists())
        (workspace / "unselected.md").write_text("Outside\n", encoding="utf-8")
        with patch.object(codex_exec, "_copy_binary") as copy_cli:
            with self.assertRaisesRegex(RouteError, "does not match the selected sources"):
                codex_exec.prepare(self.participant, 1, workspace, state, {}, {}, source_files=files)
            copy_cli.assert_not_called()
        self.assertEqual(self.auth.read_text(), original)

    def test_file_mode_parses_safe_read_events_only(self):
        files = {"M001": "one.md"}
        event = {"source_id": "M001", "status": "completed", "start_line": 2, "end_line": 3}
        result = {"model": EXAMPLE_MODEL, "reasoning_effort": codex_exec.EFFORT, "text": "Fixture answer.",
                  "source_reads": [event]}
        self.assertEqual(codex_exec.parse(json.dumps(result), EXAMPLE_MODEL, 2, source_files=files).tools, [event])
        for changes in ({"source_id": "outside"}, {"start_line": 4}, {"end_line": True}, {"path": "private"}):
            with self.subTest(changes=changes), self.assertRaises(RouteError):
                codex_exec.parse(json.dumps({**result, "source_reads": [{**event, **changes}]}),
                                 EXAMPLE_MODEL, 1, source_files=files)


@unittest.skipUnless(os.environ.get("COUNCIL_CODEX_TEST_BIN"), "Set COUNCIL_CODEX_TEST_BIN for native local checks")
class NativeCodexCompatibilityTests(unittest.TestCase):
    def test_native_policy_in_both_rounds_and_context_modes(self):
        binary = Path(os.environ["COUNCIL_CODEX_TEST_BIN"])
        model = os.environ.get("COUNCIL_CODEX_TEST_MODEL", "gpt-6-astra")
        for stage in (1, 2):
            for files, web in ((False, False), (False, True), (True, False), (True, True)):
                with self.subTest(stage=stage, files=files, web=web):
                    result = codex_probe.exercise(binary, model, stage, source_mode=files, web_search=web)
                    self.assertEqual(result["status"], "verified")

    def test_native_signed_copy_ignores_legacy_version_and_caches_checked_build(self):
        with tempfile.TemporaryDirectory(prefix="council-codex-prepare-") as temporary:
            root = Path(temporary).resolve()
            auth = root / "fixture-auth.json"
            payload = base64.urlsafe_b64encode(json.dumps({"exp": int(time.time()) + 3600}).encode()).decode()
            write_private(auth, json.dumps({"auth_mode": "chatgpt", "last_refresh": "2026-12-08T00:00:00Z",
                "tokens": {"access_token": "header." + payload + ".fixture", "id_token": "fixture-identity",
                           "account_id": "fixture-account", "refresh_token": ""}}))
            participant = {"id": "native-codex", "type": "codex_exec", "command": [os.environ["COUNCIL_CODEX_TEST_BIN"]],
                           "version": "0.173.0", "model": os.environ.get("COUNCIL_CODEX_TEST_MODEL", "gpt-6-astra"),
                           "reasoning_effort": "high", "web_search": True,
                           "auth": {"mode": "chatgpt_file", "path": str(auth)}}
            checked = []
            for stage in (1, 2):
                workspace, state = root / f"workspace-{stage}", root / f"state-{stage}"
                workspace.mkdir()
                env = clean_environment(state, participant["command"])
                plan = codex_exec.prepare(participant, stage, workspace, state, env, {"HOME": str(root)})
                self.assertNotIn("configured_version", plan.metadata)
                self.assertNotIn("warnings", plan.metadata)
                self.assertEqual(plan.metadata["model"], participant["model"])
                self.assertEqual(plan.metadata["compatibility"]["status"], "verified")
                with plan.execution_guard():
                    self.assertTrue((Path(plan.env["CODEX_HOME"]) / "auth.json").is_file())
                self.assertFalse((Path(plan.env["CODEX_HOME"]) / "auth.json").exists())
                checked.append(plan.metadata)
            self.assertFalse(checked[0]["compatibility"]["cached"])
            self.assertTrue(checked[1]["compatibility"]["cached"])
            self.assertEqual(checked[0]["binary_sha256"], checked[1]["binary_sha256"])

    def test_native_unsigned_binary_is_rejected(self):
        with tempfile.TemporaryDirectory(prefix="council-codex-unsigned-") as temporary:
            root = Path(temporary).resolve()
            workspace, state = root / "workspace", root / "state"
            workspace.mkdir()
            state.mkdir()
            source = root / "unsigned"
            source.write_text("#!/bin/sh\nexit 0\n")
            source.chmod(0o700)
            with self.assertRaisesRegex(RouteError, "signature verification"):
                codex_exec._copy_binary(source, state, workspace, clean_environment(state, [str(source)]))

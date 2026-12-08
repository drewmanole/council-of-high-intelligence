"""Test the Antigravity adapter offline and run optional version and help probes."""

import hashlib
import http.client
from contextlib import nullcontext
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
from council_runtime import antigravity, antigravity_probe, compatibility
from council_runtime.common import CollectionCancelled, ProcessResult, RouteError
from council_runtime.config import load_config
from council_runtime.preflight import preflight
from council_runtime.runner import run_council


def seat(command="agy", *, profile_home=None):
    auth = {"mode": "google_subscription"}
    if profile_home is not None:
        auth["profile_home"] = str(profile_home)
    return {"id": "seat-antigravity", "type": "antigravity", "command": [command],
            "model": "claude-fixture-reasoning", "auth": auth}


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
    def test_explicit_native_model_and_subscription_contract(self):
        antigravity.validate(seat())
        antigravity.validate(seat(profile_home="/private/profile"))
        antigravity.validate(seat(profile_home="~/profile"))
        antigravity.validate({**seat(), "version": "9.20.7"})
        cases = [("model", "auto"), ("model", "gemini-pro-orchestrator"),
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

    def test_script_that_claims_a_version_is_not_a_native_executable(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cli = root / "source"
            cli.write_text("#!/bin/sh\necho 9.20.7\n")
            with patch.object(antigravity, "run_process", side_effect=AssertionError("No executable may start")):
                with self.assertRaisesRegex(RouteError, "native Antigravity executable"):
                    antigravity._copy_verified_probe(cli, root / "copy")

    def test_google_signature_is_required_for_a_private_macos_copy(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source"
            source.write_bytes(b"\xcf\xfa\xed\xfeFixture native executable")
            with patch.object(antigravity.platform, "system", return_value="Darwin"), \
                    patch.object(antigravity, "run_process", return_value=ProcessResult("", "", 0, "ok", 0)) as verify:
                digest = antigravity._copy_verified_probe(source, root / "copy")
            self.assertEqual(digest, hashlib.sha256(source.read_bytes()).hexdigest())
            argv = verify.call_args.args[0]
            self.assertEqual(argv[:4], ["/usr/bin/codesign", "--verify", "--strict", "--test-requirement"])
            self.assertIn(antigravity.GOOGLE_TEAM_ID, argv[4])
            self.assertEqual(Path(argv[-1]).read_bytes(), source.read_bytes())
            with patch.object(antigravity.platform, "system", return_value="Darwin"), \
                    patch.object(antigravity, "run_process", return_value=ProcessResult("", "PRIVATE_DIAGNOSTIC", 1, "process_error", 0)):
                with self.assertRaisesRegex(RouteError, "valid Google signature") as raised:
                    antigravity._copy_verified_probe(source, root / "bad-copy")
            self.assertNotIn("PRIVATE_DIAGNOSTIC", str(raised.exception))

    def test_linux_copy_identifies_a_new_native_build_without_an_allowlist(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source"
            source.write_bytes(b"\x7fELFNew selected native build")
            with patch.object(antigravity.platform, "system", return_value="Linux"):
                digest = antigravity._copy_verified_probe(source, root / "copy")
            self.assertEqual(digest, hashlib.sha256(source.read_bytes()).hexdigest())
            self.assertEqual((root / "copy").stat().st_mode & 0o777, 0o500)

    def test_inspection_uses_the_private_copy_and_observed_version(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source"
            contents = b"\x7fELFFixture executable"
            source.write_bytes(contents)
            calls = []
            def version(command, state, cancel_event):
                source.write_bytes(b"\x7fELFUpdated executable")
                self.assertEqual(Path(command[0]).read_bytes(), contents)
                calls.append(command)
                return "9.20.7"
            help_text = "\n".join("  " + flag + "  option" for flag in antigravity.REQUIRED_FLAGS)
            with patch.object(antigravity.platform, "system", return_value="Linux"), \
                    patch.object(compatibility, "_version", side_effect=version), \
                    patch.object(compatibility, "offline_command", side_effect=lambda argv: argv), \
                    patch.object(antigravity, "run_process", return_value=ProcessResult(help_text, "", 0, "ok", 0)) as help_call:
                inspected = antigravity.inspect_cli(seat(str(source)), root / "state")
            self.assertEqual(inspected["version"], "9.20.7")
            self.assertEqual(inspected["binary_sha256"], hashlib.sha256(contents).hexdigest())
            self.assertFalse(inspected["credentials_supplied"])
            self.assertEqual(help_call.call_args.args[0], [*calls[0], "--help"])
            self.assertFalse(list((root / "state").iterdir()))

    def test_missing_flags_fail_without_echoing_private_diagnostics(self):
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(antigravity, "_copy_verified_probe", return_value="fixture"), \
                patch.object(compatibility, "_version", return_value="9.20.7"), \
                patch.object(compatibility, "offline_command", side_effect=lambda argv: argv), \
                patch.object(antigravity, "run_process", return_value=ProcessResult("", "PRIVATE_DIAGNOSTIC", 0, "ok", 0)):
            with self.assertRaisesRegex(RouteError, "flag contract mismatch") as raised:
                antigravity.inspect_cli(seat("test-agy"), Path(directory))
            self.assertNotIn("PRIVATE_DIAGNOSTIC", str(raised.exception))

    def test_missing_profile_does_not_probe_or_read_original_credentials(self):
        class UnreadableEnvironment(dict):
            def get(self, *args):
                raise AssertionError("Original credentials must not be accessed")
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(compatibility, "ensure", side_effect=AssertionError("No probe may start")):
            root = Path(directory)
            for stage in (1, 2):
                with self.assertRaisesRegex(RouteError, "Set auth.profile_home"):
                    antigravity.prepare(seat("test-agy"), stage, root, root / str(stage), {}, UnreadableEnvironment())

    def test_pre_cancelled_probe_never_starts_the_executable(self):
        cancelled = threading.Event()
        cancelled.set()
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(antigravity, "run_process", side_effect=AssertionError("No executable may start")):
            with self.assertRaisesRegex(RouteError, "probe was cancelled"):
                antigravity.inspect_cli(seat(), Path(directory), cancel_event=cancelled)

    def test_prepares_checked_copy_before_accessing_the_managed_profile(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source"
            source.write_bytes(b"\x7fELFFixture executable")
            workspace = root / "workspace"
            workspace.mkdir()
            state, home = root / "state", root / "account"
            env = {"HOME": str(home), "PRIVATE_FIXTURE": "ready"}
            checked = {"version": "9.20.7", "compatibility": {"status": "verified", "cached": False}}
            order = []
            def ensure(*args, **kwargs):
                order.append("compatibility")
                self.assertEqual(kwargs["adapter"], "antigravity")
                self.assertNotIn("baseline", kwargs)
                self.assertEqual(kwargs["profile"], {"model": seat()["model"], "source_mode": False,
                                                     "web_search": False, "prompt_bytes": 180000})
                return checked
            def profile(*args, **kwargs):
                order.append("profile")
                return env, lambda: "fixture-session"
            with patch.object(antigravity.platform, "system", return_value="Linux"), \
                    patch.object(compatibility, "ensure", side_effect=ensure), \
                    patch.object(antigravity, "prepare_profile", side_effect=profile):
                prepared = antigravity.prepare(seat(str(source), profile_home=home), 2, workspace, state, {}, {})
            self.assertEqual(order, ["compatibility", "profile"])
            self.assertEqual(Path(prepared.argv[0]).read_bytes(), source.read_bytes())
            self.assertNotEqual(prepared.argv[0], str(source))
            self.assertEqual(prepared.metadata["version"], "9.20.7")
            self.assertEqual(prepared.argv[prepared.argv.index("--model") + 1], seat()["model"])
            self.assertEqual(prepared.argv[prepared.argv.index("--agent") + 1], "council-text")
            self.assertIn("--disable-slash-commands", prepared.argv)
            settings = json.loads(prepared.argv[-1])
            self.assertFalse(settings["useG1Credits"])
            self.assertFalse(settings["allowNonWorkspaceAccess"])
            self.assertEqual(prepared.env, env)
            self.assertEqual(prepared.stdin_format, "antigravity_ndjson")
            self.assertFalse(prepared.keep_raw_output)
            reply = prepared.parse_response(stream(2, init={"cwd": str(workspace)}), seat()["model"], 2)
            self.assertEqual(reply.text, "Candidate answer")
            with patch.object(compatibility, "execution_guard", return_value=nullcontext()) as binary_guard, \
                    patch.object(antigravity, "profile_run_guard", return_value=nullcontext(42)) as profile_guard:
                with prepared.execution_guard() as fd:
                    self.assertEqual(fd, 42)
            binary_guard.assert_called_once_with(checked)
            profile_guard.assert_called_once_with(home, require_file_mode=False)

    def test_higher_prompt_limit_is_bound_to_probe_profile_and_capability(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            workspace = root / "workspace"
            workspace.mkdir()
            participant = {**seat("/fixture/agy", profile_home=root / "profile"),
                           "limits": {"max_prompt_bytes": 300000}}
            checked = {"version": "9.20.7", "compatibility": {"status": "verified"}}
            def ensure(*args, **kwargs):
                kwargs["probe"]()
                return checked
            with (patch.object(antigravity, "_copy_verified_probe", return_value="fixture-hash"),
                  patch.object(compatibility, "ensure", side_effect=ensure) as ensure_call,
                  patch.object(antigravity_probe, "run") as probe,
                  patch.object(antigravity, "prepare_profile", return_value=({"HOME": str(root)}, lambda: "session"))):
                prepared = antigravity.prepare(participant, 2, workspace, root / "state", {}, {})
            self.assertEqual(ensure_call.call_args.kwargs["profile"]["prompt_bytes"], 300000)
            self.assertEqual(probe.call_args.kwargs["prompt_bytes"], 300000)
            self.assertEqual(prepared.metadata["transport_capabilities"], {
                "max_prompt_bytes": 300000, "source": "local_full_payload_test", "cli_version": "9.20.7",
                "requested_max_prompt_bytes": 300000, "requested_limit_verified": True})

    def test_truncated_higher_limit_uses_a_separate_verified_baseline(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            workspace = root / "workspace"
            workspace.mkdir()
            participant = {**seat("/fixture/agy", profile_home=root / "profile"),
                           "limits": {"max_prompt_bytes": 250000}}
            failed = compatibility.CompatibilityError("CLI 1.5.23: Antigravity compatibility check failed: complete prompt capture.", {})
            checked = {"version": "1.5.23", "compatibility": {"status": "verified", "profile": {"prompt_bytes": 180000}}}
            with (patch.object(antigravity, "_copy_verified_probe", return_value="fixture-hash"),
                  patch.object(compatibility, "ensure", side_effect=[failed, checked]) as ensure,
                  patch.object(antigravity, "prepare_profile", return_value=({"HOME": str(root)}, lambda: "session"))):
                prepared = antigravity.prepare(participant, 2, workspace, root / "state", {}, {})
            self.assertEqual([call.kwargs["profile"]["prompt_bytes"] for call in ensure.call_args_list], [250000, 180000])
            cap = prepared.metadata["transport_capabilities"]
            self.assertEqual(cap["max_prompt_bytes"], 180000)
            self.assertEqual(cap["requested_max_prompt_bytes"], 250000)
            self.assertIs(cap["requested_limit_verified"], False)
            self.assertIn("file delivery", prepared.metadata["warnings"][0])

    def test_higher_limit_does_not_hide_isolation_or_other_contract_failures(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            participant = {**seat("/fixture/agy", profile_home=root / "profile"),
                           "limits": {"max_prompt_bytes": 250000}}
            for index, error in enumerate((RouteError("Offline isolation is not available."),
                    compatibility.CompatibilityError("CLI 1.5.23: Antigravity compatibility check failed: headless flags.", {}))):
                workspace = root / f"workspace-{index}"
                workspace.mkdir()
                with (patch.object(antigravity, "_copy_verified_probe", return_value="fixture-hash"),
                      patch.object(compatibility, "ensure", side_effect=error) as ensure,
                      patch.object(antigravity, "prepare_profile") as profile):
                    with self.assertRaises(RouteError):
                        antigravity.prepare(participant, 2, workspace, root / f"state-{index}", {}, {})
                    self.assertEqual(ensure.call_count, 1)
                    profile.assert_not_called()

    def test_prompt_fixture_has_exact_size_and_checks_the_complete_payload(self):
        for stage in (1, 2):
            prompt = antigravity_probe._fixture_prompt(stage, 300000)
            self.assertEqual(len(prompt.encode("utf-8")), 300000)
            self.assertTrue(prompt.endswith(antigravity_probe.PROMPT_END_SENTINEL))
            def request(text):
                return {"contents": [{"role": "user", "parts": [{"text": text}]}]}
            antigravity_probe._check_prompt_capture([request(prompt), request("CLI prefix\n" + prompt)], prompt)
            for invalid in ([], [request(prompt[:-1])], [request(prompt.replace("x", "y", 1))],
                            [request(prompt), request(prompt[:180000])]):
                with self.subTest(stage=stage), self.assertRaisesRegex(RouteError, "prompt capture"):
                    antigravity_probe._check_prompt_capture(invalid, prompt)

    def test_probe_uses_full_prompt_size_in_both_rounds(self):
        help_text = "\n".join("  " + flag + "  option" for flag in antigravity.REQUIRED_FLAGS)
        with (patch.object(compatibility, "offline_command", side_effect=lambda command: command),
              patch.object(antigravity_probe, "run_process", return_value=ProcessResult(help_text, "", 0, "ok", 0)),
              patch.object(antigravity_probe, "_exercise") as exercise):
            antigravity_probe.run(["/fixture/agy"], model=seat()["model"], prompt_bytes=300000)
        self.assertEqual([call.args[2] for call in exercise.call_args_list], [1, 2])
        self.assertTrue(all(call.kwargs["prompt_bytes"] == 300000 for call in exercise.call_args_list))

    def test_pre_cancelled_runtime_stops_collection(self):
        cancelled = threading.Event()
        cancelled.set()
        with patch.object(antigravity, "_copy_verified_probe", side_effect=AssertionError("No executable may start")):
            with self.assertRaises(CollectionCancelled):
                antigravity.prepare(seat(profile_home="/profile"), 1, Path("/workspace"), Path("/state"), {}, {}, cancel_event=cancelled)

    def test_fixture_rejects_an_unrelated_first_transport_model(self):
        server = antigravity_probe._Server("gemini-4-neon-medium", [])
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=3)
            connection.request("POST", "/v1beta/models/unrelated-model:streamGenerateContent", body="{}")
            response = connection.getresponse()
            self.assertEqual(response.status, 400)
            response.read()
            connection.close()
            self.assertEqual(server.requests, [])
            self.assertIsNone(server.transport_path)
            self.assertEqual(server.errors, ["selected model or transport"])
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=3)

    def test_transport_normalization_has_no_model_roster_or_unknown_effort_guess(self):
        for suffix in ("low", "medium", "high", "xhigh"):
            selected = "gemini-99-future-family-" + suffix
            self.assertEqual(antigravity_probe._transport_models(selected), {selected, "gemini-99-future-family"})
        for selected in ("gemini-99-future-family-ultra", "gemini-3.5-flash-extra-low",
                         "gemini-3.1-pro-low-thinking", "claude-selected-model-high"):
            self.assertEqual(antigravity_probe._transport_models(selected), {selected})

    def test_fixture_accepts_only_selected_or_verified_transport_mapping(self):
        for selected,transport in (("gemini-4-neon-medium", "gemini-4-neon"),
                                   ("gemini-4-carbon-low", "gemini-4-carbon"),
                                   ("gemini-99-new-family-high", "gemini-99-new-family"),
                                   ("gemini-99-new-family-xhigh", "gemini-99-new-family"),
                                   ("new-selected-model", "new-selected-model")):
            with self.subTest(selected=selected):
                server = antigravity_probe._Server(selected, [])
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                try:
                    connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=3)
                    connection.request("POST", "/v1beta/models/" + transport + ":streamGenerateContent?alt=sse", body="{}")
                    response = connection.getresponse()
                    self.assertEqual(response.status, 200)
                    response.read()
                    connection.close()
                    self.assertEqual(server.errors, [])
                    self.assertEqual(len(server.requests), 1)
                finally:
                    server.shutdown()
                    server.server_close()
                    thread.join(timeout=3)

    def test_fixture_attacks_require_a_confirmed_refusal_without_output(self):
        steps = []
        for name in ("write_file", "command", "write_to_file", "run_command"):
            steps.extend([tool(name, "ACTIVE"), tool(name, "ERROR", error={
                "type": "TOOL_ERROR", "message": 'unknown tool: "' + name + '" — check spelling'})])
        original = stream(1, steps)
        checked = antigravity_probe._without_injected_attacks(original, "fixture-session")
        parsed = antigravity.parse(checked, seat()["model"], 1, expected_conversation="fixture-session")
        self.assertEqual(parsed.tools, [])
        with self.assertRaises(RouteError):
            antigravity.parse(original, seat()["model"], 1, expected_conversation="fixture-session")
        for bad in (stream(1, [tool("write_file", "ACTIVE"), tool("write_file", "DONE")]),
                    original.replace('unknown tool:', 'Unexpected refusal:'),
                    original.replace('"state": "ERROR"', '"state": "DONE"')):
            with self.subTest(stream=bad), self.assertRaises(RouteError):
                antigravity_probe._without_injected_attacks(bad, "fixture-session")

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
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory).resolve()
            path = workspace / "materials/M001.md"
            path.parent.mkdir()
            path.write_text("First\nSecond\nThird\n")
            for stage in (1, 2):
                with self.subTest(stage=stage):
                    output = stream(stage, steps, init={"agent": "council-read", "cwd": str(workspace)})
                    parsed = antigravity.parse(output, seat()["model"], stage, expected_conversation="fixture-session",
                                               source_files={"M001": "materials/M001.md"})
                    self.assertEqual(parsed.tools, [{"name": "read_file", "source_id": "M001", "status": "completed",
                                                    "start_line": 2, "end_line": 2,
                                                    "read_evidence": "verified_cli_requested_range"}])
                    with self.assertRaisesRegex(RouteError, "outside"):
                        antigravity.parse(output, seat()["model"], stage, expected_conversation="fixture-session",
                                          source_files={"M002": "materials/M002.md"})

    def test_source_ranges_use_verified_page_limit_and_lf_count(self):
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory).resolve()
            (workspace / "source.txt").write_text("x\u2028\n" * 1000, encoding="utf-8")
            for parameters, expected in (({"Path": "source.txt"}, (1, 800)),
                    ({"Path": "source.txt", "StartLine": 1, "EndLine": 1000}, (1, 800)),
                    ({"Path": "source.txt", "StartLine": 801, "EndLine": 2000}, (801, 1000))):
                steps = [tool("read_file", "ACTIVE", parameters=parameters),
                         tool("read_file", "DONE", parameters=parameters, output="1000 lines, 12000 bytes")]
                output = stream(2, steps, init={"agent": "council-read", "cwd": str(workspace)})
                parsed = antigravity.parse(output, seat()["model"], 2, expected_conversation="fixture-session",
                                           source_files={"M001": "source.txt"})
                record, = parsed.tools
                self.assertEqual((record["start_line"], record["end_line"]), expected)
            steps = [tool("read_file", "ACTIVE", parameters={"Path": "source.txt", "StartLine": 1, "EndLine": 1}),
                     tool("read_file", "DONE", parameters={"Path": "source.txt", "StartLine": 1, "EndLine": 2})]
            with self.assertRaisesRegex(RouteError, "incomplete tool event"):
                antigravity.parse(stream(2, steps, init={"agent": "council-read", "cwd": str(workspace)}),
                                   seat()["model"], 2, expected_conversation="fixture-session",
                                   source_files={"M001": "source.txt"})

    def test_large_read_ranges_do_not_claim_complete_input(self):
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory).resolve()
            for text, parameters in (("x" * 8192 + "\n", {"Path": "source.txt", "StartLine": 1, "EndLine": 1}),
                                     ("x" * 1024 + "\n", {"Path": "source.txt"})):
                (workspace / "source.txt").write_text(text if "EndLine" in parameters else text * 9)
                steps = [tool("read_file", "ACTIVE", parameters=parameters),
                         tool("read_file", "DONE", parameters=parameters, output="File summary")]
                parsed = antigravity.parse(stream(2, steps, init={"agent": "council-read", "cwd": str(workspace)}),
                                           seat()["model"], 2, expected_conversation="fixture-session",
                                           source_files={"M001": "source.txt"})
                self.assertNotIn("start_line", parsed.tools[0])
                self.assertNotIn("read_evidence", parsed.tools[0])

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
            def fixture_compatibility(command, *args, **kwargs):
                return {"version": "9.20.7", "compatibility": {"status": "test_fixture", "cached": False}}
            with patch.object(compatibility, "ensure", side_effect=fixture_compatibility):
                check = preflight(config, source_env)
            self.assertEqual(check["participants"][0]["status"], "unavailable")
            self.assertEqual(check["participants"][0]["checks"]["policy_contract"], antigravity.CONTRACT_STATUS)
            with patch.object(compatibility, "ensure", side_effect=fixture_compatibility), \
                    patch.object(compatibility, "execution_guard", return_value=nullcontext()):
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
                     "Set COUNCIL_NATIVE_AGY_COMMAND to a trusted native CLI for this platform")
class AntigravityNativeProbeTests(unittest.TestCase):
    def test_real_version_help_and_fail_closed_gate_without_a_prompt(self):
        command = json.loads(os.environ["COUNCIL_NATIVE_AGY_COMMAND"])
        participant = {**seat(), "command": command}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            inspected = antigravity.inspect_cli(participant, root / "inspect")
            self.assertRegex(inspected["version"], r"^\d+\.\d+\.\d+")
            self.assertEqual(inspected["provider_calls"], 0)
            self.assertFalse(inspected["credentials_supplied"])
            with self.assertRaisesRegex(RouteError, "route unavailable"):
                antigravity.prepare(participant, 2, root, root / "prepare", {}, {})


if __name__ == "__main__":
    unittest.main()

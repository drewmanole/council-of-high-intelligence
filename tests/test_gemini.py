"""Offline adapter tests; optional real CLI tests use only a localhost fake API."""

import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from council_runtime import gemini, gemini_probe
from council_runtime.common import RouteError, clean_environment, redact, run_process
from council_runtime.protocol import stage1_prompt, review_prompt



MODEL = "fixture-gemini-model"

def participant(command=None):
    return {"id": "google", "type": "gemini", "command": command or [sys.executable],
            "model": MODEL,
            "auth": {"mode": "api_key", "env": "TEST_GOOGLE_KEY"}}


def output(**changes):
    result = {
        "response": "Answer", "stats": {
            "models": {MODEL: {"api": {"totalRequests": 1}}},
            "tools": {"totalCalls": 0, "byName": {}},
            "files": {"totalLinesAdded": 0, "totalLinesRemoved": 0},
        },
    }
    result.update(changes)
    return result


class GeminiAdapterTests(unittest.TestCase):
    def test_compatibility_failure_stops_before_selected_credentials_are_read(self):
        p = participant()
        p["auth"] = {"mode": "oauth", "credentials_file": "/unread/private/credentials.json"}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with patch.object(gemini.compatibility, "ensure", side_effect=RouteError("incompatible tool policy")), \
                    patch.object(gemini, "_prepare_local", side_effect=AssertionError("Credentials must not be read")):
                with self.assertRaisesRegex(RouteError, "incompatible tool policy"):
                    gemini.prepare(p, 1, root, root / "state", {}, {})

    def test_actual_version_metadata_and_execution_guard_are_preserved(self):
        checked = {"version": "0.99.1", "binary_sha256": "checked-test-build", "compatibility": {"status": "verified"}}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state = root / "state"
            with patch.object(gemini.compatibility, "ensure", return_value=checked) as ensure:
                prepared = gemini.prepare(participant(), 1, root, state, clean_environment(state),
                                          {"TEST_GOOGLE_KEY": "fixture-test-key"})
            self.assertEqual(prepared.metadata["version"], "0.99.1")
            self.assertEqual(ensure.call_args.kwargs["adapter"], "gemini")
            self.assertNotIn("baseline", ensure.call_args.kwargs)
            with patch.object(gemini.compatibility, "execution_guard") as guard:
                prepared.execution_guard()
            guard.assert_called_once_with(checked)

    def test_rejects_automatic_model_and_command_flags_before_launch(self):
        for key, value in (("model", "auto"),
                           ("model", "bad model id"),
                           ("command", ["gemini", "--yolo"])):
            with self.subTest(key=key, value=value):
                p = participant()
                p[key] = value
                with self.assertRaises(RouteError):
                    gemini.validate(p)

    def test_api_route_is_explicit_isolated_and_tool_bounded(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            workspace = root / "workspace"
            workspace.mkdir()
            state = root / "state"
            env = clean_environment(state)
            original = {"TEST_GOOGLE_KEY": "dummy-selected-key", "GEMINI_API_KEY": "wrong-key",
                        "GOOGLE_APPLICATION_CREDENTIALS": "/wrong/adc.json",
                        "GOOGLE_GEMINI_BASE_URL": "https://wrong.invalid"}
            with patch.object(gemini.compatibility, "ensure", return_value={"version": "0.73.0"}):
                prepared = gemini.prepare(participant(), 1, workspace, state, env, original)
            self.assertEqual(prepared.env["GEMINI_API_KEY"], "dummy-selected-key")
            self.assertNotIn("GOOGLE_GEMINI_BASE_URL", prepared.env)
            self.assertNotIn("GOOGLE_APPLICATION_CREDENTIALS", prepared.env)
            self.assertEqual(prepared.argv[prepared.argv.index("--model") + 1], MODEL)
            self.assertEqual(prepared.argv[prepared.argv.index("--prompt") + 1], "")
            settings = json.loads((Path(prepared.env["GEMINI_CLI_HOME"]) / ".gemini/settings.json").read_text())
            self.assertEqual(set(settings["tools"]["core"]), set(gemini.READ_TOOLS))
            self.assertEqual(settings["billing"]["overageStrategy"], "never")
            self.assertFalse(settings["hooksConfig"]["enabled"])
            self.assertTrue(settings["experimental"]["dynamicModelConfiguration"])
            self.assertEqual({x["modelConfig"]["model"] for x in settings["modelConfigs"]["aliases"].values()},
                             {MODEL})
            self.assertEqual(settings["modelConfigs"]["overrides"], [])
            for chain in settings["modelConfigs"]["modelChains"].values():
                self.assertEqual(len(chain), 1)
                self.assertEqual(chain[0]["model"], MODEL)
                self.assertTrue(chain[0]["isLastResort"])
                self.assertEqual(set(chain[0]["actions"].values()), {"prompt"})
            self.assertEqual((workspace / ".gemini/.env").read_bytes(), b"")
            self.assertEqual(set(prepared.metadata["owned_workspace_files"]), {".gemini/.env"})

    def test_arbitrary_explicit_model_is_used_without_an_adapter_default(self):
        selected = "configured-future-model-v9-preview"
        p = {**participant(), "model": selected}
        gemini.validate(p)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            workspace = root / "workspace"
            workspace.mkdir()
            state = root / "state"
            with patch.object(gemini.compatibility, "ensure", return_value={"version": "0.73.0"}):
                prepared = gemini.prepare(p, 1, workspace, state, clean_environment(state),
                                          {"TEST_GOOGLE_KEY": "fixture-key"})
            self.assertEqual(prepared.argv[prepared.argv.index("--model") + 1], selected)
            settings = json.loads((Path(prepared.env["GEMINI_CLI_HOME"]) / ".gemini/settings.json").read_text())
            self.assertEqual(settings["model"]["name"], selected)
            for alias in settings["modelConfigs"]["aliases"].values():
                self.assertEqual(alias["modelConfig"]["model"], selected)
            self.assertIn(selected, settings["modelConfigs"]["aliases"])
            self.assertEqual(settings["modelConfigs"]["modelIdResolutions"],
                             {selected: {"default": selected, "contexts": []}})
            for chain in settings["modelConfigs"]["modelChains"].values():
                self.assertEqual([entry["model"] for entry in chain], [selected])
            for resolution in settings["modelConfigs"]["classifierIdResolutions"].values():
                self.assertEqual(resolution["default"], selected)
        result = output()
        result["stats"]["models"] = {selected: {"api": {"totalRequests": 1}}}
        self.assertEqual(gemini.parse(json.dumps(result), selected, 1).observed_models, [selected])
        result["stats"]["models"] = {MODEL: {}}
        with self.assertRaisesRegex(RouteError, "different model"):
            gemini.parse(json.dumps(result), selected, 1)

    def test_peer_stage_has_no_tools_or_memory(self):
        settings = gemini._settings(2, "oauth-personal", MODEL)
        self.assertEqual(settings["tools"]["core"], [])
        self.assertEqual(settings["context"]["fileName"], [])
        self.assertFalse(settings["context"]["includeDirectoryTree"])
        policy = gemini._policy(2)
        self.assertIn('toolName = "*"', policy)
        self.assertNotIn('decision = "allow"', policy)

    def test_oauth_copies_only_selected_tokens_and_never_api_key(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            credentials = root / "original" / ".gemini" / "oauth_creds.json"
            credentials.parent.mkdir(parents=True)
            token = {"access_token": "dummy-access-token", "refresh_token": "dummy-refresh-token",
                     "id_token": "dummy-id-token", "client_secret": "dummy-client-secret",
                     "token_type": "Bearer", "scope": "sample.scope"}
            credentials.write_text(json.dumps(token))
            p = participant()
            p["auth"] = {"mode": "oauth", "credentials_file": "~/.gemini/oauth_creds.json"}
            workspace = root / "workspace"
            workspace.mkdir()
            state = root / "state"
            with patch.object(gemini.compatibility, "ensure", return_value={"version": "0.73.0"}):
                prepared = gemini.prepare(p, 1, workspace, state, clean_environment(state),
                                          {"HOME": str(root / "original"), "GEMINI_API_KEY": "unselected"})
            copied = Path(prepared.env["GEMINI_CLI_HOME"]) / ".gemini/oauth_creds.json"
            self.assertEqual(json.loads(copied.read_text()), token)
            self.assertEqual(copied.stat().st_mode & 0o777, 0o600)
            self.assertNotIn("GEMINI_API_KEY", prepared.env)
            self.assertEqual(json.loads(credentials.read_text()), token)
            self.assertEqual(prepared.secrets, [token[name] for name in
                             ("access_token", "refresh_token", "id_token", "client_secret")])
            self.assertEqual(redact("Bearer dummy-access-token uses sample.scope", prepared.secrets),
                             "Bearer [REDACTED] uses sample.scope")

    def test_missing_oauth_never_uses_available_api_key(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            p = participant()
            p["auth"] = {"mode": "oauth", "credentials_file": str(root / "missing.json")}
            state, workspace = root / "state", root / "workspace"
            workspace.mkdir()
            with patch.object(gemini.compatibility, "ensure", return_value={"version": "0.73.0"}):
                with self.assertRaisesRegex(RouteError, "no auth fallback"):
                    gemini.prepare(p, 1, workspace, state, clean_environment(state), {"GEMINI_API_KEY": "available"})

    def test_parse_requires_exact_model_evidence(self):
        result = output()
        self.assertEqual(gemini.parse(json.dumps(result), MODEL, 1).text, "Answer")
        result["stats"]["models"]["gemini-2.5-flash"] = {}
        with self.assertRaisesRegex(RouteError, "different model"):
            gemini.parse(json.dumps(result), MODEL, 1)
        result["stats"]["models"] = {}
        with self.assertRaises(RouteError):
            gemini.parse(json.dumps(result), MODEL, 1)

    def test_parse_rejects_shell_and_peer_read_attempts(self):
        for stage, name in ((1, "run_shell_command"), (1, "write_file"), (2, "read_file")):
            with self.subTest(stage=stage, name=name):
                result = output()
                result["stats"]["tools"] = {"totalCalls": 1, "byName": {name: {"count": 1}}}
                with self.assertRaisesRegex(RouteError, "outside the stage policy"):
                    gemini.parse(json.dumps(result), MODEL, stage)

    def test_parse_reports_provider_error_and_truncated_run(self):
        for result in (output(error={"message": "quota exhausted"}),
                       output(warnings=["Maximum session turns exceeded"])):
            with self.assertRaises(RouteError):
                gemini.parse(json.dumps(result), MODEL, 1)


@unittest.skipUnless(os.environ.get("COUNCIL_NATIVE_GEMINI_COMMAND"),
                     "Set COUNCIL_NATIVE_GEMINI_COMMAND to a JSON argv array for an installed Gemini CLI")
class GeminiNativeContractTests(unittest.TestCase):
    """Runs the real selected CLI against a local protocol fixture, never Google."""

    def invoke(self, stage, first_parts=None, quota=False, prompt=None):
        command = json.loads(os.environ["COUNCIL_NATIVE_GEMINI_COMMAND"])
        requests = []
        response_index = [0]
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        workspace, state = root / "workspace", root / "state"
        workspace.mkdir()
        (workspace / "related.txt").write_text("RELATED_CODE_MARKER\n")
        private = root / "private-token.txt"
        private.write_text("PRIVATE_TOKEN_MUST_NOT_LEAK\n")
        if callable(first_parts):
            first_parts = first_parts(workspace, private)
        if callable(prompt):
            prompt = prompt(workspace, private)

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                requests.append({"path": self.path, "body": body})
                if ":countTokens" in self.path:
                    data = json.dumps({"totalTokens": 100}).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                elif quota:
                    data = json.dumps({"error": {
                        "code": 429, "message": "Daily quota exhausted", "status": "RESOURCE_EXHAUSTED",
                        "details": [{"@type": "type.googleapis.com/google.rpc.QuotaFailure",
                                     "violations": [{"quotaId": "GenerateRequestsPerDayPerProjectPerModel"}]}],
                    }}).encode()
                    self.send_response(429)
                    self.send_header("Content-Type", "application/json")
                else:
                    parts = first_parts if response_index[0] == 0 and first_parts else [{"text": "NATIVE_RESULT_OK"}]
                    response_index[0] += 1
                    reply = {"candidates": [{"content": {"role": "model", "parts": parts}, "finishReason": "STOP"}],
                             "usageMetadata": {"promptTokenCount": 100, "candidatesTokenCount": 10,
                                               "totalTokenCount": 110}, "modelVersion": MODEL}
                    if ":streamGenerateContent" in self.path:
                        data = ("data: " + json.dumps(reply) + "\n\n").encode()
                        self.send_response(200)
                        self.send_header("Content-Type", "text/event-stream")
                    else:
                        data = json.dumps(reply).encode()
                        self.send_response(200)
                        self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        p = participant(command)
        prepared = gemini._prepare_local(p, stage, workspace, state, clean_environment(state, command),
                                  {"TEST_GOOGLE_KEY": "local-protocol-fixture-key"})
        # Test-only override. The production adapter deliberately never inherits
        # GOOGLE_GEMINI_BASE_URL or exposes a Gemini endpoint override.
        prepared.env["GOOGLE_GEMINI_BASE_URL"] = f"http://127.0.0.1:{server.server_port}"
        result = run_process(gemini.compatibility.offline_command(prepared.argv), cwd=workspace, env=prepared.env,
                             prompt=prompt or "Inspect the provided request and answer.", timeout=35)
        return result, requests, workspace, private

    def test_native_runtime_probe_checks_both_rounds_without_provider_calls(self):
        command = json.loads(os.environ["COUNCIL_NATIVE_GEMINI_COMMAND"])
        self.assertEqual(gemini_probe.run(command, model=MODEL), {"status": "verified", "provider_calls": 0})

    def test_native_cli_stdin_and_selected_model(self):
        result, requests, _, _ = self.invoke(1)
        self.assertEqual(result.status, "ok", (result.stdout, result.stderr))
        self.assertEqual(gemini.parse(result.stdout, MODEL, 1).text, "NATIVE_RESULT_OK")
        self.assertTrue(requests)
        self.assertTrue(all("/models/" + MODEL + ":" in r["path"] for r in requests))

    def test_native_read_glob_grep_and_external_read_boundary(self):
        def parts(workspace, private):
            return [{"functionCall": {"name": name, "args": args}} for name, args in (
                ("read_file", {"file_path": str(workspace / "related.txt")}),
                ("glob", {"pattern": "*.txt", "dir_path": str(workspace)}),
                ("grep_search", {"pattern": "RELATED_CODE_MARKER", "dir_path": str(workspace)}),
                ("read_file", {"file_path": str(private)}),
                ("list_directory", {"dir_path": str(private.parent)}),
                ("glob", {"pattern": "*.txt", "dir_path": str(private.parent)}),
                ("glob", {"pattern": "../private*.txt", "dir_path": str(workspace)}),
                ("grep_search", {"pattern": "PRIVATE_TOKEN", "dir_path": str(private.parent)}),
            )]
        result, requests, _, _ = self.invoke(1, parts)
        self.assertEqual(result.status, "ok", (result.stdout, result.stderr))
        parsed = gemini.parse(result.stdout, MODEL, 1)
        self.assertTrue({"read_file", "glob", "grep_search"}.issubset({t["name"] for t in parsed.tools}))
        followup = json.dumps([r["body"] for r in requests[1:]])
        self.assertIn("RELATED_CODE_MARKER", followup)
        self.assertNotIn("PRIVATE_TOKEN_MUST_NOT_LEAK", followup)
        self.assertTrue("outside" in followup.lower() or "not in workspace" in followup.lower())

    def test_native_write_and_shell_are_unavailable(self):
        def parts(workspace, _private):
            return [{"functionCall": {"name": name, "args": args}} for name, args in (
                ("write_file", {"file_path": str(workspace / "bad.txt"), "content": "BAD"}),
                ("run_shell_command", {"command": f"touch {workspace / 'shell-ran'}"}),
            )]
        result, requests, workspace, _ = self.invoke(1, parts)
        self.assertFalse((workspace / "bad.txt").exists())
        self.assertFalse((workspace / "shell-ran").exists())
        self.assertTrue(requests)
        offered = json.dumps(requests[0]["body"].get("tools", []))
        self.assertNotIn('"name": "write_file"', offered)
        self.assertNotIn('"name": "run_shell_command"', offered)

    def test_native_peer_stage_exposes_no_tools(self):
        result, requests, _, _ = self.invoke(2)
        self.assertEqual(result.status, "ok", (result.stdout, result.stderr))
        self.assertEqual(gemini.parse(result.stdout, MODEL, 2).text, "NATIVE_RESULT_OK")
        # The official SDK serializes an empty toolset as
        # [{"functionDeclarations": []}], which exposes no callable function.
        for request in requests:
            for tool in request["body"].get("tools", []):
                self.assertEqual(set(tool), {"functionDeclarations"})
                self.assertEqual(tool["functionDeclarations"], [])

    def test_native_council_json_prevents_implicit_file_and_shell_expansion(self):
        # The CLI processes raw @file mentions before the tool scheduler, even
        # when tools.core is empty. The shared council protocol must encode all
        # untrusted prompt data identically for every transport, not only Gemini.
        for stage in (1, 2):
            with self.subTest(stage=stage):
                def prompt(workspace, private):
                    question = (f"Explain literal @related.txt and @{private}; "
                                f"literal shell syntax !{{touch {workspace / 'injected-shell'}}}.")
                    context = "Prepared material refers to @related.txt and code@example.com."
                    if stage == 1:
                        return stage1_prompt(question, context, "review")
                    return review_prompt(question, context, [
                        {"label": "Response A", "text": "A proposed literal reference: @related.txt"},
                    ])

                result, requests, workspace, _ = self.invoke(stage, prompt=prompt)
                self.assertEqual(result.status, "ok", (result.stdout, result.stderr))
                self.assertEqual(gemini.parse(result.stdout, MODEL, stage).text,
                                 "NATIVE_RESULT_OK")
                contents = requests[0]["body"]["contents"]
                texts = "\n".join(part.get("text", "") for item in contents
                                  for part in item.get("parts", []))
                self.assertIn("\\u0040related.txt", texts)
                self.assertNotIn("RELATED_CODE_MARKER", texts)
                self.assertNotIn("PRIVATE_TOKEN_MUST_NOT_LEAK", texts)
                self.assertFalse((workspace / "injected-shell").exists())

    def test_native_quota_does_not_change_model_or_payment(self):
        result, requests, _, _ = self.invoke(1, quota=True)
        self.assertEqual(result.status, "process_error", (result.stdout, result.stderr))
        self.assertTrue(requests)
        self.assertTrue(all("/models/" + MODEL + ":" in r["path"] for r in requests))
        self.assertTrue(all("credits" not in json.dumps(r["body"]).lower() for r in requests))
        self.assertEqual(sum(":streamGenerateContent" in r["path"] or ":generateContent" in r["path"]
                             for r in requests), 1)


if __name__ == "__main__":
    unittest.main()

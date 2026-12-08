"""OpenCode adapter contract tests. No live model requests or credentials."""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from council_runtime import opencode
from council_runtime.common import RouteError, clean_environment


def participant(auth=None):
    return {
        "id": "venice", "type": "opencode", "command": [sys.executable],
        "model": "venice/kimi-k3-1-pro", "version": "2.4.4",
        "auth": auth or {"mode": "env", "env": "MY_VENICE_KEY"},
    }


def response(*events):
    return "\n".join(json.dumps(event) for event in events)


class OpenCodeTests(unittest.TestCase):
    def test_exact_model_command_and_isolated_policy(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            workspace = root / "repo"
            workspace.mkdir()
            state = root / "state"
            env = clean_environment(state)
            with patch.object(opencode.compatibility, "ensure", return_value={"version": "2.4.5"}), patch.object(opencode, "_reject_managed_config"):
                plan = opencode.prepare(participant(), 1, workspace, state, env, {
                    "MY_VENICE_KEY": "fixture-key", "OPENAI_API_KEY": "must-not-inherit",
                    "OPENCODE_CONFIG_CONTENT": '{"plugins":["danger"]}',
                    "OPENCODE_SERVER": "http://bad.invalid",
                })
            self.assertEqual(plan.argv[1:6], ["run", "--standalone", "--format", "json", "--model"])
            self.assertEqual(plan.argv[6], "venice/kimi-k3-1-pro")
            self.assertNotIn("--continue", plan.argv)
            self.assertNotIn("--auto", plan.argv)
            self.assertNotIn("--attach", plan.argv)
            self.assertNotIn("OPENAI_API_KEY", plan.env)
            self.assertNotIn("OPENCODE_CONFIG_CONTENT", plan.env)
            self.assertNotIn("OPENCODE_SERVER", plan.env)
            self.assertEqual(plan.env["COUNCIL_PROVIDER_API_KEY"], "fixture-key")
            cfg_path = Path(plan.env["OPENCODE_CONFIG_DIR"]) / "opencode.json"
            self.assertNotIn("fixture-key", cfg_path.read_text())
            self.assertEqual(cfg_path.stat().st_mode & 0o777, 0o600)
            cfg = json.loads(cfg_path.read_text())
            self.assertEqual(cfg["permissions"], [
                {"action": "*", "resource": "*", "effect": "deny"},
                {"action": "glob", "resource": "*", "effect": "allow"},
                {"action": "grep", "resource": "*", "effect": "allow"},
                {"action": "read", "resource": "*", "effect": "allow"},
                {"action": "external_directory", "resource": "*", "effect": "deny"},
            ])
            self.assertTrue(cfg["agents"]["title"]["disabled"])
            self.assertFalse(cfg["compaction"]["auto"])
            self.assertEqual(cfg["providers"]["venice"]["settings"]["baseURL"], opencode.ENDPOINT)
            self.assertEqual(plan.secrets, ["fixture-key"])

    def test_stage_two_tools_all_denied(self):
        cfg = opencode.configuration("venice/kimi-k3-1-pro", 2)
        self.assertEqual(cfg["permissions"], [
            {"action": "*", "resource": "*", "effect": "deny"},
            {"action": "external_directory", "resource": "*", "effect": "deny"},
        ])
        tool_rules = [p for p in cfg["policies"] if p["action"] == "tool.use"]
        self.assertEqual(tool_rules, [
            {"action": "tool.use", "resource": "*", "effect": "deny"},
            {"action": "tool.use", "resource": "external_directory:*", "effect": "deny"},
        ])

    def test_explicit_provider_and_command_are_required(self):
        for update in ({"model": "openrouter/kimi"},
                       {"model": "venice/auto" + "#max"}, {"command": "opencode run"}):
            with self.subTest(update=update), self.assertRaises(RouteError):
                opencode.validate({**participant(), **update})

    def test_selected_provider_controls_route_policy_and_probe_profile(self):
        provider = {"id": "openai", "package": "@opencode/ai/providers/openai-compatible",
                    "base_url": "https://api.openai.com/v1"}
        selected = {**participant(), "model": "openai/gpt-4o", "provider": provider}
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            with patch.object(opencode, "_reject_managed_config"), patch.object(
                    opencode.compatibility, "ensure", return_value={}) as ensure:
                plan = opencode.prepare(selected, 1, root, root / "state", {}, {"MY_VENICE_KEY": "selected-key"})
            self.assertEqual(ensure.call_args.kwargs["profile"]["provider"], provider)
            self.assertEqual(plan.metadata["provider"], "openai")
            self.assertEqual(plan.metadata["provider_package"], provider["package"])
            self.assertEqual(plan.metadata["endpoint"], provider["base_url"])
            self.assertEqual(plan.env[opencode.KEY_ENV], "selected-key")
            self.assertNotIn("VENICE_API_KEY", plan.env)
            config = json.loads((root / "state/opencode-config/opencode.json").read_text())
            self.assertEqual(set(config["providers"]), {"openai"})
            self.assertEqual(config["providers"]["openai"]["settings"]["apiKey"],
                             "{env:COUNCIL_PROVIDER_API_KEY}")
            for action in ("provider.use", "integration.use"):
                allowed = [rule["resource"] for rule in config["policies"]
                           if rule["action"] == action and rule["effect"] == "allow"]
                self.assertEqual(allowed, ["openai"])

    def test_provider_requires_a_builtin_package_and_https_endpoint(self):
        valid = {"id": "openai", "package": "@opencode/ai/providers/openai-compatible",
                 "base_url": "https://api.openai.com/v1"}
        for update in ({"package": "third-party-package"}, {"package": "@opencode/ai/providers/../evil"},
                       {"base_url": "http://api.openai.com/v1"}, {"base_url": "https://key@example.com"},
                       {"base_url": "https://example.com/?key=value"}, {"base_url": "https://example.com/#secret"},
                       {"base_url": "https://example.com:bad"}, {"base_url": "https://example.com/path\n"},
                       {"id": "openai/other"}, {"extra": True}):
            with self.subTest(update=update), self.assertRaises(RouteError):
                opencode.validate({**participant(), "model": "openai/gpt-4o", "provider": {**valid, **update}})
        with self.assertRaises(RouteError):
            opencode.validate({**participant(), "provider": valid})
        opencode.validate({**participant(), "model": "openai/team/model:version", "provider": valid})
        self.assertEqual(opencode.provider_config(participant()), opencode.LEGACY_PROVIDER)

    def test_selected_provider_auth_has_no_cross_provider_fallback(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            path = root / "auth.json"
            path.write_text(json.dumps({"venice": {"type": "api", "key": "other-key"},
                                        "openai": {"type": "api", "key": "chosen-key"}}))
            auth = {"mode": "opencode_auth_json", "path": str(path)}
            self.assertEqual(opencode._api_key(auth, {}, "openai"), "chosen-key")
            with self.assertRaises(RouteError):
                opencode._api_key(auth, {}, "missing")
            database = root / "opencode.db"
            with closing(sqlite3.connect(database)) as db:
                db.execute("BEGIN")
                db.execute("CREATE TABLE credential (id TEXT PRIMARY KEY, integration_id TEXT, value TEXT)")
                db.execute("INSERT INTO credential VALUES (?, ?, ?)",
                           ("cred_selected", "openai", json.dumps({"type": "key", "key": "db-key"})))
                db.commit()
            before = database.read_bytes()
            auth = {"mode": "opencode_db", "path": str(database), "credential_id": "cred_selected"}
            self.assertEqual(opencode._api_key(auth, {}, "openai"), "db-key")
            with self.assertRaises(RouteError):
                opencode._api_key(auth, {}, "venice")
            self.assertEqual(database.read_bytes(), before)

    def test_legacy_versions_do_not_select_a_route(self):
        for version in ("2.4.4", "2.4.5", "3.0.0"):
            with self.subTest(version=version):
                opencode.validate({**participant(), "version": version})
        selected = participant()
        selected.pop("version")
        opencode.validate(selected)

    def test_compatibility_failure_precedes_credential_access(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            with (patch.object(opencode, "_reject_managed_config"),
                  patch.object(opencode.compatibility, "ensure", side_effect=RouteError("Missing run flag")),
                  patch.object(opencode, "_api_key") as read_key):
                with self.assertRaisesRegex(RouteError, "Missing run flag"):
                    opencode.prepare(participant(), 1, root, root / "state", {}, {})
            read_key.assert_not_called()

    def test_explicit_env_has_no_fallback_to_saved_or_other_env(self):
        with self.assertRaises(RouteError):
            opencode._api_key({"mode": "env", "env": "CHOSEN_KEY"}, {"VENICE_API_KEY": "other-paid-key"})

    def test_only_selected_stored_credential_is_read(self):
        with tempfile.TemporaryDirectory() as tmp:
            database = Path(tmp) / "opencode.db"
            with closing(sqlite3.connect(database)) as db:
                db.execute("BEGIN")
                db.execute("CREATE TABLE credential (id TEXT PRIMARY KEY, integration_id TEXT, value TEXT)")
                db.executemany("INSERT INTO credential VALUES (?, ?, ?)", [
                    ("cred_chosen", "venice", json.dumps({"type": "key", "key": "chosen-fixture-key"})),
                    ("cred_other", "venice", json.dumps({"type": "key", "key": "other-fixture-key"})),
                    ("cred_openai", "openai", json.dumps({"type": "key", "key": "not-venice"})),
                ])
                db.commit()
            before = database.read_bytes()
            auth = {"mode": "opencode_db", "path": str(database), "credential_id": "cred_chosen"}
            connection = sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)
            with patch.object(opencode.sqlite3, "connect", return_value=connection) as connect:
                self.assertEqual(opencode._api_key(auth, {"VENICE_API_KEY": "wrong-env-key"}),
                                 "chosen-fixture-key")
            connect.assert_called_once_with(database.resolve().as_uri() + "?mode=ro", uri=True, timeout=2)
            with self.assertRaises(sqlite3.ProgrammingError):
                connection.execute("SELECT 1")
            self.assertEqual(database.read_bytes(), before)
            for credential in ["cred_missing", "cred_openai"]:
                with self.subTest(credential=credential), self.assertRaises(RouteError):
                    opencode._api_key({**auth, "credential_id": credential}, {"VENICE_API_KEY": "fallback-forbidden"})

    def test_legacy_auth_json_native_key_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "auth.json"
            path.write_text(json.dumps({"venice": {"type": "api", "key": "legacy-fixture"}}))
            auth = {"mode": "opencode_auth_json", "path": str(path)}
            self.assertEqual(opencode._api_key(auth, {}), "legacy-fixture")
            path.write_text(json.dumps({"venice": {"type": "oauth", "access": "not-an-api-key"}}))
            with self.assertRaises(RouteError):
                opencode._api_key(auth, {"VENICE_API_KEY": "no-fallback"})

    def test_ndjson_text_and_read_tool_events(self):
        result = opencode.parse(response(
            {"type": "step_start", "part": {}},
            {"type": "tool_use", "part": {"tool": "read", "state": {"status": "completed", "output": "source"}}},
            {"type": "text", "part": {"text": "One "}},
            {"type": "text", "part": {"text": "answer"}},
            {"type": "step_finish", "part": {"reason": "stop"}},
        ), "venice/kimi-k3-1-pro", 1)
        self.assertEqual(result.text, "One answer")
        self.assertEqual(len(result.tools), 1)
        self.assertEqual(result.observed_models, [])
        self.assertTrue(result.warnings)

    def test_final_message_is_separate_from_commentary(self):
        path = Path(__file__).parent / "fixtures" / "opencode-review-commentary.ndjson"
        parsed = opencode.parse(path.read_text(), participant()["model"], 2, web_search=True)
        self.assertEqual(parsed.commentary, ["I will check the source evidence."])
        self.assertEqual(json.loads(parsed.text)["ranked_critiques"][-1]["label"], "Response C")
        self.assertEqual(len(parsed.tools), 1)
        self.assertEqual(parsed.tools[0]["tool"], "websearch")

    def test_unidentified_stream_uses_step_boundaries_for_final_text(self):
        parsed = opencode.parse(response(
            {"type": "step_start", "part": {}},
            {"type": "text", "part": {"text": "I will inspect the source."}},
            {"type": "step_finish", "part": {"reason": "tool-calls"}},
            {"type": "step_start", "part": {}},
            {"type": "text", "part": {"text": "Final "}},
            {"type": "text", "part": {"text": "answer."}},
            {"type": "step_finish", "part": {"reason": "stop"}},
        ), participant()["model"], 1)
        self.assertEqual(parsed.text, "Final answer.")
        self.assertEqual(parsed.commentary, ["I will inspect the source."])

    def test_identified_stream_rejects_mixed_sessions_and_message_shapes(self):
        def event(kind, message="message-1", session="session-1", **part):
            return {"type": kind, "sessionID": session,
                    "part": {"sessionID": session, "messageID": message, **part}}
        valid = [event("step_start"), event("text", text="Final answer."), event("step_finish", reason="stop")]
        streams = [
            [valid[0], event("text", session="session-2", text="Wrong session."), valid[2]],
            [valid[0], event("text", message="message-2", text="Wrong message."), valid[2]],
            [{"type": "retry", "sessionID": "session-2", "part": {}}, *valid],
            [valid[0], {"type": "text", "part": {"text": "Missing identity."}}, valid[2]],
            [{"type": "text", "part": {"text": "Missing identity."}}, *valid],
            [valid[0], {**event("text", text="Mismatch."), "sessionID": "session-2"}, valid[2]],
            [*valid, event("text", text="After stop.")],
            [valid[0], event("step_finish", reason="tool-calls"), event("step_start"),
             event("text", text="Reused message."), valid[2]],
        ]
        for events in streams:
            with self.subTest(events=events), self.assertRaises(RouteError):
                opencode.parse(response(*events), participant()["model"], 1)

    def test_intermediate_forbidden_tool_is_not_hidden_by_final_message_selection(self):
        events = [
            {"type": "step_start", "part": {}},
            {"type": "text", "part": {"text": "I will run a command."}},
            {"type": "tool_use", "part": {"tool": "shell", "state": {"status": "completed"}}},
            {"type": "step_finish", "part": {"reason": "tool-calls"}},
            {"type": "step_start", "part": {}},
            {"type": "text", "part": {"text": "Final answer."}},
            {"type": "step_finish", "part": {"reason": "stop"}},
        ]
        with self.assertRaisesRegex(RouteError, "forbidden tool completed"):
            opencode.parse(response(*events), participant()["model"], 1)

    def test_empty_final_message_cannot_use_earlier_commentary_as_answer(self):
        with self.assertRaisesRegex(RouteError, "empty"):
            opencode.parse(response(
                {"type": "step_start", "part": {}},
                {"type": "text", "part": {"text": "An intermediate remark."}},
                {"type": "step_finish", "part": {"reason": "tool-calls"}},
                {"type": "step_start", "part": {}},
                {"type": "step_finish", "part": {"reason": "stop"}},
            ), participant()["model"], 2)

    def test_errors_invalid_json_incomplete_and_forbidden_tool_fail(self):
        valid_tail = response({"type": "text", "part": {"text": "answer"}},
                              {"type": "step_finish", "part": {"reason": "stop"}})
        invalid = [
            valid_tail + "\n" + response({"type": "step_start", "part": {}}),
            "not json", response({"type": "error", "error": {"message": "auth failure"}}),
            response({"type": "text", "part": {"text": "partial answer"}}),
            response({"type": "background_wait", "jobs": []}) + "\n" + valid_tail,
            response({"type": "tool_use", "part": {"tool": "shell", "state": {"status": "completed"}}}) + "\n" + valid_tail,
        ]
        for output in invalid:
            with self.subTest(output=output), self.assertRaises(RouteError):
                opencode.parse(output, "venice/kimi-k3-1-pro", 1)
        with self.assertRaises(RouteError):
            opencode.parse(response({"type": "tool_use", "part": {"tool": "read", "state": {"status": "completed"}}})
                           + "\n" + valid_tail, "venice/kimi-k3-1-pro", 2)

    def test_source_log_confirms_only_complete_lines_in_returned_page(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp).resolve()
            (workspace / "selected.txt").write_text("One\nTwo\nThree\n", encoding="utf-8")
            model = participant()["model"]
            read = {"status": "completed", "input": {"path": "selected.txt", "offset": 2, "limit": 10}}
            for output, evidence in (
                ("Read file selected.txt, lines 2-3\n2: Two\n3: Three", {"start_line": 2, "end_line": 3}),
                ("Read file selected.txt, lines 2-3\n2: Two", {}),
                ("Read file selected.txt, line 2\n2: [line is too long]", {}),
            ):
                with self.subTest(output=output):
                    parsed = opencode.parse(response(
                        {"type": "tool_use", "part": {"tool": "read", "state": {**read, "output": output}}},
                        {"type": "text", "part": {"text": "answer"}},
                        {"type": "step_finish", "part": {"reason": "stop"}},
                    ), model, 2, workspace=workspace, source_paths={"selected.txt": "M001"})
                    self.assertEqual(parsed.tools, [{"source_id": "M001", "status": "completed", **evidence}])

    def test_source_log_rejects_a_successful_read_outside_allowlist(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp).resolve()
            (workspace / "other.txt").write_text("Unselected text\n", encoding="utf-8")
            state = {"status": "completed", "input": {"path": "other.txt"}, "output": "Unselected text"}
            with self.assertRaisesRegex(RouteError, "outside the selected source files"):
                opencode.parse(response(
                    {"type": "tool_use", "part": {"tool": "read", "state": state}},
                    {"type": "text", "part": {"text": "answer"}},
                    {"type": "step_finish", "part": {"reason": "stop"}},
                ), participant()["model"], 1, workspace=workspace, source_paths={"selected.txt": "M001"})

    def test_web_tools_are_opt_in_in_both_rounds(self):
        for stage in (1, 2):
            for sources in (None, ("materials/M001.txt",)):
                with self.subTest(stage=stage, sources=sources):
                    cfg = opencode.configuration(participant()["model"], stage,
                                                 source_paths=sources, web_search=True)
                    self.assertEqual(cfg["websearch"], {"provider": "exa"})
                    permissions = cfg["permissions"]
                    for tool in opencode.WEB_TOOLS:
                        self.assertIn({"action": tool, "resource": "*", "effect": "allow"}, permissions)
                    self.assertFalse(any(p["effect"] == "allow" and p["action"] in {"shell", "write"}
                                         for p in permissions))
                    policies = cfg["policies"]
                    self.assertIn({"action": "websearch.use", "resource": "exa", "effect": "allow"}, policies)
                    self.assertIn({"action": "integration.connect", "resource": "*", "effect": "deny"}, policies)
                    cfg = opencode.configuration(participant()["model"], stage, source_paths=sources)
                    self.assertFalse(cfg["websearch"])
                    self.assertFalse(any(p["action"] in opencode.WEB_TOOLS and p["effect"] == "allow"
                                         for p in cfg["permissions"]))

    def test_web_events_are_audited_without_source_coverage(self):
        for stage in (1, 2):
            with tempfile.TemporaryDirectory() as tmp:
                workspace = Path(tmp).resolve()
                events = response(
                    {"type": "tool_use", "part": {"tool": "websearch", "state": {
                        "status": "completed", "input": {"query": "public query"}, "output": "Page text"}}},
                    {"type": "tool_use", "part": {"tool": "webfetch", "state": {
                        "status": "error", "input": {"url": "https://example.org/"}}}},
                    {"type": "text", "part": {"text": "Answer"}},
                    {"type": "step_finish", "part": {"reason": "stop"}},
                )
                parsed = opencode.parse(events, participant()["model"], stage, workspace=workspace,
                                        source_paths={"materials/M001.txt": "M001"}, web_search=True)
                self.assertEqual(parsed.tools, [
                    {"tool": "websearch", "status": "completed", "query": "public query", "provider": "exa"},
                    {"tool": "webfetch", "status": "failed", "url": "https://example.org/"},
                ])
                with self.assertRaises(RouteError):
                    opencode.parse(events, participant()["model"], stage)

    def test_managed_config_rejected_before_any_request(self):
        with patch.object(opencode.sys, "platform", "darwin"), patch.object(opencode.Path, "exists", return_value=True):
            with self.assertRaisesRegex(RouteError, "managed OpenCode configuration"):
                opencode._reject_managed_config()


if __name__ == "__main__":
    unittest.main()

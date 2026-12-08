"""Configuration failures are explicit and never trigger route discovery."""

import copy
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from council_runtime.common import RouteError  # noqa: E402
from council_runtime.config import load_config  # noqa: E402
GEMINI_VERSION = "0.72.0"

GEMINI_MODEL = "fixture-gemini-model"
OPENCODE_VERSION = "2.4.4"


def valid_config():
    return {
        "schema_version": 1,
        "chairman": {"type": "codex-chat"},
        "participants": [
            {"id": "seat-alpha", "type": "openai-compatible", "model": "model-alpha",
             "base_url": "https://api.example.invalid/v1", "auth": {"mode": "env", "env": "ALPHA_KEY"}},
            {"id": "seat-beta", "type": "openai-compatible", "model": "model-beta",
             "base_url": "https://api.example.invalid/v1", "auth": {"mode": "env", "env": "BETA_KEY"}},
        ],
    }


def cli_seat(kind):
    if kind == "gemini":
        return {"id": "google-seat", "type": "gemini", "model": GEMINI_MODEL,
                "version": GEMINI_VERSION, "command": ["/missing/uninvoked/gemini"],
                "auth": {"mode": "oauth", "credentials_file": "~/.gemini/oauth_creds.json"}}
    return {"id": "venice-seat", "type": "opencode", "model": "venice/kimi-k3-1-pro",
            "version": OPENCODE_VERSION, "command": ["/missing/uninvoked/opencode"],
            "auth": {"mode": "opencode_auth_json", "path": "~/.local/share/opencode/auth.json"}}


class ConfigTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "council.json"

    def tearDown(self):
        self.temp.cleanup()

    def load(self, config):
        self.path.write_text(json.dumps(config), encoding="utf-8")
        return load_config(self.path)

    def test_valid_api_defaults_do_not_call_provider_or_resolve_auth(self):
        with patch("council_runtime.api.prepare", side_effect=AssertionError("provider preparation forbidden")):
            config = self.load(valid_config())
        self.assertEqual(config["limits"]["max_context_bytes"], 1_000_000)
        self.assertEqual(config["limits"]["max_snapshot_bytes"], 50_000_000)
        self.assertEqual(config["participants"][0]["auth"], {"mode": "env", "env": "ALPHA_KEY"})

    def test_review_repair_is_opt_in_and_accepts_one_request_only(self):
        self.assertEqual(self.load(valid_config())["review_repair"], {"max_requests": 0})
        for count in (0, 1):
            config = valid_config()
            config["review_repair"] = {"max_requests": count}
            self.assertEqual(self.load(config)["review_repair"], {"max_requests": count})
        for value in (None, [], {}, {"max_requests": True}, {"max_requests": 2},
                      {"max_requests": -1}, {"max_requests": 1, "model": "other"}):
            config = valid_config()
            config["review_repair"] = value
            with self.subTest(value=value), self.assertRaises(RouteError):
                self.load(config)

    def test_valid_cli_config_does_not_require_binary_or_credentials_yet(self):
        config = valid_config()
        config["participants"] = [cli_seat("gemini"), cli_seat("opencode")]
        with patch("council_runtime.gemini.prepare", side_effect=AssertionError("no invocation")), \
                patch("council_runtime.opencode.prepare", side_effect=AssertionError("no invocation")):
            self.assertEqual(len(self.load(config)["participants"]), 2)

    def test_web_search_requires_a_boolean_and_a_supported_route(self):
        for value in ("true", 1, None, []):
            config = valid_config()
            config["participants"][0]["web_search"] = value
            with self.assertRaises(RouteError):
                self.load(config)
        config = valid_config()
        config["participants"][0]["web_search"] = True
        with self.assertRaises(RouteError):
            self.load(config)
        config["participants"] = [cli_seat("opencode"), cli_seat("gemini")]
        config["participants"][0]["web_search"] = True
        self.assertTrue(self.load(config)["participants"][0]["web_search"])
        config["participants"][1]["web_search"] = True
        with self.assertRaises(RouteError):
            self.load(config)

    def test_missing_or_unknown_top_level_fields_and_wrong_schema_types(self):
        for value in [True, 1.0, "1", None, 2]:
            config = valid_config()
            config["schema_version"] = value
            with self.subTest(schema=value), self.assertRaises(RouteError):
                self.load(config)
        for value in [[], None, "configuration", {"participants": []}]:
            with self.subTest(config=value), self.assertRaises(RouteError):
                self.load(value)
        config = valid_config()
        config["fallback"] = "another-provider"
        with self.assertRaises(RouteError):
            self.load(config)

    def test_only_codex_chat_chairman_is_supported(self):
        for value in ["codex-chat", None, {}, {"type": "api"}, {"type": "codex-chat", "model": "other"}]:
            config = valid_config()
            config["chairman"] = value
            with self.subTest(chairman=value), self.assertRaises(RouteError):
                self.load(config)
        config = valid_config()
        del config["chairman"]
        self.assertEqual(len(self.load(config)["participants"]), 2)

    def test_panel_bounds_and_invalid_participant_containers(self):
        original = valid_config()
        for participants in [None, "auto", [], original["participants"][:1], original["participants"] * 7,
                             [None, original["participants"][1]], [[], original["participants"][1]]]:
            config = copy.deepcopy(original)
            config["participants"] = participants
            with self.subTest(participants=participants), self.assertRaises(RouteError):
                self.load(config)

    def test_ids_types_and_models_reject_malformed_values(self):
        cases = {
            "id": [None, [], "a", "../escape", "Uppercase", "seat/beta", "chairman", "a" * 65],
            "type": [None, [], {}, 3, "auto", "agy", "simulated"],
            "model": [None, [], {}, "", "auto model", "model\x00bad", "model\nnext", "\ud800", "a" * 201],
        }
        for field, invalid in cases.items():
            for value in invalid:
                config = valid_config()
                config["participants"][0][field] = value
                with self.subTest(field=field, value=repr(value)), self.assertRaises(RouteError):
                    self.load(config)
        config = valid_config()
        config["participants"][1]["id"] = config["participants"][0]["id"]
        with self.assertRaises(RouteError):
            self.load(config)

    def test_duplicate_routes_are_detected_after_url_normalization(self):
        for endpoint in ["https://api.example.invalid/v1", "https://API.EXAMPLE.INVALID/v1/",
                         "https://api.example.invalid:443/v1///"]:
            config = valid_config()
            config["participants"][1]["model"] = "model-alpha"
            config["participants"][1]["base_url"] = endpoint
            with self.subTest(endpoint=endpoint), self.assertRaisesRegex(RouteError, "Duplicate model route"):
                self.load(config)
        config = valid_config()
        config["participants"] = [cli_seat("opencode"), cli_seat("opencode")]
        config["participants"][1]["id"] = "second-venice-seat"
        with self.assertRaisesRegex(RouteError, "Duplicate model route"):
            self.load(config)

    def test_inline_secrets_and_implicit_auth_modes_are_rejected(self):
        auth_values = [None, [], {}, {"mode": "auto"}, {"mode": []}, {"mode": "env", "env": ["KEY"]},
                       {"mode": "env", "env": ""}, {"mode": "env", "env": "KEY", "key": "INLINE_SECRET_SENTINEL"},
                       {"mode": "env", "api_key": "INLINE_SECRET_SENTINEL"},
                       {"mode": "env", "env": "KEY\nBAD"}, {"mode": "env", "env": "actual key with spaces"}]
        for auth in auth_values:
            config = valid_config()
            config["participants"][0]["auth"] = auth
            with self.subTest(auth=auth), self.assertRaises(RouteError):
                self.load(config)
        for kind in ["gemini", "opencode"]:
            config = valid_config()
            config["participants"][0] = cli_seat(kind)
            config["participants"][0]["auth"]["api_key"] = "INLINE_SECRET_SENTINEL"
            with self.subTest(kind=kind), self.assertRaises(RouteError):
                self.load(config)
        for field in ["api_key", "headers", "fallback_model", "tools", "permission"]:
            config = valid_config()
            config["participants"][0][field] = "INLINE_SECRET_SENTINEL"
            with self.subTest(field=field), self.assertRaises(RouteError):
                self.load(config)

    def test_auth_paths_are_explicit_and_auth_values_are_strings(self):
        for kind, field in [("gemini", "credentials_file"), ("opencode", "path")]:
            for value in ["relative/auth.json", "~other-user/auth.json", "auth\x00.json", [], {}, 1, True]:
                config = valid_config()
                config["participants"][0] = cli_seat(kind)
                config["participants"][0]["auth"][field] = value
                with self.subTest(kind=kind, value=value), self.assertRaises(RouteError):
                    self.load(config)

    def test_cli_prefix_flags_and_malformed_legacy_versions_are_rejected(self):
        for kind in ["gemini", "opencode"]:
            for command in ["gemini --model other", [], [None], ["tool", "bad\x00arg"],
                            ["tool", "--model", "other"], ["node", "--require", "untrusted.js"]]:
                config = valid_config()
                config["participants"][0] = cli_seat(kind)
                config["participants"][0]["command"] = command
                with self.subTest(kind=kind, command=command), self.assertRaises(RouteError):
                    self.load(config)
            invalid = [None, [], 1, True, "", " ", "bad\x00value"]
            for version in invalid:
                config = valid_config()
                config["participants"][0] = cli_seat(kind)
                config["participants"][0]["version"] = version
                with self.subTest(kind=kind, version=version), self.assertRaises(RouteError):
                    self.load(config)

    def test_cli_versions_are_ignored_without_changing_the_input_or_route(self):
        codex = {"id": "codex-seat", "type": "codex_exec", "model": "fixture-model",
                 "command": ["/missing/uninvoked/codex"], "reasoning_effort": "high",
                 "auth": {"mode": "chatgpt_file", "path": "~/.codex/auth.json"}}
        agy = {"id": "agy-seat", "type": "antigravity", "model": "fixture-model",
               "command": ["/missing/uninvoked/agy"], "auth": {"mode": "google_subscription"}}
        for seat in (cli_seat("opencode"), cli_seat("gemini"), codex, agy):
            for version in (None, "2.4.5", "0.174.0", "0.173.0-alpha.4.1", "latest", "old release"):
                selected = dict(seat)
                selected.pop("version", None)
                if version is not None:
                    selected["version"] = version
                config = valid_config()
                config["participants"][0] = selected
                original = copy.deepcopy(config)
                with self.subTest(kind=seat["type"], version=version):
                    loaded = self.load(config)["participants"][0]
                    self.assertEqual(loaded, {key: value for key, value in selected.items() if key != "version"})
                    self.assertEqual(config, original)

    def test_api_url_auth_or_query_and_insecure_hosts_are_rejected(self):
        values = [None, [], {}, 1, "", "https://api.example.invalid/path with space", "https://[invalid",
                  "https://api.example.invalid:bad/v1", "https://api.example.invalid:99999/v1",
                  "https://api.example.invalid:0/v1", "https://user:secret@api.example.invalid/v1",
                  "https://api.example.invalid/v1?key=secret", "https://api.example.invalid/v1#secret",
                  "http://api.example.invalid/v1", "file:///tmp/private", "http://127.0.0.1:1234/v1"]
        for endpoint in values:
            config = valid_config()
            config["participants"][0]["base_url"] = endpoint
            with self.subTest(endpoint=endpoint), self.assertRaises(RouteError):
                self.load(config)
        config = valid_config()
        config["participants"][0].update(base_url="http://127.0.0.1:1234/v1", allow_http_loopback=True)
        self.load(config)
        for flag in ["true", 1, None, []]:
            config["participants"][0]["allow_http_loopback"] = flag
            with self.subTest(flag=flag), self.assertRaises(RouteError):
                self.load(config)

    def test_numeric_limits_reject_bools_nonfinite_values_and_wrong_types(self):
        for field, values in {
            "timeout_seconds": [True, "60", None, 0, -1, 3601, float("nan"), float("inf")],
            "max_tokens": [True, "4096", 0, -1, 131073, 3.5, [], None],
        }.items():
            for value in values:
                config = valid_config()
                config["participants"][0][field] = value
                with self.subTest(field=field, value=value), self.assertRaises(RouteError):
                    self.load(config)
        for limits in [None, [], {"unknown": 3}, {"max_context_bytes": True}, {"max_context_bytes": 1023},
                       {"max_output_bytes": 100_000_001}, {"max_snapshot_bytes": "1024"}]:
            config = valid_config()
            config["limits"] = limits
            with self.subTest(limits=limits), self.assertRaises(RouteError):
                self.load(config)

    def test_duplicate_json_keys_and_invalid_files_are_rejected(self):
        for contents in ["not JSON", '{"schema_version":1,"schema_version":1}',
                         json.dumps(valid_config()).replace('"env": "ALPHA_KEY"', '"env":"FIRST", "env":"SECOND"')]:
            self.path.write_text(contents)
            with self.subTest(contents=contents), self.assertRaises(RouteError):
                load_config(self.path)
        self.path.unlink()
        with self.assertRaises(RouteError):
            load_config(self.path)


if __name__ == "__main__":
    unittest.main()

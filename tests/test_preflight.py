"""Check local preflight with stand-in executables and credentials."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from council_runtime import antigravity, gemini, opencode
from council_runtime.common import PreparedCommand, RouteError
from council_runtime.compatibility import CompatibilityError
from council_runtime.preflight import preflight

GEMINI_VERSION = "0.72.0"
OPENCODE_VERSION = "2.4.4"
ANTIGRAVITY_VERSION = "1.5.23"


def launcher(path: Path, body: str) -> str:
    path.write_text(body, encoding="utf-8")
    path.chmod(0o700)
    return str(path)


def gemini_seat(command: str) -> dict:
    return {"id": "google", "type": "gemini", "command": [command], "version": GEMINI_VERSION,
            "model": "fixture-google-model", "auth": {"mode": "api_key", "env": "SELECTED_GOOGLE_KEY"}}


def api_seat() -> dict:
    return {"id": "api", "type": "openai-compatible", "model": "test-model",
            "base_url": "https://example.invalid/v1", "auth": {"mode": "env", "env": "SELECTED_API_KEY"}}


class PreflightTests(unittest.TestCase):
    def test_extension_override_uses_the_learned_round_base(self):
        config = {"timeout_seconds": 600, "participants": [api_seat()]}
        estimate = {"estimate_seconds": 900, "samples": 40, "reason": "ready"}
        with patch("council_runtime.timeouts.LatencyHistory.estimate", return_value=estimate):
            result = preflight(config, {"SELECTED_API_KEY": "fixture"}, max_extensions_override=3)
        self.assertEqual(result["automatic"]["max_extensions"], 3)
        for plan in result["stages"].values():
            self.assertEqual(plan["base_seconds"], 900)
            self.assertEqual(plan["step_seconds"], 450)
            self.assertEqual(plan["max_seconds"], 2250)
            self.assertEqual(plan["extensions_used"], 0)
        self.assertEqual(result["provider_calls"], 0)

    def test_zero_extensions_preserves_history_learning(self):
        config = {"timeout_seconds": 600, "participants": [api_seat()]}
        estimate = {"estimate_seconds": 900, "samples": 40, "reason": "ready"}
        with patch("council_runtime.timeouts.LatencyHistory.estimate", return_value=estimate) as history:
            result = preflight(config, {"SELECTED_API_KEY": "fixture"}, max_extensions_override=0)
        self.assertEqual(history.call_count, 2)
        self.assertTrue(result["automatic"]["enabled"])
        for plan in result["stages"].values():
            self.assertEqual(plan["base_seconds"], 900)
            self.assertEqual(plan["max_seconds"], 900)

    def test_credential_fallback_recalculates_step_and_maximum(self):
        config = {"timeout_seconds": 600, "participants": [api_seat()]}
        estimate = {"estimate_seconds": 900, "samples": 40, "reason": "ready"}
        check = {"participant_id": "api", "status": "ready", "credential_expires_at": 1800}
        with (patch("council_runtime.timeouts.LatencyHistory.estimate", return_value=estimate),
              patch("council_runtime.preflight._check", return_value=check),
              patch("council_runtime.preflight.time.time", return_value=1000)):
            result = preflight(config, {}, max_extensions_override=3)
        for plan in result["stages"].values():
            self.assertEqual(plan["base_seconds"], 600)
            self.assertEqual(plan["step_seconds"], 300)
            self.assertEqual(plan["max_seconds"], 1500)
            self.assertEqual(plan["reason"], "credential_lifetime")
        self.assertNotIn("credential_expires_at", result["participants"][0])

    def test_extension_override_does_not_enable_automation(self):
        config = {"auto_timeout": {"enabled": False}, "participants": [api_seat()]}
        result = preflight(config, {"SELECTED_API_KEY": "fixture"}, max_extensions_override=3)
        self.assertFalse(result["automatic"]["enabled"])
        self.assertEqual(result["automatic"]["max_extensions"], 3)

    def test_fixed_timeout_and_extension_override_fail_before_route_checks(self):
        with patch("council_runtime.preflight._check", side_effect=AssertionError("No route check expected")):
            with self.assertRaises(RouteError):
                preflight({"participants": [api_seat()]}, {}, timeout_override=600, max_extensions_override=2)

    def test_missing_gemini_does_not_block_other_routes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            executable = launcher(root / "opencode", "#!/bin/sh\n"
                                  'test "$#" = 1 && test "$1" = --version || exit 8\n'
                                  'test -z "$VENICE_API_KEY$HTTP_PROXY$OPENAI_API_KEY" || exit 9\n'
                                  'test -f "$OPENCODE_CONFIG_DIR/opencode.json" || exit 10\n'
                                  f'printf "{OPENCODE_VERSION}\\n"\n')
            venice = {"id": "venice", "type": "opencode", "command": [executable],
                      "version": OPENCODE_VERSION, "model": "venice/test-model",
                      "auth": {"mode": "env", "env": "SELECTED_VENICE_KEY"}}
            missing = gemini_seat(str(root / "missing"))
            compatibility = {"version": OPENCODE_VERSION, "binary_sha256": "fixture-digest",
                             "compatibility": {"status": "verified", "cached": False}}
            with (patch.object(opencode, "_reject_managed_config"),
                  patch("council_runtime.compatibility.ensure", return_value=compatibility),
                  patch.dict(os.environ, {"VENICE_API_KEY": "other-key"})):
                result = preflight({"participants": [missing, venice, api_seat()]},
                                   {"SELECTED_VENICE_KEY": "fixture-venice", "SELECTED_API_KEY": "fixture-api"})

        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["provider_calls"], 0)
        google, venice, api = result["participants"]
        self.assertEqual(google["status"], "unavailable")
        self.assertEqual(google["failed_check"], "executable")
        self.assertEqual(venice["status"], "ready")
        self.assertEqual(venice["checks"]["cli_version"], OPENCODE_VERSION)
        self.assertEqual(venice["checks"]["first_opinion_tools"], ["glob", "grep", "read"])
        self.assertEqual(venice["checks"]["peer_review_tools"], [])
        self.assertEqual(api["status"], "ready")
        self.assertEqual(api["checks"]["first_opinion_tools"], [])
        self.assertEqual(api["provider_authorization"], "not_checked")
        self.assertNotIn("fixture-venice", json.dumps(result))
        self.assertNotIn("fixture-api", json.dumps(result))

    def test_gemini_resolves_node_shebang_and_reports_the_checked_build(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cli_bin, node_bin = root / "cli-bin", root / "node-bin"
            cli_bin.mkdir()
            node_bin.mkdir()
            executable = launcher(cli_bin / "gemini", "#!/usr/bin/env node\n")
            node = node_bin / "node"

            def check(node_version: str, cli_version: str) -> dict:
                launcher(node, "#!/bin/sh\n"
                         'test -z "$NODE_OPTIONS$GEMINI_API_KEY$SELECTED_GOOGLE_KEY" || exit 8\n'
                         f'if [ "$#" = 1 ] && [ "$1" = --version ]; then printf "{node_version}\\n"; exit; fi\n'
                         f'test "$#" = 2 && test "$1" = "{executable}" && test "$2" = --version || exit 9\n'
                         'test -f "$GEMINI_CLI_HOME/.gemini/settings.json" || exit 10\n'
                         f'printf "{cli_version}\\n"\n')
                with patch.dict(os.environ, {"PATH": str(node_bin), "NODE_OPTIONS": "unselected"}):
                    with patch("council_runtime.compatibility.ensure", return_value={
                            "version": cli_version, "compatibility": {"status": "verified", "cached": False}}):
                        return preflight({"participants": [gemini_seat(executable), api_seat()]},
                                         {"SELECTED_GOOGLE_KEY": "fixture-gemini", "SELECTED_API_KEY": "fixture-api"})

            ready = check("v20.1.2", GEMINI_VERSION)
            old_node = check("v19.9.9", GEMINI_VERSION)
            wrong_cli = check("v20.1.2", "0.71.0")

        self.assertEqual(ready["status"], "ready")
        google = ready["participants"][0]
        self.assertEqual(google["checks"]["node_version"], "v20.1.2")
        self.assertEqual(google["checks"]["cli_version"], GEMINI_VERSION)
        self.assertEqual(google["checks"]["first_opinion_tools"], sorted(gemini.READ_TOOLS))
        self.assertEqual(google["checks"]["peer_review_tools"], [])
        self.assertNotIn("fixture-gemini", json.dumps(ready))
        self.assertEqual(old_node["participants"][0]["failed_check"], "node_version")
        self.assertEqual(wrong_cli["participants"][0]["status"], "ready")
        self.assertEqual(wrong_cli["participants"][0]["checks"]["cli_version"], "0.71.0")

    def test_preflight_reports_actual_versions_for_every_cli(self):
        with tempfile.TemporaryDirectory() as directory:
            executable = launcher(Path(directory) / "cli", "#!/bin/sh\nexit 8\n")
            for kind, baseline, actual in (("opencode", "2.4.4", "2.4.5"), ("codex_exec", "0.173.0", "0.174.0"),
                                            ("gemini", "0.72.0", "0.73.0"), ("antigravity", "1.5.23", "1.5.24")):
                participant = {"id": "checked-cli", "type": kind, "command": [executable],
                               "version": baseline, "model": "fixture-model", "auth": {"mode": "fixture"}}
                metadata = {"version": actual, "binary_sha256": "checked-digest",
                            "compatibility": {"status": "verified", "cached": True}}
                prepared = PreparedCommand([executable], {}, Path(directory), metadata=metadata)
                module = kind
                with patch(f"council_runtime.{module}.prepare", return_value=prepared):
                    result = preflight({"participants": [participant]}, {})
                with self.subTest(kind=kind):
                    checks = result["participants"][0]["checks"]
                    self.assertEqual(result["status"], "ready")
                    self.assertEqual(result["provider_calls"], 0)
                    self.assertEqual(checks["cli_version"], actual)
                    self.assertNotIn("configured_version", checks)
                    self.assertNotIn("warnings", checks)
                    self.assertEqual(checks["binary_sha256"], "checked-digest")
                    self.assertEqual(checks["compatibility"]["status"], "verified")

    def test_incompatible_cli_keeps_the_observed_version_and_failure_without_dispatch(self):
        with tempfile.TemporaryDirectory() as directory:
            executable = launcher(Path(directory) / "cli", "#!/bin/sh\nexit 8\n")
            participant = {"id": "checked-cli", "type": "opencode", "command": [executable],
                           "model": "fixture-model", "auth": {"mode": "fixture"}}
            failure = CompatibilityError("CLI 3.0.0: The shell restriction did not apply.", {
                "version": "3.0.0", "binary_sha256": "checked-digest", "compatibility": {"status": "failed"}})
            with patch.object(opencode, "prepare", side_effect=failure):
                result = preflight({"participants": [participant]}, {})
            seat, = result["participants"]
            self.assertEqual(result["provider_calls"], 0)
            self.assertEqual(seat["status"], "unavailable")
            self.assertEqual(seat["checks"]["cli_version"], "3.0.0")
            self.assertEqual(seat["checks"]["compatibility"]["status"], "failed")
            self.assertIn("shell restriction", seat["error"])

    def test_api_only_checks_the_selected_local_auth_source(self):
        config = {"participants": [api_seat(), {**api_seat(), "id": "second", "model": "another-model"}]}
        with patch("council_runtime.common.subprocess.Popen", side_effect=AssertionError("No subprocess expected")):
            result = preflight(config, {"OPENAI_API_KEY": "unselected-key"})
        self.assertEqual(result["status"], "unavailable")
        self.assertEqual(result["provider_calls"], 0)
        for route in result["participants"]:
            self.assertEqual(route["status"], "unavailable")
            self.assertIn("Missing API credential", route["error"])
        self.assertNotIn("unselected-key", json.dumps(result))

    def test_antigravity_checks_profile_without_claiming_empty_tool_list_or_login(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            executable = launcher(root / "agy", "#!/bin/sh\nexit 8\n")
            participant = {"id": "agy", "type": "antigravity", "command": [executable],
                           "version": ANTIGRAVITY_VERSION, "model": "fixture-model",
                           "auth": {"mode": "google_subscription"}}
            prepared = PreparedCommand([executable], {}, root, keep_raw_output=False)
            with (patch.object(antigravity, "prepare", return_value=prepared) as prepare,
                  patch("council_runtime.common.subprocess.Popen", side_effect=AssertionError("No provider call"))):
                result = preflight({"participants": [participant]}, {})

        prepare.assert_called_once()
        self.assertEqual(result["provider_calls"], 0)
        route = result["participants"][0]
        self.assertEqual(route["provider_authorization"], "not_checked")
        self.assertEqual(route["status"], "ready")
        self.assertEqual(route["checks"]["authorization_source"], "profile_available_locally")
        self.assertEqual(route["checks"]["peer_review_tool_execution"], "denied_by_managed_hook")
        self.assertNotIn("peer_review_tools", route["checks"])

    def test_unavailable_keychain_only_blocks_antigravity(self):
        participant = {"id": "agy", "type": "antigravity", "command": [sys.executable],
                       "version": ANTIGRAVITY_VERSION, "model": "fixture-model",
                       "auth": {"mode": "google_subscription"}}
        api_participant = api_seat()
        with patch.object(antigravity, "prepare", side_effect=RouteError("Cannot find the default macOS Keychain.")):
            result = preflight({"participants": [participant, api_participant]}, {"SELECTED_API_KEY": "fixture"})
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["provider_calls"], 0)
        agy, api = result["participants"]
        self.assertEqual(agy["status"], "unavailable")
        self.assertIn("Keychain", agy["error"])
        self.assertEqual(api["status"], "ready")


if __name__ == "__main__":
    unittest.main()

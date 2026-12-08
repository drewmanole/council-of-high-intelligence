"""Check the native OpenCode policy with local HTTP and test credentials."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from council_runtime import opencode, opencode_probe
from council_runtime.common import RouteError, clean_environment

NATIVE_BIN = os.environ.get("COUNCIL_OPENCODE_TEST_BIN")


@unittest.skipUnless(NATIVE_BIN, "Set COUNCIL_OPENCODE_TEST_BIN to check the native CLI with a local test API")
class NativeOpenCodePolicyTests(unittest.TestCase):
    def exercise(self, stage, *, source_mode=False, web_mode=False):
        result = opencode_probe.exercise([NATIVE_BIN], stage, source_mode=source_mode, web_mode=web_mode)
        self.assertEqual(result["status"], "verified")
        self.assertGreaterEqual(result["requests"], 2)

    def test_stage_one_read_tools_and_external_write_shell_denials(self):
        self.exercise(1)

    def test_stage_two_all_tools_denied(self):
        self.exercise(2)

    def test_file_mode_exposes_only_selected_reads_in_both_rounds(self):
        for stage in (1, 2):
            with self.subTest(stage=stage):
                self.exercise(stage, source_mode=True)

    def test_file_mode_webfetch_and_search_exposure_in_both_rounds(self):
        for stage in (1, 2):
            with self.subTest(stage=stage):
                self.exercise(stage, source_mode=True, web_mode=True)

    def test_snapshot_webfetch_and_search_exposure_in_both_rounds(self):
        for stage in (1, 2):
            with self.subTest(stage=stage):
                self.exercise(stage, web_mode=True)

    def test_prepare_ignores_a_legacy_version_and_reuses_the_binary_check(self):
        with tempfile.TemporaryDirectory(prefix="council-native-cache-") as temporary:
            root = Path(temporary).resolve()
            source_env = {"HOME": str(root), "FIXTURE_KEY": opencode_probe.FIXTURE_KEY}
            participant = {"id": "native", "type": "opencode", "command": [NATIVE_BIN],
                           "model": opencode_probe.MODEL, "version": "2.4.4",
                           "auth": {"mode": "env", "env": "FIXTURE_KEY"}}
            prepared = []
            for stage in (1, 2):
                workspace, state = root / f"workspace-{stage}", root / f"state-{stage}"
                workspace.mkdir()
                plan = opencode.prepare(participant, stage, workspace, state,
                                        clean_environment(state, [NATIVE_BIN]), source_env)
                with plan.execution_guard():
                    self.assertEqual(plan.metadata["compatibility"]["status"], "verified")
                self.assertNotIn("configured_version", plan.metadata)
                self.assertNotIn("warnings", plan.metadata)
                prepared.append(plan.metadata)
            self.assertFalse(prepared[0]["compatibility"]["cached"])
            self.assertTrue(prepared[1]["compatibility"]["cached"])
            self.assertEqual(prepared[0]["binary_sha256"], prepared[1]["binary_sha256"])

    def test_probe_checks_the_selected_model_without_an_unrelated_catalog_dependency(self):
        result = opencode_probe.exercise([NATIVE_BIN], 1, model="venice/deepseek-v4-1-flash-1017-uncensored")
        self.assertEqual(result["status"], "verified")

    def test_selected_builtin_openai_compatible_module_preserves_source_isolation(self):
        provider = {"id": "openai", "package": "@opencode/ai/providers/openai-compatible",
                    "base_url": "https://api.openai.com/v1"}
        for stage in (1, 2):
            with self.subTest(stage=stage):
                result = opencode_probe.exercise([NATIVE_BIN], stage, model="openai/gpt-6-astra",
                                                provider=provider, source_mode=True)
                self.assertEqual(result["status"], "verified")
        opencode_probe.unknown_model([NATIVE_BIN], provider=provider)

    def test_missing_builtin_provider_module_fails_the_offline_check(self):
        provider = {"id": "openai", "package": "@opencode/ai/providers/council-module-not-installed",
                    "base_url": "https://api.openai.com/v1"}
        with self.assertRaises(RouteError):
            opencode_probe.exercise([NATIVE_BIN], 1, model="openai/gpt-6-astra", provider=provider)

    def test_unknown_selected_model_fails_without_fallback(self):
        opencode_probe.unknown_model([NATIVE_BIN])


if __name__ == "__main__":
    unittest.main()

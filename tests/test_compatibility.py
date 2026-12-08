"""Test CLI contract caching and rejection before provider execution."""

import json
import os
import shutil
import platform
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from council_runtime import compatibility, compatibility_worker
from council_runtime.common import RouteError


class CompatibilityTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.command = self.root / "cli"
        self.command.write_bytes(b"\x7fELFfixture-native-build")
        self.state = self.root / "state"
        self.source_env = {"HOME": str(self.root)}
        self.probe = Mock()
        version = patch.object(compatibility, "_version", return_value="2.4.5")
        self.version_probe = version.start()
        self.addCleanup(version.stop)

    def check(self, **changes):
        arguments = {"adapter": "opencode", "probe": self.probe}
        arguments.update(changes)
        return compatibility.ensure([str(self.command)], self.state, self.source_env, **arguments)

    def test_updated_version_passes_with_observed_build_without_version_warning(self):
        result = self.check()
        self.assertEqual(result["version"], "2.4.5")
        self.assertNotIn("configured_version", result)
        self.assertEqual(result["compatibility"]["status"], "verified")
        self.assertFalse(result["compatibility"]["cached"])
        self.assertNotIn("warnings", result)
        self.assertEqual(len(result["binary_sha256"]), 64)
        self.probe.assert_called_once()

    def test_linux_dispatches_supported_contracts_without_external_cli_discovery(self):
        request = {"command": ["/fixture/cli"], "profile": {
            "model": "fixture-model", "source_mode": False, "web_search": False}}
        for adapter in ("opencode", "gemini", "antigravity"):
            module = Mock()
            with self.subTest(adapter=adapter), patch.object(compatibility_worker.importlib, "import_module", return_value=module) as load:
                compatibility_worker.run_probe(dict(request, adapter=adapter))
                load.assert_called_once_with("council_runtime." + adapter + "_probe")
                module.run.assert_called_once_with(["/fixture/cli"], model="fixture-model", source_mode=False, web_mode=False)
        with self.assertRaisesRegex(RouteError, "not supported"):
            compatibility_worker.run_probe(dict(request, adapter="untrusted_module"))
        with self.assertRaisesRegex(RouteError, "tool modes"):
            compatibility_worker.run_probe(dict(request, adapter="gemini", profile={**request["profile"], "web_search": 1}))

    def test_binary_or_adapter_changes_require_new_checks(self):
        self.check()
        self.assertTrue(self.check()["compatibility"]["cached"])
        self.command.write_bytes(b"\x7fELFnext-native-build")
        self.assertFalse(self.check()["compatibility"]["cached"])
        with patch.object(compatibility, "_contract_digest", return_value="new-contract"):
            self.assertFalse(self.check()["compatibility"]["cached"])
        self.assertEqual(self.probe.call_count, 3)

    def test_cache_hit_uses_the_verified_version_without_a_cli_or_probe(self):
        self.check()
        self.version_probe.side_effect = AssertionError("A cache hit must not start the CLI.")
        self.probe.side_effect = AssertionError("A cache hit must not repeat the probe.")
        with patch.object(compatibility, "state_lock", side_effect=AssertionError("A cache hit must not write a lock.")):
            result = self.check()
        self.assertTrue(result["compatibility"]["cached"])
        self.assertEqual(result["version"], "2.4.5")

    def test_selected_model_and_tool_mode_have_separate_results(self):
        for profile in ({"model": "first", "web_search": False},
                        {"model": "second", "web_search": False},
                        {"model": "second", "web_search": True}):
            self.assertFalse(self.check(profile=profile)["compatibility"]["cached"])
            self.assertTrue(self.check(profile=profile)["compatibility"]["cached"])
        self.assertEqual(self.probe.call_count, 3)

    def test_wrapper_arguments_and_script_changes_have_distinct_identities(self):
        script = self.root / "wrapper.py"
        script.write_text("print('fixture')")
        first = compatibility.fingerprint([str(self.command), str(script), "opencode", str(self.root)])
        other = compatibility.fingerprint([str(self.command), str(script), "gemini", str(self.root)])
        self.assertFalse(first["cacheable"])
        self.assertNotEqual(first["command_sha256"], other["command_sha256"])
        script.write_text("print('changed fixture')")
        changed = compatibility.fingerprint([str(self.command), str(script), "opencode", str(self.root)])
        self.assertNotEqual(first["command_sha256"], changed["command_sha256"])

    def test_bundle_resource_changes_invalidate_the_executable_contract(self):
        bundle = self.root / "CodexCLI.app"
        executable = bundle / "Contents/MacOS/codex"
        executable.parent.mkdir(parents=True)
        executable.write_bytes(self.command.read_bytes())
        resource = bundle / "Contents/Info.plist"
        resource.write_text("")
        first = compatibility.fingerprint([str(executable)])
        resource.write_text("changed signed resource")
        changed = compatibility.fingerprint([str(executable)])
        self.assertEqual(first["binary_sha256"], changed["binary_sha256"])
        self.assertNotEqual(first["command_sha256"], changed["command_sha256"])

    def test_bundle_link_redirection_is_a_different_contract(self):
        bundle = self.root / "CodexCLI.app"
        executable = bundle / "Contents/MacOS/codex"
        executable.parent.mkdir(parents=True)
        executable.write_bytes(self.command.read_bytes())
        for name in ("A", "B"):
            directory = bundle / "Contents" / name
            directory.mkdir()
            (directory / "policy.json").write_text(name)
        link = bundle / "Contents/Resources"
        link.symlink_to("A", target_is_directory=True)
        first = compatibility.fingerprint([str(executable)])
        link.unlink()
        link.symlink_to("B", target_is_directory=True)
        self.assertNotEqual(first["command_sha256"], compatibility.fingerprint([str(executable)])["command_sha256"])
        link.unlink()
        link.symlink_to(self.root, target_is_directory=True)
        with self.assertRaisesRegex(RouteError, "external symbolic link"):
            compatibility.fingerprint([str(executable)])

    def test_missing_linux_isolation_has_an_environment_error(self):
        from types import SimpleNamespace
        with (patch.object(compatibility.platform, "system", return_value="Linux"),
              patch.object(compatibility.os, "stat", return_value=SimpleNamespace(st_ino=25)),
              patch.object(compatibility.shutil, "which", return_value=None)):
            with self.assertRaisesRegex(RouteError, "requires bubblewrap"):
                compatibility.offline_command(["/fixture/opencode"])

    @unittest.skipUnless(platform.system() == "Darwin", "This native network isolation check requires macOS.")
    def test_native_isolation_denies_external_connections(self):
        from council_runtime.common import clean_environment, run_process
        state = self.root / "offline-native"
        source = "import socket; s=socket.socket(); s.settimeout(1)\ntry: s.connect(('192.0.2.1', 80))\nexcept PermissionError: print('external-network-denied')"
        command = compatibility.offline_command([sys.executable, "-I", "-c", source])
        result = run_process(command, cwd=self.root, env=clean_environment(state), timeout=5)
        self.assertEqual(result.status, "ok")
        self.assertEqual(result.stdout.strip(), "external-network-denied")

    def test_isolated_copies_reuse_content_bound_results(self):
        self.check()
        copy = self.root / "isolated-cli"
        shutil.copyfile(self.command, copy)
        result = compatibility.ensure([str(copy)], self.state, self.source_env, adapter="opencode", probe=self.probe)
        self.assertTrue(result["compatibility"]["cached"])
        self.probe.assert_called_once()

    def test_failed_or_stale_probe_does_not_create_a_success_record(self):
        self.probe.side_effect = RouteError("The shell restriction did not apply.")
        with self.assertRaisesRegex(compatibility.CompatibilityError, "shell restriction") as failure:
            self.check()
        self.assertEqual(failure.exception.metadata["version"], "2.4.5")
        self.assertEqual(failure.exception.metadata["compatibility"]["status"], "failed")
        self.probe.side_effect = None
        self.assertFalse(self.check()["compatibility"]["cached"])
        self.command.write_bytes(b"\x7fELFanother-build")
        self.probe.side_effect = lambda: self.command.write_bytes(b"\x7fELFchanged-during-check")
        with self.assertRaisesRegex(RouteError, "changed during"):
            self.check()

    def test_collection_preparation_keeps_failed_compatibility_metadata(self):
        from council_runtime.runner import _prepare
        snapshot = self.root / "snapshot"
        snapshot.mkdir()
        (snapshot / "source.txt").write_text("Synthetic source.")
        metadata = {"version": "3.0.0", "binary_sha256": "checked-digest",
                    "compatibility": {"status": "failed"}}
        failure = compatibility.CompatibilityError("CLI 3.0.0: The shell restriction did not apply.", metadata)
        participant = {"id": "fixture", "type": "opencode", "command": [sys.executable],
                       "model": "fixture-model", "auth": {"mode": "env", "env": "FIXTURE_KEY"}}
        with patch("council_runtime.opencode.prepare", side_effect=failure):
            record, prepared = _prepare(participant, 1, self.root / "run", snapshot, {}, "fixture-hash", prompt_bytes=100)
        self.assertIsNone(prepared)
        self.assertEqual(record["status"], "unavailable")
        self.assertEqual(record["attempts"], 0)
        self.assertEqual(record["route"]["contract"], metadata)

    def test_guard_rejects_changes_before_credentials_or_dispatch(self):
        result = self.check()
        with compatibility.execution_guard(result):
            pass
        self.command.write_bytes(b"\x7fELFchanged-after-prepare")
        with self.assertRaisesRegex(RouteError, "changed after preparation"):
            with compatibility.execution_guard(result):
                self.fail("An unverified CLI must not start.")

    def test_untrusted_cache_record_is_not_accepted(self):
        self.check()
        record, = (self.root / ".cache/council/compatibility").glob("*.json")
        record.chmod(0o666)
        self.assertFalse(self.check()["compatibility"]["cached"])
        self.assertEqual(self.probe.call_count, 2)

    def test_interpreted_launchers_are_rechecked_without_native_cache(self):
        self.command.write_bytes(b"#!/bin/sh\nexit 0\n")
        self.check()
        self.assertFalse(self.check()["compatibility"]["cached"])
        self.assertEqual(self.probe.call_count, 2)

    def test_version_probe_uses_private_state_without_selected_credentials(self):
        self.state.mkdir()
        fake = Mock(status="ok", stdout="opencode v2.4.5\n")
        with (patch.object(compatibility, "offline_command", side_effect=lambda command: command),
              patch.object(compatibility, "run_process", return_value=fake) as run):
            version = CompatibilityTests._version_original([str(self.command)], self.state)
        self.assertEqual(version, "2.4.5")
        env = run.call_args.kwargs["env"]
        self.assertNotEqual(env["HOME"], str(self.root))
        self.assertFalse(any(name in env for name in ("VENICE_API_KEY", "OPENAI_API_KEY", "COUNCIL_CONFIG")))


CompatibilityTests._version_original = staticmethod(compatibility._version)

"""Check the managed Antigravity profile and tool policy without signing in."""

import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from council_runtime import antigravity_profile as profile
from council_runtime.common import ProcessResult, RouteError, write_private


class AntigravityProfileTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="agy-profile-test-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.home = self.root / "agy-home"
        self.workspace = self.root / "workspace"
        self.state = self.root / "state"
        self.workspace.mkdir()
        self.state.mkdir()
        self.settings = self.home / ".gemini/antigravity-cli/settings.json"
        self.keychain = self.enterContext(patch.object(profile, "configure_keychain"))

    def prepare(self, stage=1, *, source_files=None, web_search=False):
        base_env = {"HOME": "/unexpected/home", "XDG_DATA_HOME": "/unexpected/data", "TMPDIR": str(self.state),
                    "GOOGLE_GEMINI_BASE_URL": "https://unexpected.invalid", "GEMINI_API_KEY": "test-key", "AGY_ADC_AUTH": "true"}
        return profile.prepare_profile(self.home, base_env, stage=stage, workspace=self.workspace, state=self.state,
                                       source_files=source_files, web_search=web_search)

    def legacy_profile(self, version=1):
        self.home.mkdir(mode=0o700)
        files = profile._managed_files(self.home, "/usr/bin/python3")
        for stage, name in profile.AGENT_BY_STAGE.items():
            files[profile._CUSTOM / "agents" / f"{name}.md"] = profile._agent(name, stage, web_capable=False)
        files[profile._HOOK] = (Path(__file__).parent / f"fixtures/antigravity_hook_v{3 if version == 3 else 2}.txt").read_text()
        if version == 1:
            files[profile._MARKER] = '{"version":1}\n'
        else:
            marker = json.loads(files[profile._MARKER])
            marker["version"] = version
            marker["managed"] = {str(path): profile._fingerprint(path, text) for path, text in files.items() if path != profile._MARKER}
            files[profile._MARKER] = profile._document(marker)
        for path, value in files.items():
            write_private(self.home / path, value)
        write_private(self.settings, '{ "trustedWorkspaces": ["/some/workspace"], "useG1Credits": false }\n')
        return files

    def event(self, name, *, path=None, tool="read_file", session="session-id", cwd=None):
        workspace = str(self.workspace if cwd is None else cwd)
        payload = {"hookEventName": name, "cwd": workspace, "workspacePaths": [workspace], "conversationId": session}
        if name == "PreToolUse":
            payload["toolCall"] = {"name": tool, "args": {"Path": str(path)}}
        return payload

    def hook(self, env, event):
        command = [sys.executable, "-I", "-B", str(self.home / ".council-agy-hook.py"), event["hookEventName"]]
        result = subprocess.run(command, input=json.dumps(event), env=env, capture_output=True, text=True, check=True)
        self.assertEqual(result.stderr, "")
        return json.loads(result.stdout)

    def test_web_policy_is_bound_to_the_session_and_receipt_in_each_round(self):
        profile.initialize_profile(self.home)
        for stage in (1, 2):
            with self.subTest(stage=stage):
                env, verify = self.prepare(stage, web_search=True)
                self.assertEqual(self.hook(env, self.event("PreInvocation")), {})
                self.assertEqual(verify(), "session-id")
                for tool in ("search_web",):
                    event = self.event("PreToolUse", tool=tool)
                    event["toolCall"]["args"] = {"Query": "synthetic query"}
                    self.assertEqual(self.hook(env, event), {"decision": "allow"})
                    event["conversationId"] = "other-session"
                    self.assertEqual(self.hook(env, event)["decision"], "deny")
                self.assertEqual(self.hook(env, self.event("PreToolUse", tool="command"))["decision"], "deny")
                changed = dict(env)
                changed.pop(profile.WEB_SEARCH_ENV)
                self.assertEqual(self.hook(changed, self.event("PreToolUse", tool="search_web"))["decision"], "deny")
                disabled, _ = self.prepare(stage)
                self.hook(disabled, self.event("PreInvocation"))
                self.assertEqual(self.hook(disabled, self.event("PreToolUse", tool="search_web"))["decision"], "deny")

    def test_refresh_upgrades_version_three_and_preserves_account(self):
        self.legacy_profile(version=3)
        token = self.home / ".gemini/antigravity-cli/oauth_creds.json"
        token.write_text('{"test":"account"}')
        settings = self.settings.read_bytes()
        with self.assertRaisesRegex(RouteError, "refresh"):
            self.prepare(web_search=True)
        profile.refresh_profile(self.home)
        self.assertEqual(token.read_text(), '{"test":"account"}')
        self.assertEqual(self.settings.read_bytes(), settings)
        self.prepare(web_search=True)

    def test_profile_uses_managed_hooks_and_disables_bundled_swarm(self):
        self.assertEqual(profile.initialize_profile(self.home), self.home)
        self.assertEqual(stat.S_IMODE(self.home.stat().st_mode), 0o700)
        custom = self.home / ".gemini/config"
        self.assertEqual(json.loads((custom / "config.json").read_text()), {"plugins": {"swarm": {"enabled": False}}})
        self.assertEqual(json.loads((custom / "mcp_config.json").read_text()), {"mcpServers": {}})
        self.assertEqual({p.stem for p in (custom / "agents").iterdir()}, set(profile.AGENT_BY_STAGE.values()))
        self.assertIn("inheritCustomizations: true", (custom / "agents/council-text.md").read_text())
        self.assertEqual(profile.initialize_profile(self.home), self.home)
        self.settings.write_text("{}")
        (custom / ".migrated").touch()
        projects = custom / "projects"
        projects.mkdir()
        (projects / "default-cli-project.json").write_text(json.dumps({
            "id": "default-cli-project", "name": "CLI Project", "projectResources": {},
        }))
        self.prepare()

    def test_rejects_an_existing_unmanaged_profile_without_overwriting(self):
        self.home.mkdir(mode=0o700)
        seed = self.home / "sentinel"
        seed.write_text("preserve this file")
        with self.assertRaises(RouteError):
            profile.initialize_profile(self.home)
        self.assertEqual(seed.read_text(), "preserve this file")
        self.assertFalse(self.settings.exists())
        self.keychain.assert_not_called()

    def test_profile_setup_refresh_and_prepare_check_the_keychain(self):
        profile.initialize_profile(self.home)
        self.keychain.assert_called_with(self.home, create=True)
        self.keychain.reset_mock()
        with patch.object(profile, "_write_refresh_file") as write:
            profile.refresh_profile(self.home)
        write.assert_not_called()
        self.keychain.assert_called_with(self.home, create=True)
        self.keychain.reset_mock()
        self.prepare()
        self.keychain.assert_called_with(self.home, create=False)

    def test_keychain_failure_stops_preparation_and_cli_login(self):
        profile.initialize_profile(self.home)
        self.keychain.side_effect = RouteError("Keychain fixture failure.")
        with self.assertRaisesRegex(RouteError, "Keychain fixture failure"):
            self.prepare()
        with patch("council_runtime.antigravity._copy_verified_probe"), \
                patch.object(profile.subprocess, "run") as cli:
            with self.assertRaisesRegex(RouteError, "Keychain fixture failure"):
                profile.login(self.home, sys.executable, list_models=True)
        cli.assert_not_called()

    def test_rejects_profile_overrides_and_altered_customizations(self):
        profile.initialize_profile(self.home)
        for settings in ({"useG1Credits": True}, {"modelProvider": "gemini"}, {"permissions": {"allow": ["command(*)"]}}):
            with self.subTest(settings=settings):
                self.settings.write_text(json.dumps(settings))
                with self.assertRaises(RouteError):
                    self.prepare()
        self.settings.write_text("{}")
        unrelated = self.home / ".gemini/config/agents/other.md"
        unrelated.write_text("Other profile content")
        with self.assertRaises(RouteError):
            self.prepare()
        unrelated.unlink()
        (self.home / ".gemini/config/hooks.json").write_text("{}")
        with self.assertRaises(RouteError):
            self.prepare()

    def test_policies_and_receipts_are_private_to_each_call(self):
        profile.initialize_profile(self.home)
        left, verify_left = self.prepare(1)
        right, verify_right = self.prepare(2)
        self.assertEqual(left["HOME"], str(self.home))
        self.assertEqual(left["XDG_DATA_HOME"], str(self.home / ".local/share"))
        self.assertFalse({"GOOGLE_GEMINI_BASE_URL", "GEMINI_API_KEY", "AGY_ADC_AUTH"}.intersection(left))
        self.assertNotEqual(left[profile.POLICY_ENV], right[profile.POLICY_ENV])
        self.assertNotEqual(left[profile.NONCE_ENV], right[profile.NONCE_ENV])
        with self.assertRaisesRegex(RouteError, "did not confirm"):
            verify_left()
        self.assertEqual(self.hook(left, self.event("PreInvocation")), {})
        self.assertEqual(verify_left(), "session-id")
        with self.assertRaisesRegex(RouteError, "did not confirm"):
            verify_right()
        self.assertEqual(self.hook(right, self.event("PreInvocation")), {})
        self.assertEqual(verify_right(), "session-id")

    def test_refresh_migrates_legacy_files_and_preserves_google_state(self):
        self.legacy_profile()
        credential = self.home / ".gemini/antigravity-cli/oauth_creds.json"
        credential.write_bytes(b'{"fixture_account":"keep"}\n')
        protected = {path: path.read_bytes() for path in (self.settings, credential)}
        with self.assertRaisesRegex(RouteError, "version 1.*refresh"):
            self.prepare()
        self.assertEqual(profile.refresh_profile(self.home), self.home)
        marker_path = self.home / profile._MARKER
        marker = json.loads(marker_path.read_text())
        self.assertEqual(marker["version"], profile.PROFILE_VERSION)
        self.assertEqual(marker["python"], str(Path(sys.executable).resolve()))
        self.assertEqual({path: path.read_bytes() for path in protected}, protected)
        self.prepare()
        with patch.object(profile, "_write_refresh_file") as write:
            self.assertEqual(profile.refresh_profile(self.home), self.home)
        write.assert_not_called()

    def test_refresh_enables_selected_reads_for_a_version_two_profile(self):
        self.legacy_profile(2)
        credential = self.home / ".gemini/antigravity-cli/oauth_creds.json"
        credential.write_bytes(b'{"fixture_account":"keep"}\n')
        keychain = self.root / "fixture.keychain"
        keychain.touch()
        link = self.home / "Library/Keychains/login.keychain-db"
        link.parent.mkdir(parents=True)
        link.symlink_to(keychain)
        (self.workspace / "selected.md").touch()
        sources = {"M001": "selected.md"}
        protected = {path: path.read_bytes() for path in (self.settings, credential)}
        old_env, _ = self.prepare()
        self.assertEqual(self.hook(old_env, self.event("PreInvocation")), {})
        with self.assertRaisesRegex(RouteError, "requested tool policy.*refresh"):
            self.prepare(2, source_files=sources)
        self.keychain.reset_mock()
        profile.refresh_profile(self.home)
        self.keychain.assert_called_once_with(self.home, create=True)
        self.assertEqual({path: path.read_bytes() for path in protected}, protected)
        self.assertEqual(link.readlink(), keychain)
        env, verify = self.prepare(2, source_files=sources)
        self.assertEqual(self.hook(env, self.event("PreInvocation")), {})
        self.assertEqual(verify(), "session-id")

    def test_selected_sources_bind_both_rounds_to_the_exact_file_list(self):
        profile.initialize_profile(self.home)
        selected = self.workspace / "selected.md"
        unselected = self.workspace / "unselected.md"
        alias = self.workspace / "alias.md"
        selected.touch()
        unselected.touch()
        alias.symlink_to(selected)
        denied = {"decision": "deny", "reason": profile.TOOL_DENIED_REASON}
        for stage in (1, 2):
            with self.subTest(stage=stage):
                env, verify = self.prepare(stage, source_files={"M001": selected.name})
                self.assertEqual(self.hook(env, self.event("PreInvocation")), {})
                self.assertEqual(verify(), "session-id")
                self.assertEqual(self.hook(env, self.event("PreToolUse", path=selected.name)),
                                 {"decision": "allow", "overwrite": {"Path": str(selected)}})
                for event in (
                    self.event("PreToolUse", path=unselected.name),
                    self.event("PreToolUse", path=alias.name),
                    self.event("PreToolUse", path=selected.name, session="other-session"),
                    self.event("PreToolUse", path=selected.name, tool="write_file"),
                    self.event("PreToolUse", path=selected.name, tool="command"),
                ):
                    self.assertEqual(self.hook(env, event), denied)
                policy = Path(env[profile.POLICY_ENV])
                changed = json.loads(policy.read_text())
                changed["source_files"]["M001"] = unselected.name
                policy.write_text(json.dumps(changed))
                self.assertEqual(self.hook(env, self.event("PreToolUse", path=unselected)), denied)
                policy.with_name("invocation.json").unlink()
                self.assertEqual(self.hook(env, self.event("PreInvocation"))["terminationBehavior"], "terminate")

    def test_profile_uses_recorded_interpreter_and_can_refresh_a_missing_path(self):
        old_python = self.root / "old" / "python3"
        write_private(old_python, "fixture")
        old_python.chmod(0o700)
        with patch.object(profile, "_current_python", return_value=str(old_python)):
            profile.initialize_profile(self.home)
        with patch.object(profile, "_current_python", side_effect=AssertionError("Do not resolve Python again")):
            self.prepare()
        old_python.unlink()
        with self.assertRaisesRegex(RouteError, "interpreter is unavailable.*refresh"):
            self.prepare()
        profile.refresh_profile(self.home)
        self.prepare()

    def test_refresh_refuses_unknown_versions_and_edited_managed_files(self):
        self.legacy_profile()
        marker = self.home / profile._MARKER
        marker.write_text('{"version":88}')
        with self.assertRaisesRegex(RouteError, "profile version"):
            profile.refresh_profile(self.home)
        marker.write_text('{"version":1}')
        hook = self.home / profile._HOOK
        hook.write_text("edited hook")
        with self.assertRaisesRegex(RouteError, r"\.council-agy-hook\.py has changed"):
            profile.refresh_profile(self.home)
        self.assertEqual(hook.read_text(), "edited hook")
        self.assertFalse((self.home / profile._JOURNAL).exists())

    def test_refresh_refuses_a_backup_that_it_cannot_read(self):
        previous = self.legacy_profile()
        hooks = self.home / profile._HOOKS
        padded = previous[profile._HOOKS] + "\n" * (profile._MAX_PROFILE_FILE_BYTES // 2)
        hooks.write_text(padded)
        with self.assertRaisesRegex(RouteError, "backup is too large"):
            profile.refresh_profile(self.home)
        self.assertEqual(hooks.read_text(), padded)
        self.assertFalse((self.home / profile._JOURNAL).exists())

    def test_refresh_restores_the_previous_set_when_a_write_fails(self):
        previous = self.legacy_profile()
        write = profile._write_refresh_file

        def fail_marker(home, path, value):
            if path == profile._MARKER:
                raise OSError("Simulated disk error")
            write(home, path, value)

        with patch.object(profile, "_write_refresh_file", side_effect=fail_marker):
            with self.assertRaisesRegex(RouteError, "restored the previous files"):
                profile.refresh_profile(self.home)
        self.assertEqual({path: (self.home / path).read_text() for path in previous}, previous)
        self.assertFalse((self.home / profile._JOURNAL).exists())

    def test_explicit_refresh_recovers_an_interrupted_write(self):
        previous = self.legacy_profile()
        settings = self.settings.read_bytes()
        write = profile._write_refresh_file

        def interrupt_before_marker(home, path, value):
            if path == profile._MARKER:
                write_private(home / profile._REFRESH_STAGING, "Incomplete marker")
                raise SystemExit("Simulated process stop")
            write(home, path, value)

        with patch.object(profile, "_write_refresh_file", side_effect=interrupt_before_marker):
            with self.assertRaises(SystemExit):
                profile.refresh_profile(self.home)
        self.assertTrue((self.home / profile._JOURNAL).is_file())
        self.assertNotEqual((self.home / profile._HOOKS).read_text(), previous[profile._HOOKS])
        with self.assertRaisesRegex(RouteError, "refresh is incomplete"):
            self.prepare()
        profile.refresh_profile(self.home)
        self.assertFalse((self.home / profile._JOURNAL).exists())
        self.assertFalse((self.home / profile._REFRESH_STAGING).exists())
        self.assertEqual(self.settings.read_bytes(), settings)
        self.prepare()

    def test_refresh_cannot_change_an_active_profile(self):
        profile.initialize_profile(self.home)
        with ExitStack() as child:
            with profile.profile_run_guard(self.home) as fd:
                with self.assertRaisesRegex(RouteError, "profile is in use"):
                    profile.refresh_profile(self.home)
                self.prepare()
                process = child.enter_context(subprocess.Popen(
                    [sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE, pass_fds=(fd,)))
            try:
                with self.assertRaisesRegex(RouteError, "profile is in use"):
                    profile.refresh_profile(self.home)
            finally:
                process.stdin.close()
            self.assertEqual(process.wait(timeout=5), 0)
        profile.refresh_profile(self.home)

    def test_profile_policy_rejects_duplicate_json_keys(self):
        profile.initialize_profile(self.home)
        self.settings.write_text('{"useG1Credits": true, "useG1Credits": false}')
        with self.assertRaisesRegex(RouteError, "validate the private Antigravity profile"):
            self.prepare()
        self.settings.write_text("{}")
        hooks = self.home / profile._HOOKS
        hooks.write_text(hooks.read_text().replace('"PreInvocation":', '"PreInvocation": [], "PreInvocation":', 1))
        with self.assertRaisesRegex(RouteError, "validate the private Antigravity profile"):
            self.prepare()

    def test_scoped_reads_resolve_inside_the_snapshot(self):
        profile.initialize_profile(self.home)
        env, verify = self.prepare(1)
        self.assertEqual(self.hook(env, self.event("PreInvocation")), {})
        verify()
        inside = self.workspace / "file.txt"
        inside.touch()
        outside = self.root / "secret.txt"
        outside.touch()
        symlink = self.workspace / "link.txt"
        symlink.symlink_to(outside)
        self.assertEqual(self.hook(env, self.event("PreToolUse", path=inside.name)),
                         {"decision": "allow", "overwrite": {"Path": str(inside)}})
        for path in (outside, "../secret.txt", symlink):
            with self.subTest(path=path):
                self.assertEqual(self.hook(env, self.event("PreToolUse", path=path))["decision"], "deny")
        self.assertEqual(self.hook(env, self.event("PreToolUse", path=inside.name, tool="run_command"))["decision"], "deny")

    def test_peer_review_denies_every_tool_and_mismatched_policy_blocks_model(self):
        profile.initialize_profile(self.home)
        env, _ = self.prepare(2)
        stub = self.workspace / "file.txt"
        stub.touch()
        self.assertEqual(self.hook(env, self.event("PreInvocation")), {})
        for tool in ("read_file", "manage_task", "invoke_subagent"):
            with self.subTest(tool=tool):
                result = self.hook(env, self.event("PreToolUse", path=stub, tool=tool))
                self.assertEqual(result, {"decision": "deny", "reason": profile.TOOL_DENIED_REASON})
        wrong_nonce = dict(env, **{profile.NONCE_ENV: "wrong"})
        self.assertEqual(self.hook(wrong_nonce, self.event("PreInvocation"))["terminationBehavior"], "terminate")
        self.assertEqual(self.hook(env, self.event("PreInvocation", session="other-session"))["terminationBehavior"], "terminate")
        self.assertEqual(self.hook(env, self.event("PreInvocation", cwd=self.root))["terminationBehavior"], "terminate")

    def test_login_lists_models_with_the_same_profile_and_verified_executable(self):
        with patch("council_runtime.antigravity._copy_verified_probe") as fingerprint, \
                patch("council_runtime.antigravity_profile.subprocess.run") as run:
            run.return_value.returncode = 0
            self.assertEqual(profile.login(self.home, sys.executable, list_models=True), 0)
        argv = run.call_args.args[0]
        self.assertEqual(argv, [str(fingerprint.call_args.args[1]), "models"])
        env = run.call_args.kwargs["env"]
        self.assertEqual(env["HOME"], str(self.home))
        self.assertNotIn("GEMINI_API_KEY", env)
        self.assertFalse(os.path.exists(argv[0]))

    def login_interactive(self, *, usage, on_exit=None):
        terminal = SimpleNamespace(isatty=lambda: True)
        with patch("council_runtime.antigravity._copy_verified_probe"), \
                patch.object(profile.sys, "stdin", terminal), patch.object(profile.sys, "stdout", terminal), \
                patch.object(profile.subprocess, "run") as cli, patch.object(profile, "run_process") as probe:
            if on_exit is not None:
                def exit_with_changes(*_args, **_kwargs):
                    on_exit()
                    return SimpleNamespace(returncode=0)

                cli.side_effect = exit_with_changes
            else:
                cli.return_value.returncode = 0
            probe.return_value = usage
            self.assertEqual(profile.login(self.home, sys.executable), 0)
            self.assertEqual(probe.call_args.args[0][1:], ["usage", "--json"])
            self.assertEqual(probe.call_args.kwargs["timeout"], 15)
            self.assertEqual(probe.call_args.kwargs["env"]["HOME"], str(self.home))

    def test_login_requires_valid_profile_after_cli_exits_successfully(self):
        def change_settings():
            self.settings.write_text('{"useG1Credits": true, "unrecognized": "fixture-secret"}')

        with self.assertRaisesRegex(RouteError, "Unexpected Antigravity settings") as raised:
            self.login_interactive(usage=ProcessResult("{}", "", 0, "ok", 0), on_exit=change_settings)
        self.assertNotIn("fixture-secret", str(raised.exception))

    def test_login_requires_confirmed_account_usage(self):
        usage = ProcessResult("", "diagnostic-secret", 1, "process_error", 0)
        with self.assertRaisesRegex(RouteError, "did not confirm account usage") as raised:
            self.login_interactive(usage=usage)
        self.assertNotIn("diagnostic-secret", str(raised.exception))
        self.login_interactive(usage=ProcessResult('{"fixture": []}', "", 0, "ok", 0))


if __name__ == "__main__":
    unittest.main()

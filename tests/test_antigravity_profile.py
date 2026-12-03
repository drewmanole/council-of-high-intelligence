"""Check the managed Antigravity profile and tool policy without signing in."""

import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from council_runtime import antigravity_profile as profile
from council_runtime.common import RouteError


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

    def prepare(self, stage=1):
        base_env = {"HOME": "/unexpected/home", "XDG_DATA_HOME": "/unexpected/data", "TMPDIR": str(self.state),
                    "GOOGLE_GEMINI_BASE_URL": "https://unexpected.invalid", "GEMINI_API_KEY": "test-key", "AGY_ADC_AUTH": "true"}
        return profile.prepare_profile(self.home, base_env, stage=stage, workspace=self.workspace, state=self.state)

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
        verify_left()
        with self.assertRaisesRegex(RouteError, "did not confirm"):
            verify_right()
        self.assertEqual(self.hook(right, self.event("PreInvocation")), {})
        verify_right()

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


if __name__ == "__main__":
    unittest.main()

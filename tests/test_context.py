"""Real temporary Git repository tests for context preparation and isolation."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from council_runtime.common import RouteError  # noqa: E402
from council_runtime import context as context_module  # noqa: E402
from council_runtime.context import (  # noqa: E402
    _read_beneath,
    exclusion_reason,
    freeze_repository,
    git,
    initial_context,
)


class ContextTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.repo = self.root / "repository"
        self.repo.mkdir()
        self.git_env = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
        self.git_env.update(GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0")
        self.command("init", "-q")
        self.command("config", "user.name", "Council test")
        self.command("config", "user.email", "test@example.invalid")
        self.write("source.go", "package main\nfunc value() int { return 1 }\n")
        self.commit()

    def tearDown(self):
        self.temp.cleanup()

    def command(self, *args):
        result = subprocess.run(
            ["git", "-C", str(self.repo), "-c", "core.hooksPath=/dev/null",
             "-c", "core.fsmonitor=false", "-c", "commit.gpgsign=false", *args],
            env=self.git_env, capture_output=True, check=True,
        )
        return result.stdout

    def write(self, path, content):
        target = self.repo / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content.encode() if isinstance(content, str) else content)
        return target

    def commit(self):
        self.command("add", "-A")
        self.command("commit", "-q", "-m", "Fixture")

    def snapshot(self, **kwargs):
        return freeze_repository(self.repo, self.root / "snapshot", **kwargs)

    def bundle(self, manifest, **kwargs):
        return json.loads(initial_context(repo=self.repo, diff_ref="HEAD", materials=[], manifest=manifest, **kwargs))

    def test_case_insensitive_automatic_instruction_and_secret_exclusions(self):
        cases = {
            "gemini.md": "automatic_agent_instructions",
            "nested/Agents.MD": "automatic_agent_instructions",
            "nested/CLAUDE.md": "automatic_agent_instructions",
            "OpenCode.JsOnC": "automatic_agent_instructions",
            ".GEMINI/settings.json": "agent_state_or_dependency",
            ".OpenCode/plugins/hook.js": "agent_state_or_dependency",
            ".AGENTS/skills/thing/SKILL.md": "agent_state_or_dependency",
            ".AGENT/hooks.json": "agent_state_or_dependency",
            "subdir/_Agents/mcp_config.json": "agent_state_or_dependency",
            "_AGENT/plugins/custom/plugin.json": "agent_state_or_dependency",
            ".GIT/config": "agent_state_or_dependency",
            ".ENV": "credential_filename",
            "a/.Env.Local": "credential_filename",
            "a/CERT.PEM": "credential_filename",
            "nested/Auth.JSON": "credential_filename",
            "nested/ID_ED25519": "credential_filename",
            "../outside": "unsafe_path",
        }
        for path, reason in cases.items():
            with self.subTest(path=path):
                self.assertEqual(exclusion_reason(path), reason)
        self.assertIsNone(exclusion_reason("src/gemini_client.go"))
        self.assertIsNone(exclusion_reason("README.md"))

    def test_snapshot_contains_copies_and_only_explicit_untracked_files(self):
        self.write("untracked.go", "package untracked\n")
        self.write("ignored.go", "package ignored\n")
        manifest = self.snapshot(include=["untracked.go"])
        copied = self.root / "snapshot" / "source.go"
        self.assertEqual({x["path"] for x in manifest["files"]}, {"source.go", "untracked.go"})
        self.assertFalse((self.root / "snapshot" / "ignored.go").exists())
        self.assertNotEqual(copied.stat().st_ino, (self.repo / "source.go").stat().st_ino)
        self.write("source.go", "changed after copy\n")
        self.assertIn("return 1", copied.read_text())

    def test_explicit_include_stays_in_cli_snapshot_until_passed_as_material(self):
        material = self.write("untracked.go", "package explicit_include\n")
        manifest = self.snapshot(include=["untracked.go"])
        self.assertEqual(manifest["cli_only_paths"], ["untracked.go"])
        self.assertTrue((self.root / "snapshot" / "untracked.go").is_file())
        for revision in (None, "HEAD"):
            with self.subTest(revision=revision):
                plain = initial_context(repo=self.repo, diff_ref=revision, materials=[], manifest=manifest)
                explicit = initial_context(repo=self.repo, diff_ref=revision, materials=[material], manifest=manifest)
                self.assertNotIn("untracked.go", plain)
                self.assertNotIn("explicit_include", plain)
                self.assertEqual(json.loads(explicit)["materials"][0]["text"], "package explicit_include\n")

    def test_symlink_leaf_and_parent_cannot_escape_snapshot(self):
        outside = self.root / "private"
        outside.mkdir()
        (outside / "payload.txt").write_text("not-for-the-council")
        (self.repo / "link.txt").symlink_to(outside / "payload.txt")
        (self.repo / "linked-dir").symlink_to(outside, target_is_directory=True)
        self.command("add", "link.txt", "linked-dir")
        manifest = self.snapshot(include=["linked-dir/payload.txt", "../private/payload.txt"])
        self.assertEqual([x["path"] for x in manifest["files"]], ["source.go"])
        self.assertEqual(len(manifest["omitted"]), 4)
        self.assertFalse((self.root / "snapshot" / "link.txt").exists())
        self.assertFalse((self.root / "snapshot" / "linked-dir").exists())
        with self.assertRaises((OSError, RouteError)):
            _read_beneath(self.repo, "linked-dir/payload.txt", 1024)

    def test_credentials_and_agent_configs_are_not_copied_or_diffed(self):
        excluded = [".Env.Local", "Gemini.MD", "nested/AUTH.JSON", ".GEMINI/settings.json",
                    ".agent/hooks.json", "_agents/mcp_config.json", "_agent/plugins/example/plugin.json"]
        for name in excluded:
            self.write(name, "PRIVATE_FIXTURE_OLD")
        self.commit()
        for name in excluded:
            self.write(name, "PRIVATE_FIXTURE_NEW")
        self.write("source.go", "package main\nfunc value() int { return 2 }\n")
        manifest = self.snapshot()
        bundle = self.bundle(manifest)
        self.assertEqual([x["path"] for x in manifest["files"]], ["source.go"])
        self.assertIn("return 2", bundle["diff"])
        self.assertNotIn("PRIVATE_FIXTURE", json.dumps(bundle))

    def test_nonregular_binary_non_utf8_and_large_files_are_omitted(self):
        self.write("image.dat", b"prefix\x00binary")
        self.write("latin.txt", b"\xffinvalid utf8")
        self.write("huge.txt", b"L" * 200)
        self.command("add", "image.dat", "latin.txt", "huge.txt")
        manifest = self.snapshot(max_file_bytes=100)
        reasons = {x["path"]: x["reason"] for x in manifest["omitted"]}
        self.assertEqual(reasons["image.dat"], "binary_file")
        self.assertEqual(reasons["latin.txt"], "not_utf8")
        self.assertEqual(reasons["huge.txt"], "file_size_limit")
        fifo = self.repo / "named-pipe"
        os.mkfifo(fifo)
        with self.assertRaises(RouteError):
            _read_beneath(self.repo, "named-pipe", 1024)

    def test_snapshot_total_budget_fails_before_provider_dispatch(self):
        with self.assertRaisesRegex(RouteError, "snapshot exceeds"):
            self.snapshot(max_total_bytes=10)

    def test_change_between_snapshot_and_context_fails_closed(self):
        manifest = self.snapshot()
        self.write("source.go", "package main\nfunc value() int { return 2 }\n")
        with self.assertRaisesRegex(RouteError, "files changed"):
            self.bundle(manifest)

    def test_change_during_diff_collection_is_detected_after_diff(self):
        self.write("source.go", "package main\nfunc value() int { return 2 }\n")
        manifest = self.snapshot()
        original_git = context_module.git
        def mutate_after_diff(repo, *args, **kwargs):
            output = original_git(repo, *args, **kwargs)
            if "--unified=5" in args:
                self.write("source.go", "package main\nfunc value() int { return 3 }\n")
            return output
        with patch.object(context_module, "git", mutate_after_diff):
            with self.assertRaisesRegex(RouteError, "files changed"):
                self.bundle(manifest)

    def test_index_path_change_is_detected(self):
        manifest = self.snapshot()
        self.write("new.go", "package added\n")
        self.command("add", "new.go")
        with self.assertRaisesRegex(RouteError, "index paths changed"):
            self.bundle(manifest)

    def test_deleted_sensitive_binary_large_files_do_not_leak(self):
        self.write(".ENV.SECRET", "SECRET_DELETION_CONTENT")
        self.write("removed.dat", b"BINARY_DELETION_CONTENT\x00more")
        self.write("large.txt", b"LARGE_DELETION_CONTENT\n" * 300)
        self.write("deleted.go", "package deleted\n")
        self.commit()
        self.command("rm", ".ENV.SECRET", "removed.dat", "large.txt", "deleted.go")
        manifest = self.snapshot()
        bundle = self.bundle(manifest, max_bytes=4000)
        serialized = json.dumps(bundle)
        self.assertNotIn("SECRET_DELETION_CONTENT", serialized)
        self.assertNotIn("BINARY_DELETION_CONTENT", serialized)
        self.assertNotIn("LARGE_DELETION_CONTENT", serialized)
        self.assertIn("package deleted", bundle["diff"])
        reasons = {x["path"]: x["reason"] for x in bundle["omitted_files"]}
        self.assertEqual(reasons[".ENV.SECRET"], "credential_filename")
        self.assertEqual(reasons["removed.dat"], "deleted_binary_file")
        self.assertEqual(reasons["large.txt"], "deleted_file_size_limit")
        self.assertEqual([x["path"] for x in bundle["diff_only_files"]], ["deleted.go"])

    def test_diff_uses_changed_paths_and_handles_both_ends_of_a_rename(self):
        self.write("previous.go", "package rename_fixture\n")
        for number in range(60):
            self.write(f"unchanged-directory/unchanged-file-{number:02d}.go", "package unchanged\n")
        self.commit()
        self.command("config", "diff.renames", "true")
        self.command("mv", "previous.go", "current.go")
        manifest = self.snapshot()
        bundle = self.bundle(manifest, max_bytes=1000)
        self.assertEqual(len(manifest["files"]), 62)
        self.assertEqual(bundle["available_files"], ["current.go"])
        self.assertEqual([item["path"] for item in bundle["diff_only_files"]], ["previous.go"])
        self.assertIn("-package rename_fixture", bundle["diff"])
        self.assertIn("+package rename_fixture", bundle["diff"])
        self.assertNotIn("unchanged-directory", json.dumps(bundle))

    def test_literal_git_pathspec_cannot_include_excluded_files(self):
        self.write(":(glob)**", "old\n")
        self.write(".env", "SECRET_OLD\n")
        self.commit()
        self.write(":(glob)**", "new\n")
        self.write(".env", "SECRET_NEW\n")
        manifest = self.snapshot()
        bundle = self.bundle(manifest)
        self.assertIn("+new", bundle["diff"])
        self.assertNotIn("SECRET_", bundle["diff"])

    def test_git_output_budget_and_diff_context_budget(self):
        with self.assertRaisesRegex(RouteError, "output exceeds"):
            git(self.repo, "show", "HEAD:source.go", max_bytes=5)
        self.write("source.go", "package main\n" + "// context line\n" * 1000)
        manifest = self.snapshot()
        with self.assertRaisesRegex(RouteError, "output exceeds|context exceeds"):
            self.bundle(manifest, max_bytes=1000)

    def test_diff_never_executes_repository_external_diff_or_textconv(self):
        marker = self.root / "unsafe-hook-ran"
        script = self.root / "hook.sh"
        script.write_text("#!/bin/sh\ntouch '" + str(marker) + "'\necho HOOK_OUTPUT\n")
        script.chmod(0o755)
        self.command("config", "diff.external", str(script))
        self.command("config", "core.fsmonitor", str(script))
        self.command("config", "diff.hostile.textconv", str(script))
        # Do not run fixture Git commands after configuring the hostile monitor.
        self.write(".gitattributes", "*.go diff=hostile\n")
        self.write("source.go", "package main\nfunc value() int { return 2 }\n")
        manifest = self.snapshot()
        bundle = self.bundle(manifest)
        self.assertIn("return 2", bundle["diff"])
        self.assertFalse(marker.exists())

    def test_diff_disables_required_clean_and_process_filters(self):
        self.command("config", "filter.fixture.clean", "/usr/bin/false")
        self.command("config", "filter.fixture.process", "/usr/bin/false")
        self.command("config", "filter.fixture.required", "true")
        self.write(".gitattributes", "*.go filter=fixture\n")
        self.write("source.go", "package main\nfunc value() int { return 2 }\n")
        self.assertIn("+func value() int { return 2 }", self.bundle(self.snapshot())["diff"])

    def test_git_preserves_home_and_reports_cleanup_separately(self):
        from council_runtime.common import CapturedProcess

        result = CapturedProcess(b"", b"", None, "output_limit", 0.01, "Cannot signal the process group")
        with patch.object(context_module, "capture_process", return_value=result) as capture:
            with self.assertRaisesRegex(RouteError, "output exceeds.*Cleanup detail: Cannot signal"):
                git(self.repo, "show", "HEAD:source.go", max_bytes=5)
        self.assertEqual(capture.call_args.kwargs["env"].get("HOME"), os.environ.get("HOME"))
        self.assertEqual(capture.call_args.kwargs["env"].get("XDG_CONFIG_HOME"), os.environ.get("XDG_CONFIG_HOME"))
        self.assertNotIn("GIT_CONFIG_GLOBAL", capture.call_args.kwargs["env"])

    def test_material_budget_and_no_repository_mode(self):
        material = self.root / "question-details.txt"
        material.write_text("Prepared data\n")
        manifest = freeze_repository(None, self.root / "empty-snapshot")
        context = initial_context(repo=None, diff_ref=None, materials=[material], manifest=manifest)
        self.assertEqual(json.loads(context)["materials"][0]["text"], "Prepared data\n")
        material.write_text("x" * 1001)
        with self.assertRaisesRegex(RouteError, "Material exceeds"):
            initial_context(repo=None, diff_ref=None, materials=[material], manifest=manifest, max_bytes=1000)

    def test_revisions_cannot_inject_git_options(self):
        manifest = self.snapshot()
        for revision in ["--help", "", "HEAD --output=/tmp/not-allowed"]:
            with self.subTest(revision=revision), self.assertRaises(RouteError):
                initial_context(repo=self.repo, diff_ref=revision, materials=[], manifest=manifest)


if __name__ == "__main__":
    unittest.main()

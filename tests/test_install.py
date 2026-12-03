"""Exercise the delivered Codex installer and entry point without credentials."""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

PROJECT = Path(__file__).resolve().parents[1]


class InstallTests(unittest.TestCase):
    def run_checked(self, args, *, cwd, env=None):
        result = subprocess.run(
            args, cwd=cwd, env=env, capture_output=True, text=True,
            timeout=30, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result

    def installer_args(self, root):
        # Even an installer regression cannot write to another real client home.
        return [
            "bash", str(PROJECT / "install.sh"),
            "--codex-only", "--codex-dir", str(root / "codex"),
            "--claude-dir", str(root / "claude"),
            "--gemini-dir", str(root / "gemini"),
            "--opencode-dir", str(root / "opencode"),
        ]

    def test_codex_install_is_complete_and_runs_from_unrelated_cwd(self):
        license_before = hashlib.sha256((PROJECT / "LICENSE").read_bytes()).hexdigest()
        with tempfile.TemporaryDirectory(prefix="council-install-test-") as temporary:
            root = Path(temporary)
            unrelated = root / "unrelated working directory"
            unrelated.mkdir()
            self.run_checked(self.installer_args(root), cwd=unrelated)
            skill = root / "codex" / "skills" / "council"
            self.assertEqual((skill / "SKILL.md").read_bytes(), (PROJECT / "SKILL.codex.md").read_bytes())
            self.assertEqual(
                (skill / "metadata.yaml").read_bytes(),
                (PROJECT / "metadata.codex.yaml").read_bytes(),
            )
            for relative in ["LICENSE", "NOTICE.md", "scripts/council.py",
                             "configs/council.local.example.json", "configs/council.api.example.json",
                             "configs/council.antigravity.example.json"]:
                self.assertEqual((skill / relative).read_bytes(), (PROJECT / relative).read_bytes(), relative)
            for source in sorted((PROJECT / "scripts" / "council_runtime").glob("*.py")):
                self.assertEqual((skill / "scripts" / "council_runtime" / source.name).read_bytes(), source.read_bytes())
            for source in sorted((PROJECT / "docs").glob("*.md")):
                self.assertEqual((skill / "docs" / source.name).read_bytes(), source.read_bytes())
            self.assertTrue(os.access(skill / "scripts" / "council.py", os.X_OK))
            self.assertTrue(list((skill / "agents").glob("council-*.md")))
            self.assertFalse(any((root / name).exists() for name in ["claude", "gemini", "opencode"]))

            # If validation accidentally invokes a provider CLI, fail the test
            # without touching an installed client or accessing its credentials.
            fake_bin = root / "fake-bin"
            fake_bin.mkdir()
            marker = root / "unexpected-provider-invocation"
            for name in ["opencode", "gemini", "agy"]:
                fake = fake_bin / name
                fake.write_text("#!/bin/sh\nprintf 'unexpected' > '" + str(marker) + "'\nexit 99\n")
                fake.chmod(0o755)
            env = {"PATH": str(fake_bin) + os.pathsep + "/usr/bin:/bin", "PYTHONDONTWRITEBYTECODE": "1"}
            command = [sys.executable, str(skill / "scripts" / "council.py")]
            help_output = self.run_checked([*command, "--help"], cwd=unrelated, env=env).stdout
            self.assertIn("validate-config", help_output)
            self.assertIn("finalize", help_output)
            for name in ["start", "status", "results"]:
                self.assertIn(name, help_output)
            run_help = self.run_checked([*command, "run", "--help"], cwd=unrelated, env=env).stdout
            self.assertIn("review", run_help)
            self.assertIn("architecture", run_help)
            self.assertIn("--diff", run_help)
            self.assertIn("--material", run_help)
            for filename, count in [("council.local.example.json", 2), ("council.api.example.json", 3),
                                    ("council.antigravity.example.json", 2)]:
                output = self.run_checked(
                    [*command, "validate-config", "--config", str(skill / "configs" / filename)],
                    cwd=unrelated, env=env,
                ).stdout
                self.assertEqual(json.loads(output), {"status": "valid", "participants": count, "provider_calls": 0})
            self.assertFalse(marker.exists(), "Configuration validation invoked a CLI")
        self.assertEqual(hashlib.sha256((PROJECT / "LICENSE").read_bytes()).hexdigest(), license_before)

    def test_dry_run_creates_no_destination(self):
        with tempfile.TemporaryDirectory(prefix="council-install-dry-") as temporary:
            root = Path(temporary)
            unrelated = root / "unrelated"
            unrelated.mkdir()
            result = self.run_checked([*self.installer_args(root), "--dry-run"], cwd=unrelated)
            self.assertIn("[dry-run]", result.stdout)
            for name in ["codex", "claude", "gemini", "opencode"]:
                self.assertFalse((root / name).exists(), name)


if __name__ == "__main__":
    unittest.main()

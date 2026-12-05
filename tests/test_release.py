"""Check deterministic packages and immutable release publication."""
import gzip
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import tarfile
import tempfile
import unittest
from unittest import mock
import zipfile


MODULE_PATH = Path(__file__).resolve().parents[1] / "scripts" / "release.py"
SPEC = importlib.util.spec_from_file_location("council_release", MODULE_PATH)
release = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(release)

FAKE_GH = r'''#!/usr/bin/env python3
import json
import os
from pathlib import Path
import shutil
import sys

root = Path(os.environ["FAKE_GH_ROOT"])
state_file = root / "state.json"
state = json.loads(state_file.read_text())
args = sys.argv[1:]
with (root / "calls.jsonl").open("a") as log:
    log.write(json.dumps(args) + "\n")

def option(name):
    return args[args.index(name) + 1]

def save():
    state_file.write_text(json.dumps(state))

if args[0] == "api":
    if "--slurp" in args:
        print(json.dumps([[{"tag_name": state["tag"]}] if state.get("release") else []]))
    else:
        print(json.dumps({"sha": state["commit"]}))
elif args[:2] == ["release", "view"]:
    row = dict(state["release"])
    row["assets"] = [{"name": name} for name in state.get("assets", [])]
    print(json.dumps(row))
elif args[:2] == ["release", "create"]:
    assert not state.get("release")
    state["release"] = {"tagName": args[2], "targetCommitish": option("--target"),
                        "isDraft": True, "isPrerelease": "--prerelease" in args}
    if "--prerelease" in args:
        assert "--latest=false" in args
    save()
elif args[:2] == ["release", "upload"]:
    path = Path(args[-1])
    assert path.name not in state.get("assets", [])
    assert "--clobber" not in args
    shutil.copyfile(path, root / path.name)
    state.setdefault("assets", []).append(path.name)
    save()
    if state.get("interrupt_upload"):
        state["interrupt_upload"] = False
        save()
        sys.exit(9)
elif args[:2] == ["release", "download"]:
    shutil.copyfile(root / option("--pattern"), Path(option("--dir")) / option("--pattern"))
elif args[:2] == ["release", "edit"]:
    assert "--draft=false" in args
    if state["release"]["isPrerelease"]:
        assert "--latest=false" in args
    state["release"]["isDraft"] = False
    save()
else:
    raise SystemExit("Unknown fake gh command")
'''


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="council-release-test-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.version = "2026.12.15-beta"
        self.tag = "v" + self.version
        files = {
            "install.sh": (MODULE_PATH.parent.parent / "install.sh").read_text(),
            "scripts/council_runtime/__init__.py": f'VERSION = "{self.version}"\n',
            "metadata.codex.yaml": f'version: "{self.version}"\n',
            "SKILL.codex.md": "# Council\n",
            "LICENSE": "License\n",
            "NOTICE.md": "Notice\n",
            "scripts/council.py": "print('Council')\n",
            "agents/council-reader.md": "Read sources.\n",
            "docs/local-codex.md": "Use the local runtime.\n",
            "configs/council.local.example.json": "{}\n",
            "configs/council.api.example.json": "{}\n",
            "configs/council.antigravity.example.json": "{}\n",
            "private-secret.json": "Do not package this file.\n",
        }
        for name, text in files.items():
            path = self.repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        self.git("init", "-q")
        self.git("add", ".")
        self.git("-c", "user.name=Release test", "-c", "user.email=release@example.invalid",
                 "commit", "-qm", "Add a release fixture")
        self.git("tag", self.tag)
        self.commit = self.git("rev-parse", "HEAD").strip()
        self.output = self.root / "output"
        release.build(self.repo, self.output, self.tag)
        self.fake = self.root / "fake"
        self.fake.mkdir()
        gh = self.fake / "gh"
        gh.write_text(FAKE_GH)
        gh.chmod(0o755)
        self.notes = self.root / "notes.md"
        self.notes.write_text("Check the release.\n")
        self.state = {"tag": self.tag, "commit": self.commit, "assets": []}
        self.save_state()
        self.environment = mock.patch.dict(os.environ, {
            "PATH": str(self.fake) + os.pathsep + os.environ["PATH"],
            "FAKE_GH_ROOT": str(self.fake),
        })
        self.environment.start()
        self.addCleanup(self.environment.stop)

    def git(self, *args):
        return subprocess.check_output(["git", *args], cwd=self.repo, text=True)

    def save_state(self):
        (self.fake / "state.json").write_text(json.dumps(self.state))

    def read_state(self):
        return json.loads((self.fake / "state.json").read_text())

    def publish(self):
        release.publish(self.output, self.tag, "example/council", self.notes)

    def test_package_is_deterministic_and_has_only_selected_files(self):
        other = self.root / "other"
        (self.repo / "docs/local-codex.md").write_text("Uncommitted change\n")
        release.build(self.repo, other, self.tag)
        for path in self.output.iterdir():
            self.assertEqual(path.read_bytes(), (other / path.name).read_bytes())
        archive = next(self.output.glob("*.zip"))
        with zipfile.ZipFile(archive) as package:
            self.assertEqual(package.namelist(), sorted(package.namelist()))
            self.assertNotIn("council/private-secret.json", package.namelist())
            self.assertEqual(package.read("council/docs/local-codex.md"), b"Use the local runtime.\n")
            self.assertTrue(all(item.date_time == (1980, 1, 1, 0, 0, 0) for item in package.infolist()))
        provenance, names = release.verify_assets(self.output, self.tag)
        self.assertEqual(provenance["source_commit"], self.commit)
        self.assertEqual(len(names), 4)
        self.assertEqual(archive.name, "council-" + self.version + ".zip")
        source_archive = self.output / ("council-of-high-intelligence-" + self.version + ".tar.gz")
        with tarfile.open(fileobj=io.BytesIO(gzip.decompress(source_archive.read_bytes()))) as source:
            prefix = "council-of-high-intelligence-" + self.version + "/"
            self.assertEqual(source.extractfile(prefix + "docs/local-codex.md").read(), b"Use the local runtime.\n")
            self.assertIn(prefix + "install.sh", source.getnames())

    def test_fresh_prerelease_and_exact_rerun(self):
        self.publish()
        state = self.read_state()
        self.assertFalse(state["release"]["isDraft"])
        self.assertTrue(state["release"]["isPrerelease"])
        calls_before = len((self.fake / "calls.jsonl").read_text().splitlines())
        self.publish()
        calls = [json.loads(line) for line in (self.fake / "calls.jsonl").read_text().splitlines()][calls_before:]
        self.assertFalse(any(row[:2] in (["release", "create"], ["release", "upload"], ["release", "edit"])
                             for row in calls))

    def test_interrupted_upload_resumes_only_missing_draft_assets(self):
        self.state["interrupt_upload"] = True
        self.save_state()
        with self.assertRaises(release.ReleaseError):
            self.publish()
        state = self.read_state()
        self.assertTrue(state["release"]["isDraft"])
        self.assertEqual(len(state["assets"]), 1)
        self.publish()
        self.assertFalse(self.read_state()["release"]["isDraft"])
        calls = [json.loads(line) for line in (self.fake / "calls.jsonl").read_text().splitlines()]
        uploads = [Path(row[-1]).name for row in calls if row[:2] == ["release", "upload"]]
        self.assertEqual(len(uploads), len(set(uploads)))

    def test_existing_asset_mismatch_is_not_overwritten(self):
        self.publish()
        (self.fake / "release.json").write_text("Changed asset\n")
        with self.assertRaisesRegex(release.ReleaseError, "different bytes"):
            self.publish()
        self.assertEqual((self.fake / "release.json").read_text(), "Changed asset\n")

    def test_remote_tag_mismatch_is_rejected_before_create(self):
        self.state["commit"] = "0" * 40
        self.save_state()
        with self.assertRaisesRegex(release.ReleaseError, "remote tag"):
            self.publish()
        self.assertNotIn("release", self.read_state())

    def test_prerelease_and_commit_mismatches_are_rejected(self):
        self.publish()
        for field, wrong in (("isPrerelease", False), ("targetCommitish", "main")):
            state = self.read_state()
            original = state["release"][field]
            state["release"][field] = wrong
            (self.fake / "state.json").write_text(json.dumps(state))
            with self.assertRaisesRegex(release.ReleaseError, "does not match"):
                self.publish()
            state["release"][field] = original
            (self.fake / "state.json").write_text(json.dumps(state))

    def test_missing_published_asset_is_not_uploaded(self):
        self.publish()
        state = self.read_state()
        state["assets"].remove("release.json")
        (self.fake / "state.json").write_text(json.dumps(state))
        with self.assertRaisesRegex(release.ReleaseError, "incomplete"):
            self.publish()

    def test_version_mismatch_and_uncommitted_tag_are_rejected(self):
        (self.repo / "metadata.codex.yaml").write_text('version: "2026.12.16-beta"\n')
        self.git("add", ".")
        self.git("-c", "user.name=Release test", "-c", "user.email=release@example.invalid",
                 "commit", "-qm", "Change the metadata version")
        with self.assertRaisesRegex(release.ReleaseError, "checked-out commit"):
            release.build(self.repo, self.root / "bad", self.tag)
        self.git("tag", "v2026.12.16-beta")
        with self.assertRaisesRegex(release.ReleaseError, "runtime version"):
            release.build(self.repo, self.root / "bad", "v2026.12.16-beta")


if __name__ == "__main__":
    unittest.main()

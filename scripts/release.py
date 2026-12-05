#!/usr/bin/env python3
"""Build and publish an immutable Codex skill package."""
from __future__ import annotations

import argparse
import gzip
import hashlib
import io
import json
from pathlib import Path
import re
import subprocess
import tempfile
import zipfile


class ReleaseError(ValueError):
    """The release cannot be verified."""


def command(argv: list[str], *, cwd: Path | None = None) -> bytes:
    try:
        result = subprocess.run(argv, cwd=cwd, capture_output=True, check=False, timeout=120)
    except subprocess.TimeoutExpired as error:
        raise ReleaseError(f"Command timed out: {argv[0]} {argv[1]}") from error
    if result.returncode:
        raise ReleaseError(f"Command failed: {argv[0]} {argv[1]}")
    return result.stdout


def json_bytes(value: dict) -> bytes:
    return (json.dumps(value, sort_keys=True, indent=2) + "\n").encode("utf-8")


def version_from_tag(tag: str) -> str:
    if not re.fullmatch(r"v[1-9][0-9]{3}\.(?:[1-9]|1[0-2])\.[1-9][0-9]*(?:-(?:alpha|beta))?", tag):
        raise ReleaseError("The tag must contain a supported calendar version.")
    return tag[1:]


def git(root: Path, *args: str) -> bytes:
    return command(["git", *args], cwd=root)


def build(root: Path, output: Path, tag: str) -> dict:
    """Read package bytes from the tagged commit, not from the work tree."""
    version = version_from_tag(tag)
    commit = git(root, "rev-parse", f"refs/tags/{tag}^{{commit}}").decode().strip()
    if commit != git(root, "rev-parse", "HEAD").decode().strip():
        raise ReleaseError("The checked-out commit does not match the release tag.")
    entries = {}
    for line in git(root, "ls-tree", "-r", "-z", commit).split(b"\0"):
        if line:
            metadata, name = line.split(b"\t", 1)
            mode, kind, oid = metadata.decode().split()
            entries[name.decode()] = (mode, kind, oid)

    def source(name: str) -> bytes:
        item = entries.get(name)
        if item is None or item[0] not in {"100644", "100755"} or item[1] != "blob":
            raise ReleaseError(f"The package source is not a regular tracked file: {name}")
        return git(root, "cat-file", "blob", item[2])

    runtime = source("scripts/council_runtime/__init__.py").decode("utf-8")
    metadata = source("metadata.codex.yaml").decode("utf-8")
    if re.findall(r'^VERSION = "([^"]+)"$', runtime, re.MULTILINE) != [version]:
        raise ReleaseError("The runtime version does not match the tag.")
    if re.findall(r'^version: "([^"]+)"$', metadata, re.MULTILINE) != [version]:
        raise ReleaseError("The skill metadata version does not match the tag.")
    files = {
        "SKILL.md": source("SKILL.codex.md"),
        "metadata.yaml": source("metadata.codex.yaml"),
        "LICENSE": source("LICENSE"),
        "NOTICE.md": source("NOTICE.md"),
        "scripts/council.py": source("scripts/council.py"),
    }
    for name in sorted(entries):
        if (re.fullmatch(r"agents/council-[^/]+\.md", name)
                or re.fullmatch(r"scripts/council_runtime/[^/]+\.py", name)
                or re.fullmatch(r"docs/[^/]+\.md", name)
                or name in {"configs/council.local.example.json", "configs/council.api.example.json",
                            "configs/council.antigravity.example.json"}):
            files[name] = source(name)
    for required in ("agents/", "docs/", "configs/"):
        if not any(name.startswith(required) for name in files):
            raise ReleaseError(f"The package has no files in {required}")
    provenance = {"schema_version": 1, "source_commit": commit, "tag": tag, "version": version}
    # Build the skill through the same installer used by local Codex. The
    # installer receives only the selected files from the tagged commit.
    with tempfile.TemporaryDirectory(prefix="council-release-stage-") as temporary:
        stage = Path(temporary)
        frozen = stage / "source"
        install_sources = {"install.sh": source("install.sh")}
        for name, data in files.items():
            original = {"SKILL.md": "SKILL.codex.md", "metadata.yaml": "metadata.codex.yaml"}.get(name, name)
            install_sources[original] = data
        for name, data in install_sources.items():
            path = frozen / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        command(["bash", str(frozen / "install.sh"), "--codex-only", "--codex-dir", str(stage / "installed"),
                 "--claude-dir", str(stage / "unused-claude"), "--gemini-dir", str(stage / "unused-gemini"),
                 "--opencode-dir", str(stage / "unused-opencode")])
        installed = stage / "installed" / "skills" / "council"
        staged_files = {}
        for path in sorted(installed.rglob("*")):
            if path.is_symlink() or not (path.is_dir() or path.is_file()):
                raise ReleaseError("The installed skill contains an unsupported file type.")
            if path.is_file():
                staged_files[path.relative_to(installed).as_posix()] = path.read_bytes()
        if staged_files != files:
            raise ReleaseError("The installed skill does not match the selected tagged files.")
        files = staged_files
    files["release.json"] = json_bytes(provenance)
    output.mkdir(parents=True, exist_ok=True)
    source_archive = output / f"council-of-high-intelligence-{version}.tar.gz"
    source_tar = git(root, "archive", "--format=tar", f"--prefix=council-of-high-intelligence-{version}/", commit)
    compressed = io.BytesIO()
    with gzip.GzipFile(filename="", mode="wb", fileobj=compressed, mtime=0) as package:
        package.write(source_tar)
    source_archive.write_bytes(compressed.getvalue())
    archive = output / f"council-{version}.zip"
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_STORED) as package:
        for name, data in sorted(files.items()):
            member = zipfile.ZipInfo("council/" + name, date_time=(1980, 1, 1, 0, 0, 0))
            member.create_system = 3
            member.external_attr = (0o100755 if name == "scripts/council.py" else 0o100644) << 16
            package.writestr(member, data)
    (output / "release.json").write_bytes(json_bytes(provenance))
    (output / "SHA256SUMS").write_text("".join(
        f"{hashlib.sha256((output / name).read_bytes()).hexdigest()}  {name}\n"
        for name in sorted((archive.name, source_archive.name, "release.json"))), encoding="utf-8")
    return provenance


def gh_json(args: list[str], repo: str) -> dict:
    return json.loads(command(["gh", *args, "--repo", repo]))


def release_view(tag: str, repo: str) -> dict | None:
    # The list endpoint distinguishes a missing release from an API failure.
    rows = json.loads(command(["gh", "api", "--paginate", "--slurp", f"repos/{repo}/releases"]))
    releases = [item for page in rows for item in page]
    matches = [item for item in releases if item.get("tag_name") == tag]
    if len(matches) > 1:
        raise ReleaseError("More than one release has the selected tag.")
    if not matches:
        return None
    return gh_json(["release", "view", tag, "--json",
                    "tagName,targetCommitish,isDraft,isPrerelease,assets"], repo)


def verify_assets(directory: Path, tag: str) -> tuple[dict, list[str]]:
    provenance = json.loads((directory / "release.json").read_text(encoding="utf-8"))
    version = version_from_tag(tag)
    commit = provenance.get("source_commit")
    if (provenance != {"schema_version": 1, "source_commit": commit, "tag": tag, "version": version}
            or not isinstance(commit, str) or not re.fullmatch(r"[a-f0-9]{40}", commit)):
        raise ReleaseError("The release provenance is not valid.")
    archive = f"council-{version}.zip"
    expected = {archive, f"council-of-high-intelligence-{version}.tar.gz", "release.json"}
    seen = set()
    for line in (directory / "SHA256SUMS").read_text(encoding="utf-8").splitlines():
        match = re.fullmatch(r"([a-f0-9]{64})  ([^/]+)", line)
        if not match or match[2] not in expected or match[2] in seen:
            raise ReleaseError("The checksum list is not valid.")
        seen.add(match[2])
        if hashlib.sha256((directory / match[2]).read_bytes()).hexdigest() != match[1]:
            raise ReleaseError("A release asset checksum does not match.")
    if seen != expected:
        raise ReleaseError("The checksum list is not complete.")
    with zipfile.ZipFile(directory / archive) as package:
        if package.read("council/release.json") != (directory / "release.json").read_bytes():
            raise ReleaseError("The archive provenance does not match.")
    return provenance, sorted(expected | {"SHA256SUMS"})


def publish(directory: Path, tag: str, repo: str, notes: Path) -> None:
    """Publish verified assets once. An exact rerun makes no changes."""
    provenance, names = verify_assets(directory, tag)
    commit = provenance["source_commit"]
    remote = json.loads(command(["gh", "api", f"repos/{repo}/commits/{tag}"]))
    if remote.get("sha") != commit:
        raise ReleaseError("The remote tag does not match the package commit.")
    prerelease = tag.endswith(("-alpha", "-beta"))
    release = release_view(tag, repo)
    if release is None:
        args = ["gh", "release", "create", tag, "--repo", repo, "--verify-tag", "--target", commit,
                "--title", tag, "--notes-file", str(notes), "--draft"]
        if prerelease:
            args.extend(["--prerelease", "--latest=false"])
        command(args)
        release = release_view(tag, repo)
    if (not release or release.get("tagName") != tag or release.get("targetCommitish") != commit
            or release.get("isPrerelease") is not prerelease):
        raise ReleaseError("The existing release does not match the package.")
    assets = release.get("assets", [])
    asset_names = [item["name"] for item in assets]
    if len(asset_names) != len(set(asset_names)) or set(asset_names) - set(names):
        raise ReleaseError("The release contains unexpected or repeated assets.")
    missing = sorted(set(names) - set(asset_names))
    if missing and not release["isDraft"]:
        raise ReleaseError("The published release is incomplete. No assets were changed.")
    with tempfile.TemporaryDirectory(prefix="council-release-check-") as temporary:
        downloaded = Path(temporary)
        for name in sorted(asset_names):
            command(["gh", "release", "download", tag, "--repo", repo, "--pattern", name,
                     "--dir", str(downloaded)])
            if (downloaded / name).read_bytes() != (directory / name).read_bytes():
                raise ReleaseError("An existing release asset has different bytes.")
        for name in missing:
            command(["gh", "release", "upload", tag, "--repo", repo, str(directory / name)])
            command(["gh", "release", "download", tag, "--repo", repo, "--pattern", name,
                     "--dir", str(downloaded)])
            if (downloaded / name).read_bytes() != (directory / name).read_bytes():
                raise ReleaseError("An uploaded release asset has different bytes.")
        verify_assets(downloaded, tag)
    if release["isDraft"]:
        args = ["gh", "release", "edit", tag, "--repo", repo, "--draft=false"]
        if prerelease:
            args.append("--latest=false")
        command(args)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="operation", required=True)
    package = subparsers.add_parser("build")
    package.add_argument("--root", type=Path, default=Path(__file__).resolve().parent.parent)
    package.add_argument("--output", type=Path, required=True)
    package.add_argument("--tag", required=True)
    release = subparsers.add_parser("publish")
    release.add_argument("--directory", type=Path, required=True)
    release.add_argument("--tag", required=True)
    release.add_argument("--repo", required=True)
    release.add_argument("--notes", type=Path, required=True)
    args = parser.parse_args()
    try:
        if args.operation == "build":
            build(args.root, args.output, args.tag)
        else:
            publish(args.directory, args.tag, args.repo, args.notes)
    except (ReleaseError, OSError, ValueError, zipfile.BadZipFile) as error:
        parser.exit(1, f"Release failed: {error}\n")


if __name__ == "__main__":
    main()

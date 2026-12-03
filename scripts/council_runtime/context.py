"""Freeze one initial context and a restricted working-tree snapshot per run."""

from __future__ import annotations

import hashlib
import json
import os
import selectors
import signal
import stat
import subprocess
import time
from pathlib import Path

from .common import RouteError


EXCLUDED_PARTS = {
    ".git", ".hg", ".svn", ".gemini", ".opencode", ".codex", ".claude",
    ".agents", "node_modules", ".venv", "venv", "__pycache__",
}
EXCLUDED_NAMES = {"AGENTS.md", "GEMINI.md", "CLAUDE.md", "opencode.json", "opencode.jsonc"}
SECRET_SUFFIXES = {".pem", ".key", ".p12", ".pfx", ".keystore"}
_EXCLUDED_PARTS_CASEFOLD = {name.casefold() for name in EXCLUDED_PARTS}
_EXCLUDED_NAMES_CASEFOLD = {name.casefold() for name in EXCLUDED_NAMES}


def digest(data: bytes | str) -> str:
    if isinstance(data, str):
        data = data.encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def git(repo: Path, *args: str, max_bytes: int = 4_000_000) -> bytes:
    """Read local Git data with bounded binary output and no external helpers."""
    command = [
        "git", "-C", str(repo), "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null",
        "-c", "diff.external=", "-c", "core.pager=cat", "-c", "color.ui=false",
        "-c", "diff.relative=false", *args,
    ]
    env = {"PATH": os.defpath, "HOME": str(repo), "GIT_CONFIG_NOSYSTEM": "1",
           "GIT_CONFIG_GLOBAL": os.devnull, "GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C"}
    if max_bytes < 1:
        raise RouteError("Git output exceeds the available context limit")
    try:
        process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   stdin=subprocess.DEVNULL, env=env, start_new_session=True)
    except OSError as exc:
        raise RouteError(f"Cannot read repository metadata: {type(exc).__name__}") from None
    output = bytearray()
    total = 0
    deadline = time.monotonic() + 20
    try:
        with selectors.DefaultSelector() as selector:
            for stream in (process.stdout, process.stderr):
                os.set_blocking(stream.fileno(), False)
                selector.register(stream, selectors.EVENT_READ)
            while selector.get_map():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise RouteError("Git metadata/diff request timed out")
                for key, _ in selector.select(min(0.1, remaining)):
                    chunk = os.read(key.fd, min(65536, max_bytes - total + 1))
                    if not chunk:
                        selector.unregister(key.fileobj)
                        key.fileobj.close()
                        continue
                    total += len(chunk)
                    if total > max_bytes:
                        raise RouteError("Git metadata/diff output exceeds the configured limit")
                    if key.fileobj is process.stdout:
                        output.extend(chunk)
            try:
                process.wait(timeout=max(0.001, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                raise RouteError("Git metadata/diff request timed out") from None
    finally:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.wait()
        process.stdout.close()
        process.stderr.close()
    if process.returncode:
        raise RouteError("Git metadata/diff request failed; check the repository and revision")
    return bytes(output)


def exclusion_reason(relative: str) -> str | None:
    path = Path(relative)
    if path.is_absolute() or any(part in {"..", ""} for part in path.parts):
        return "unsafe_path"
    # APFS is normally case-insensitive: gemini.md can be loaded as GEMINI.md.
    if any(part.casefold() in _EXCLUDED_PARTS_CASEFOLD for part in path.parts):
        return "agent_state_or_dependency"
    name = path.name.casefold()
    if name in _EXCLUDED_NAMES_CASEFOLD:
        return "automatic_agent_instructions"
    if (name == ".env" or name.startswith(".env.") or
            path.suffix.casefold() in SECRET_SUFFIXES or name in {
                "auth.json", "oauth_creds.json", "credentials.json", "id_rsa", "id_ed25519",
            }):
        return "credential_filename"
    return None


def _read_beneath(repo: Path, relative: str, limit: int) -> bytes:
    """Use directory FDs and O_NOFOLLOW at every level, including parent dirs."""
    parts = Path(relative).parts
    if not parts or Path(relative).is_absolute() or ".." in parts:
        raise RouteError("unsafe_path")
    fd = os.open(repo, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for part in parts[:-1]:
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = child
        leaf = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
        try:
            info = os.fstat(leaf)
            if not stat.S_ISREG(info.st_mode):
                raise RouteError("not_regular_file")
            if info.st_size > limit:
                raise RouteError("file_size_limit")
            data = bytearray()
            while chunk := os.read(leaf, min(65536, limit + 1 - len(data))):
                data.extend(chunk)
                if len(data) > limit:
                    raise RouteError("file_size_limit")
            return bytes(data)
        finally:
            os.close(leaf)
    finally:
        os.close(fd)


def freeze_repository(repo: Path | None, destination: Path, *, include: list[str] | None = None,
                      max_file_bytes: int = 2_000_000, max_total_bytes: int = 50_000_000) -> dict:
    destination.mkdir(parents=True, mode=0o700)
    manifest = {"scope": "tracked working-tree files plus explicit includes", "files": [], "omitted": []}
    if repo is None:
        manifest["scope"] = "no repository supplied"
        return manifest
    root = Path(git(repo, "rev-parse", "--show-toplevel").decode().strip()).resolve()
    if root != repo.resolve():
        raise RouteError("--repo must name the repository root")
    raw = git(repo, "ls-files", "--cached", "-z")
    manifest["index_paths_sha256"] = digest(raw)
    paths = set(os.fsdecode(x) for x in raw.split(b"\x00") if x)
    paths.update(include or [])
    total = 0
    for relative in sorted(paths):
        reason = exclusion_reason(relative)
        if reason:
            manifest["omitted"].append({"path": relative, "reason": reason})
            continue
        try:
            data = _read_beneath(repo, relative, max_file_bytes)
        except (OSError, RouteError) as exc:
            reason = str(exc) if isinstance(exc, RouteError) else type(exc).__name__
            manifest["omitted"].append({"path": relative, "reason": reason})
            continue
        if b"\x00" in data:
            manifest["omitted"].append({"path": relative, "reason": "binary_file"})
            continue
        try:
            data.decode("utf-8")
        except UnicodeDecodeError:
            manifest["omitted"].append({"path": relative, "reason": "not_utf8"})
            continue
        total += len(data)
        if total > max_total_bytes:
            raise RouteError("Repository snapshot exceeds max_snapshot_bytes; no provider call made")
        target = destination / relative
        target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        target.write_bytes(data)
        target.chmod(0o444)
        manifest["files"].append({"path": relative, "sha256": digest(data), "bytes": len(data)})
    manifest["total_bytes"] = total
    manifest["sha256"] = digest(json.dumps(manifest["files"], sort_keys=True))
    return manifest


def _verify_unchanged(repo: Path, manifest: dict) -> None:
    """Reject observable edits during preparation; never called in stage 2."""
    if digest(git(repo, "ls-files", "--cached", "-z")) != manifest["index_paths_sha256"]:
        raise RouteError("Repository index paths changed while preparing context; rerun")
    for item in manifest["files"]:
        try:
            current = _read_beneath(repo, item["path"], item["bytes"])
        except (OSError, RouteError):
            raise RouteError("Repository files changed while preparing context; rerun") from None
        if digest(current) != item["sha256"]:
            raise RouteError("Repository files changed while preparing context; rerun")


def initial_context(*, repo: Path | None, diff_ref: str | None, materials: list[Path],
                    manifest: dict, max_bytes: int = 1_000_000) -> str:
    """Prepare exactly once; stage 2 uses this string without reading the repo."""
    bundle = {"materials": [], "repository_scope": manifest["scope"],
              "available_files": [x["path"] for x in manifest["files"]],
              "omitted_files": list(manifest["omitted"])}
    if diff_ref is not None:
        if repo is None or diff_ref.startswith("-") or not diff_ref:
            raise RouteError("A diff needs --repo and a non-option revision")
        # Resolve first so a revision cannot add git options; no textconv/external diff.
        revision = git(repo, "rev-parse", "--verify", "--end-of-options", diff_ref + "^{commit}", max_bytes=4096).decode().strip()
        bundle["diff_base"] = revision
        # Restrict diff paths to snapshot scope, excluding credential/config files.
        # Pathspecs are literal; a filename starting ':(' cannot inject a pathspec.
        paths = [x["path"] for x in manifest["files"]]
        deleted = git(repo, "diff", "--no-ext-diff", "--no-textconv", "--name-only", "--diff-filter=D", "-z", revision, "--")
        bundle["diff_only_files"] = []
        for raw_path in deleted.split(b"\x00"):
            if not raw_path:
                continue
            relative = os.fsdecode(raw_path)
            reason = exclusion_reason(relative)
            if reason:
                # A file already deleted from the index need not appear in the
                # snapshot manifest. Still explicitly account for its omission.
                bundle["omitted_files"].append({"path": relative, "reason": reason})
                continue
            object_name = revision + ":" + relative
            kind = git(repo, "cat-file", "-t", object_name, max_bytes=100).strip()
            if kind != b"blob":
                reason = "deleted_non_blob"
            else:
                size = int(git(repo, "cat-file", "-s", object_name, max_bytes=100).strip())
                if size > min(2_000_000, max_bytes):
                    reason = "deleted_file_size_limit"
                else:
                    data = git(repo, "cat-file", "blob", object_name, max_bytes=max(1, size))
                    if b"\x00" in data:
                        reason = "deleted_binary_file"
                    else:
                        try:
                            data.decode("utf-8")
                        except UnicodeDecodeError:
                            reason = "deleted_not_utf8"
            if reason:
                bundle["omitted_files"].append({"path": relative, "reason": reason})
            else:
                paths.append(relative)
                bundle["diff_only_files"].append({"path": relative, "bytes": size, "sha256": digest(data)})
        diffs = []
        diff_bytes = 0
        paths = sorted(set(paths))
        for start in range(0, len(paths), 100):
            output = git(repo, "--literal-pathspecs", "diff", "--no-ext-diff", "--no-textconv", "--unified=5", revision,
                         "--", *paths[start:start + 100], max_bytes=max_bytes - diff_bytes)
            diff_bytes += len(output)
            diffs.append(output.decode("utf-8", "replace"))
        bundle["diff"] = "".join(diffs)
    for path in materials:
        with path.open("rb") as stream:
            data = stream.read(max_bytes + 1)
        if len(data) > max_bytes:
            raise RouteError(f"Material exceeds context limit: {path.name}")
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            raise RouteError(f"Material must be UTF-8 text: {path.name}") from None
        bundle["materials"].append({"name": path.name, "sha256": digest(data), "text": text})
    context = json.dumps(bundle, ensure_ascii=False, indent=2)
    if len(context.encode("utf-8")) > max_bytes:
        raise RouteError("Initial context exceeds max_context_bytes; select a smaller diff/material set")
    if repo is not None:
        _verify_unchanged(repo, manifest)
    return context

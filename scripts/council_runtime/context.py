"""Freeze one initial context and a restricted working-tree snapshot per run."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import sys
from pathlib import Path

from .common import CollectionCancelled, RouteError, capture_process, check_cancelled


EXCLUDED_PARTS = {
    ".git", ".hg", ".svn", ".gemini", ".opencode", ".codex", ".claude",
    ".agents", ".agent", "_agents", "_agent", "node_modules", ".venv", "venv", "__pycache__",
}
EXCLUDED_NAMES = {"AGENTS.md", "GEMINI.md", "CLAUDE.md", "opencode.json", "opencode.jsonc"}
SECRET_SUFFIXES = {".pem", ".key", ".p12", ".pfx", ".keystore"}
_EXCLUDED_PARTS_CASEFOLD = {name.casefold() for name in EXCLUDED_PARTS}
_EXCLUDED_NAMES_CASEFOLD = {name.casefold() for name in EXCLUDED_NAMES}


class ContextError(RouteError):
    """An input or context error safe to show in the saved job status."""


def digest(data: bytes | str) -> str:
    if isinstance(data, str):
        data = data.encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def git(repo: Path, *args: str, max_bytes: int = 4_000_000, cancel_event=None) -> bytes:
    """Read local Git data with bounded binary output."""
    repo = repo.absolute()
    command = [
        "git", "--no-pager", "--no-optional-locks", "-C", str(repo),
        "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null",
        "-c", "diff.external=", "-c", "color.ui=false",
        "-c", "diff.relative=false", *args,
    ]
    env = {name: os.environ[name] for name in ("HOME", "XDG_CONFIG_HOME") if name in os.environ}
    env.update(PATH=os.defpath, GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0", LC_ALL="C")
    if max_bytes < 1:
        raise ContextError("Git output exceeds the available context limit")
    try:
        process = capture_process(command, cwd=repo, env=env, timeout=20, max_output_bytes=max_bytes,
                                  cancel_event=cancel_event)
    except OSError as exc:
        raise ContextError(f"Cannot read repository metadata: {type(exc).__name__}") from None
    if process.status == "interrupted":
        raise CollectionCancelled
    if process.status != "ok":
        message = {
            "timeout": "Git metadata/diff request timed out",
            "output_limit": "Git metadata/diff output exceeds the configured limit",
            "cleanup_error": "Git did not confirm process cleanup",
        }.get(process.status, "Git metadata/diff request failed. Check the repository and revision")
        if process.cleanup_error:
            message += f". Cleanup detail: {process.cleanup_error}"
        raise ContextError(message)
    return process.stdout


def repository_root(repo: Path, *, cancel_event=None) -> Path:
    path = git(repo, "rev-parse", "--show-toplevel", cancel_event=cancel_event)
    root = Path(os.fsdecode(path).removesuffix("\n")).resolve()
    if root != repo.resolve():
        raise ContextError("--repo must name the repository root")
    return root


def resolve_diff_ref(repo: Path | None, diff_ref: str, *, cancel_event=None) -> str:
    if repo is None or diff_ref.startswith("-") or not diff_ref:
        raise ContextError("A diff needs --repo and a non-option revision")
    try:
        return git(repo, "rev-parse", "--verify", "--end-of-options", diff_ref + "^{commit}",
                   max_bytes=4096, cancel_event=cancel_event).decode("ascii").strip()
    except ContextError as exc:
        raise ContextError(f"Cannot resolve --diff to a commit. {exc}") from None


def _git_diff_command(repo: Path, cancel_event=None) -> list[str]:
    # A worktree diff can start a clean or process filter while it reads a file.
    keys = git(repo, "config", "--includes", "--name-only", "-z", "--list",
               cancel_event=cancel_event).split(b"\x00")
    settings = []
    for raw in sorted(set(keys)):
        key = os.fsdecode(raw)
        if key.startswith("filter.") and key.endswith((".clean", ".process", ".required")):
            if "=" in key:
                raise ContextError("Cannot disable a Git filter with an invalid name")
            settings.extend(["-c", key + ("=false" if key.endswith(".required") else "=")])
    return [
        *settings, "--literal-pathspecs", "diff", "--no-ext-diff", "--no-textconv",
        "--no-renames", "--ignore-submodules=dirty",
    ]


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


def _file_identity(info: os.stat_result) -> tuple:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _read_beneath(repo: Path, relative: str, limit: int, cancel_event=None, *,
                  original: os.stat_result | None = None) -> bytes:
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
            if original is not None and _file_identity(original) != _file_identity(info):
                raise RouteError("The source changed while Council copied it.")
            data = bytearray()
            while chunk := os.read(leaf, min(65536, limit + 1 - len(data))):
                check_cancelled(cancel_event)
                data.extend(chunk)
                if len(data) > limit:
                    raise RouteError("file_size_limit")
            if original is not None and _file_identity(original) != _file_identity(os.fstat(leaf)):
                raise RouteError("The source changed while Council copied it.")
            return bytes(data)
        finally:
            os.close(leaf)
    finally:
        os.close(fd)


def absolute_source(path: Path) -> Path:
    """Resolve relative selections without following file symlinks."""
    return Path(os.path.abspath(path.expanduser()))


def _source_path(path: Path) -> Path:
    # macOS exposes these system directories through root-level aliases.
    if sys.platform == "darwin" and len(path.parts) > 2 and path.parts[1] in {"etc", "tmp", "var"}:
        alias = Path("/", path.parts[1])
        canonical = Path("/private", path.parts[1])
        if alias.is_symlink() and alias.resolve() == canonical:
            return canonical.joinpath(*path.parts[2:])
    return path


def freeze_sources(paths: list[Path], destination: Path, *, max_file_bytes: int,
                   max_total_bytes: int, cancel_event=None) -> tuple[dict, dict[str, str]]:
    """Copy explicitly selected text files without opening adjacent files."""
    check_cancelled(cancel_event)
    destination.mkdir(parents=True, mode=0o700)
    directory = destination / "materials"
    directory.mkdir(mode=0o700)
    entries = []
    aliases = {}
    total = 0
    for number, selected in enumerate(paths, 1):
        check_cancelled(cancel_event)
        selected = absolute_source(selected)
        path = _source_path(selected)
        source_id = f"M{number:03d}"
        relative = path.relative_to(path.anchor).as_posix()
        attachments = Path.home() / ".codex" / "attachments"
        policy_path = path.relative_to(attachments).as_posix() if path.is_relative_to(attachments) else relative
        if reason := exclusion_reason(policy_path):
            raise ContextError(f"Cannot use source {source_id} ({path.name!r}). File policy: {reason}.")
        try:
            original = path.lstat()
            if not stat.S_ISREG(original.st_mode):
                raise RouteError("Select a regular file without a symbolic link.")
            data = _read_beneath(Path(path.anchor), relative, max_file_bytes, cancel_event, original=original)
            if _file_identity(original) != _file_identity(path.lstat()):
                raise RouteError("The source changed while Council copied it.")
            if b"\x00" in data:
                raise RouteError("The source contains binary data.")
            data.decode("utf-8")
        except UnicodeDecodeError:
            raise ContextError(f"Source {source_id} ({path.name!r}) must contain UTF-8 text.") from None
        except (OSError, RouteError) as exc:
            reason = type(exc).__name__ if isinstance(exc, OSError) else str(exc)
            raise ContextError(f"Cannot copy source {source_id} ({path.name!r}). {reason}") from None
        total += len(data)
        if total > max_total_bytes:
            raise ContextError("The selected files exceed max_snapshot_bytes.")
        target = directory / (source_id + ".txt")
        target.write_bytes(data)
        target.chmod(0o444)
        entries.append({
            "id": source_id, "path": target.relative_to(destination).as_posix(), "name": path.name,
            "bytes": len(data), "sha256": digest(data),
            "lines": data.count(b"\n") + int(bool(data) and not data.endswith(b"\n")),
        })
        for source in (selected, path):
            aliases[str(source)] = source_id
            aliases[source.as_uri()] = source_id
            if source.is_relative_to(Path.home()):
                aliases["~/" + source.relative_to(Path.home()).as_posix()] = source_id
    return {"scope": "selected source files", "files": entries, "omitted": [], "total_bytes": total,
            "sha256": digest(json.dumps(entries, sort_keys=True))}, aliases


def freeze_repository(repo: Path | None, destination: Path, *, include: list[str] | None = None,
                      max_file_bytes: int = 2_000_000, max_total_bytes: int = 50_000_000,
                      cancel_event=None) -> dict:
    check_cancelled(cancel_event)
    destination.mkdir(parents=True, mode=0o700)
    manifest = {"scope": "tracked working-tree files plus explicit includes", "files": [], "omitted": []}
    if repo is None:
        manifest["scope"] = "no repository supplied"
        return manifest
    repository_root(repo, cancel_event=cancel_event)
    raw = git(repo, "ls-files", "--cached", "-z", cancel_event=cancel_event)
    manifest["index_paths_sha256"] = digest(raw)
    paths = set(os.fsdecode(x) for x in raw.split(b"\x00") if x)
    cli_only_paths = set(include or []) - paths
    manifest["cli_only_paths"] = sorted(cli_only_paths)
    paths.update(cli_only_paths)
    total = 0
    for relative in sorted(paths):
        check_cancelled(cancel_event)
        reason = exclusion_reason(relative)
        if reason:
            manifest["omitted"].append({"path": relative, "reason": reason})
            continue
        try:
            data = _read_beneath(repo, relative, max_file_bytes, cancel_event)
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
            raise ContextError("Repository snapshot exceeds max_snapshot_bytes. No provider call was made.")
        target = destination / relative
        target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        target.write_bytes(data)
        target.chmod(0o444)
        manifest["files"].append({"path": relative, "sha256": digest(data), "bytes": len(data)})
    manifest["total_bytes"] = total
    manifest["sha256"] = digest(json.dumps(manifest["files"], sort_keys=True))
    return manifest


def _verify_unchanged(repo: Path, manifest: dict, cancel_event=None) -> None:
    """Reject observable edits during preparation; never called in stage 2."""
    if digest(git(repo, "ls-files", "--cached", "-z", cancel_event=cancel_event)) != manifest["index_paths_sha256"]:
        raise ContextError("Repository index paths changed while preparing context. Start a new run.")
    for item in manifest["files"]:
        check_cancelled(cancel_event)
        try:
            current = _read_beneath(repo, item["path"], item["bytes"], cancel_event)
        except (OSError, RouteError):
            raise ContextError("Repository files changed while preparing context. Start a new run.") from None
        if digest(current) != item["sha256"]:
            raise ContextError("Repository files changed while preparing context. Start a new run.")


def _deleted_file(repo: Path, revision: str, path: str, max_bytes: int,
                  cancel_event=None) -> tuple[dict | None, str | None]:
    entry = git(repo, "--literal-pathspecs", "ls-tree", "-z", revision, "--", path, cancel_event=cancel_event)
    fields = entry.partition(b"\t")[0].split()
    if len(fields) != 3 or fields[1] != b"blob":
        return None, "deleted_non_blob"
    if fields[0] not in {b"100644", b"100755"}:
        return None, "deleted_not_regular_file"
    object_id = fields[2].decode("ascii")
    size = int(git(repo, "cat-file", "-s", object_id, max_bytes=100, cancel_event=cancel_event).strip())
    if size > min(2_000_000, max_bytes):
        return None, "deleted_file_size_limit"
    data = git(repo, "cat-file", "blob", object_id, max_bytes=max(1, size), cancel_event=cancel_event)
    if b"\x00" in data:
        return None, "deleted_binary_file"
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        return None, "deleted_not_utf8"
    return {"path": path, "bytes": size, "sha256": digest(data)}, None


def initial_context(*, repo: Path | None, diff_ref: str | None, materials: list[Path],
                    manifest: dict, max_bytes: int = 1_000_000, cancel_event=None) -> str:
    """Prepare exactly once; stage 2 uses this string without reading the repo."""
    check_cancelled(cancel_event)
    cli_only_paths = set(manifest.get("cli_only_paths", []))
    available = {item["path"] for item in manifest["files"]} - cli_only_paths
    omitted = {item["path"]: item["reason"] for item in manifest["omitted"] if item["path"] not in cli_only_paths}
    scope = "tracked working-tree files" if repo is not None else manifest["scope"]
    bundle = {"materials": [], "repository_scope": scope}
    if manifest["scope"] == "selected source files":
        bundle["source_files"] = manifest["files"]
    if diff_ref is not None:
        # Resolve first so a revision cannot add git options; no textconv/external diff.
        revision = resolve_diff_ref(repo, diff_ref, cancel_event=cancel_event)
        bundle["diff_base"] = revision
        diff_command = _git_diff_command(repo, cancel_event)
        raw = git(repo, *diff_command, "--name-status", "-z", revision, "--", cancel_event=cancel_event)
        entries = raw.split(b"\x00")[:-1]
        if (raw and not raw.endswith(b"\x00")) or len(entries) % 2:
            raise ContextError("Git returned an invalid list of changed paths")
        changed = {os.fsdecode(path): status for status, path in zip(entries[::2], entries[1::2])}
        available.intersection_update(changed)
        omitted = {path: reason for path, reason in omitted.items() if path in changed}
        paths = set(available)
        bundle["diff_only_files"] = []
        for path, status in sorted(changed.items()):
            check_cancelled(cancel_event)
            if path in cli_only_paths:
                continue
            reason = exclusion_reason(path)
            if reason:
                omitted[path] = reason
                continue
            if status != b"D":
                continue
            entry, reason = _deleted_file(repo, revision, path, max_bytes, cancel_event)
            if reason:
                omitted[path] = reason
            else:
                paths.add(path)
                omitted.pop(path, None)
                bundle["diff_only_files"].append(entry)
        diffs = []
        diff_bytes = 0
        paths = sorted(paths - omitted.keys())
        for start in range(0, len(paths), 100):
            output = git(
                repo, *diff_command, "--unified=5", revision, "--", *paths[start:start + 100],
                max_bytes=max_bytes - diff_bytes, cancel_event=cancel_event,
            )
            diff_bytes += len(output)
            diffs.append(output.decode("utf-8", "replace"))
        bundle["diff"] = "".join(diffs)
    bundle["available_files"] = sorted(available - omitted.keys())
    bundle["omitted_files"] = [{"path": path, "reason": reason} for path, reason in sorted(omitted.items())]
    for path in materials:
        check_cancelled(cancel_event)
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
            with os.fdopen(fd, "rb") as stream:
                if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                    raise ContextError(f"Material must be a regular file. Check {path.name!r}.")
                data = bytearray()
                while chunk := stream.read(min(65536, max_bytes + 1 - len(data))):
                    check_cancelled(cancel_event)
                    data.extend(chunk)
        except OSError as exc:
            raise ContextError(f"Cannot read material {path.name!r} ({type(exc).__name__}).") from None
        if len(data) > max_bytes:
            raise ContextError(f"Material exceeds context limit: {path.name!r}")
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            raise ContextError(f"Material must be UTF-8 text: {path.name!r}") from None
        bundle["materials"].append({"name": path.name, "sha256": digest(bytes(data)), "text": text})
    context = json.dumps(bundle, ensure_ascii=False, indent=2)
    if len(context.encode("utf-8")) > max_bytes:
        raise ContextError("Initial context exceeds max_context_bytes. Select a smaller diff or fewer materials.")
    if repo is not None:
        _verify_unchanged(repo, manifest, cancel_event)
    return context

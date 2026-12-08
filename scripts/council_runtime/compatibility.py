"""Check installed CLI contracts without provider credentials or public network access."""

from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import shutil
import sys
import stat
import tempfile
from contextlib import contextmanager
from pathlib import Path

from .common import RouteError, check_cancelled, clean_environment, run_process, state_lock, write_private


_SCHEMA = 2
_NETWORK_NAMESPACE = None
_VERSION_PATTERN = r"\d+\.\d+\.\d+(?:-[A-Za-z0-9.-]+)?(?:\+[A-Za-z0-9.-]+)?"
_MAX_BINARY_BYTES = 512 * 1024 * 1024
_NATIVE_HEADERS = {b"\x7fELF", b"\xcf\xfa\xed\xfe", b"\xce\xfa\xed\xfe", b"\xfe\xed\xfa\xcf",
                   b"\xfe\xed\xfa\xce", b"\xca\xfe\xba\xbe", b"\xbe\xba\xfe\xca"}
_OFFLINE_POLICY = ('(version 1) (allow default) (deny network*) '
                   '(allow network-outbound (remote ip "localhost:*")) '
                   '(allow network-inbound (local ip "localhost:*")) '
                   '(allow network-bind (local ip "localhost:*"))')


class CompatibilityError(RouteError):
    """A local check failed after the executable version was observed."""

    def __init__(self, message: str, metadata: dict):
        super().__init__(message)
        self.metadata = metadata


def offline_command(argv: list[str]) -> list[str]:
    """Limit native contract probes to loopback connections."""
    if platform.system() == "Darwin" and Path("/usr/bin/sandbox-exec").is_file():
        return ["/usr/bin/sandbox-exec", "-p", _OFFLINE_POLICY, *argv]
    if platform.system() == "Linux":
        if _NETWORK_NAMESPACE == os.stat("/proc/self/ns/net").st_ino:
            return argv
        bubblewrap = shutil.which("bwrap")
        if bubblewrap:
            return [bubblewrap, "--unshare-user", "--unshare-net", "--bind", "/", "/",
                    "--proc", "/proc", "--dev-bind", "/dev", "/dev", "--die-with-parent", "--new-session", "--", *argv]
        raise RouteError("Offline CLI isolation requires bubblewrap (bwrap) on Linux. No provider request was made.")
    raise RouteError("Offline CLI isolation is not available on this platform. No provider request was made.")


def _file_digest(path: Path, cancel_event=None, *, allow_empty: bool = False) -> tuple[str, bool]:
    try:
        source = path.resolve(strict=True)
        with os.fdopen(os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
            before = os.fstat(stream.fileno())
            if not stat.S_ISREG(before.st_mode) or not 0 <= before.st_size <= _MAX_BINARY_BYTES:
                raise ValueError
            if not allow_empty and before.st_size == 0:
                raise ValueError
            digest = hashlib.sha256()
            header = stream.read(4)
            digest.update(header)
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                check_cancelled(cancel_event)
                digest.update(block)
            after = os.fstat(stream.fileno())
        if (before.st_ino, before.st_size, before.st_mtime_ns) != (after.st_ino, after.st_size, after.st_mtime_ns):
            raise ValueError
    except (OSError, ValueError):
        raise RouteError("Cannot identify an unchanged regular CLI component.") from None
    return digest.hexdigest(), header in _NATIVE_HEADERS


def _bundle_digest(bundle: Path, cancel_event=None) -> str:
    digest = hashlib.sha256()
    total = 0
    for path in sorted(bundle.rglob("*")):
        check_cancelled(cancel_event)
        relative = path.relative_to(bundle).as_posix()
        if path.is_symlink():
            if not path.resolve(strict=True).is_relative_to(bundle):
                raise RouteError("The CLI bundle contains an external symbolic link.")
            digest.update(json.dumps(["link", relative, os.readlink(path)]).encode())
            continue
        if path.is_dir():
            digest.update(json.dumps(["directory", relative]).encode())
            continue
        total += path.stat().st_size
        if total > _MAX_BINARY_BYTES:
            raise RouteError("The CLI bundle exceeds the compatibility size limit.")
        digest.update(json.dumps(["file", relative, _file_digest(path, cancel_event, allow_empty=True)[0]]).encode())
    return digest.hexdigest()


def fingerprint(command: list[str], cancel_event=None) -> dict:
    if not command or not isinstance(command[0], str) or not Path(command[0]).is_absolute():
        raise RouteError("CLI compatibility checks require a resolved executable path.")
    binary, native = _file_digest(Path(command[0]), cancel_event)
    components = [["executable", binary]]
    bundle = next((parent for parent in Path(command[0]).resolve().parents if parent.suffix == ".app"), None)
    if bundle is not None:
        components.append(["bundle", _bundle_digest(bundle, cancel_event)])
    for value in command[1:]:
        if not isinstance(value, str) or not value or "\x00" in value:
            raise RouteError("CLI command arguments must be nonempty strings.")
        if Path(value).is_absolute() and Path(value).is_file():
            components.append(["file", _file_digest(Path(value), cancel_event)[0]])
        else:
            components.append(["argument", value])
    encoded = json.dumps(components, separators=(",", ":")).encode()
    return {"binary_sha256": binary, "command_sha256": hashlib.sha256(encoded).hexdigest(),
            "cacheable": len(command) == 1 and native}


def _contract_digest() -> str:
    digest = hashlib.sha256()
    for source in sorted(Path(__file__).parent.glob("*.py")):
        digest.update(source.name.encode())
        digest.update(b"\0")
        digest.update(source.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()


def _cache_directory(state: Path, source_env: dict) -> Path | None:
    home = source_env.get("HOME")
    directory = Path(home) / ".cache/council/compatibility" if home and Path(home).is_absolute() else state / "compatibility-cache"
    try:
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        info = directory.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            return None
        if directory.resolve() != directory.absolute():
            return None
    except OSError:
        return None
    return directory


def _cached(path: Path, key: str) -> str | None:
    try:
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
                return None
            data = stream.read(65537)
        record = json.loads(data) if len(data) <= 65536 else None
        if not isinstance(record, dict) or set(record) != {"schema_version", "key", "status", "version"}:
            return None
        version = record["version"]
        expected = {"schema_version": _SCHEMA, "key": key, "status": "verified", "version": version}
        if record != expected or not isinstance(version, str) or not re.fullmatch(_VERSION_PATTERN, version):
            return None
        return version
    except (OSError, ValueError):
        return None


@contextmanager
def _cache_lock(directory: Path):
    lock = state_lock(directory)
    try:
        lock.__enter__()
    except OSError:
        yield False
        return
    try:
        yield True
    finally:
        lock.__exit__(None, None, None)


def _version(command: list[str], state: Path, cancel_event=None) -> str:
    with tempfile.TemporaryDirectory(prefix="cli-version-", dir=state) as temporary:
        root = Path(temporary)
        workspace = root / "workspace"
        workspace.mkdir()
        env = clean_environment(root / "state", command)
        result = run_process(offline_command([*command, "--version"]), cwd=workspace, env=env,
                             timeout=20, max_output_bytes=16384, cancel_event=cancel_event)
    check_cancelled(cancel_event)
    versions = re.findall(r"(?<![\w.])v?(\d+\.\d+\.\d+(?:-[A-Za-z0-9.-]+)?(?:\+[A-Za-z0-9.-]+)?)(?![\w.+-])", result.stdout.strip())
    if result.status != "ok":
        raise RouteError("Cannot execute the offline CLI version check. The host must permit network isolation and CLI execution. No provider request was made.")
    if len(versions) != 1:
        raise RouteError("The CLI --version response does not contain one version. No provider request was made.")
    return versions[0]


def _linux_probe(command: list[str], adapter: str, profile: dict, state: Path, cancel_event=None) -> None:
    with tempfile.TemporaryDirectory(prefix="cli-probe-", dir=state) as temporary:
        root = Path(temporary)
        env = clean_environment(root / "state", command)
        worker = str(Path(__file__).with_name("compatibility_worker.py"))
        namespace = str(os.stat("/proc/self/ns/net").st_ino)
        argv = offline_command([sys.executable, "-I", worker, namespace])
        result = run_process(argv, cwd=root, env=env, timeout=180, max_output_bytes=16384,
                             prompt=json.dumps({"command": command, "adapter": adapter, "profile": profile}),
                             cancel_event=cancel_event)
    check_cancelled(cancel_event)
    if result.status != "ok":
        detail = result.stdout.strip()
        if not detail.startswith("Council offline check: ") or len(detail) > 512:
            detail = "Linux network isolation or the local contract check could not complete."
        raise RouteError(detail)


def ensure(command: list[str], state: Path, source_env: dict, *, adapter: str, probe,
           profile: dict | None = None, cancel_event=None) -> dict:
    """Bind successful behavioral checks to the current executable and adapter code."""
    check_cancelled(cancel_event)
    state.mkdir(parents=True, exist_ok=True, mode=0o700)
    identity = fingerprint(command, cancel_event)
    contract = _contract_digest()
    profile = dict(profile or {})
    key_data = [adapter, identity["command_sha256"], contract, platform.system(), platform.release(), platform.machine(), profile]
    key = hashlib.sha256(json.dumps(key_data, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    directory = _cache_directory(state, source_env) if identity["cacheable"] else None
    cache_hit = False

    def verify():
        check_cancelled(cancel_event)
        if platform.system() == "Linux":
            _linux_probe(command, adapter, profile, state, cancel_event)
        else:
            probe()
        check_cancelled(cancel_event)
        if fingerprint(command, cancel_event) != identity or _contract_digest() != contract:
            raise RouteError("The CLI or adapter changed during its compatibility check. Check it again.")

    def check_behavior(observed: str):
        try:
            verify()
        except RouteError as error:
            metadata = {"version": observed, "binary_sha256": identity["binary_sha256"],
                        "command_sha256": identity["command_sha256"],
                        "compatibility": {"status": "failed", "cached": False,
                                          "contract_sha256": contract, "profile": profile}}
            raise CompatibilityError(f"CLI {observed}: {error}", metadata) from None

    version = _cached(directory / (key + ".json"), key) if directory is not None else None
    cache_hit = version is not None
    if not cache_hit and directory is not None:
        with _cache_lock(directory) as locked:
            version = _cached(directory / (key + ".json"), key) if locked else None
            cache_hit = version is not None
            if not locked:
                directory = None
            if locked and not cache_hit:
                version = _version(command, state, cancel_event)
                check_behavior(version)
                try:
                    write_private(directory / (key + ".json"), json.dumps({"schema_version": _SCHEMA, "key": key, "status": "verified", "version": version}))
                except OSError:
                    directory = None
    if version is None:
        version = _version(command, state, cancel_event)
        check_behavior(version)
    if fingerprint(command, cancel_event) != identity:
        raise RouteError("The CLI changed after its compatibility check. Check it again.")
    metadata = {"version": version, "binary_sha256": identity["binary_sha256"],
                "command_sha256": identity["command_sha256"], "checked_command": list(command),
                "compatibility": {"status": "verified", "cached": cache_hit, "contract_sha256": contract, "profile": profile}}
    warnings = []
    if directory is None:
        warnings.append("CLI compatibility results were not cached; the next preparation will check them again.")
    if warnings:
        metadata["warnings"] = warnings
    return metadata


@contextmanager
def execution_guard(metadata: dict):
    identity = fingerprint(metadata["checked_command"])
    if identity["command_sha256"] != metadata["command_sha256"] or _contract_digest() != metadata["compatibility"]["contract_sha256"]:
        raise RouteError("The CLI or adapter changed after preparation. No provider request was made.")
    yield None

"""Shared adapter contracts and bounded subprocess execution."""

from __future__ import annotations

import json
import os
import re
import selectors
import shutil
import signal
import stat
import subprocess
import tempfile
import time
from collections.abc import Callable
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, field
from pathlib import Path

try:
    import fcntl
except ImportError:
    fcntl = None


DEFAULT_TIMEOUT_SECONDS = 600


class RouteError(Exception):
    """An explicit route cannot be used safely; never select a replacement."""


class CollectionCancelled(Exception):
    """The user stopped collection before the next operation."""


def check_cancelled(cancel_event) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise CollectionCancelled


@contextmanager
def state_lock(output: Path, *, blocking: bool = True):
    """Serialize changes to saved results without changing worker ownership."""
    if fcntl is None:
        raise RouteError("Council state updates require POSIX advisory locks")
    fd = os.open(output / "state.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise RouteError("Council state.lock must be a regular file")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX if blocking else fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            if blocking:
                raise
            yield False
        else:
            yield True
    finally:
        os.close(fd)


@dataclass
class PreparedCommand:
    argv: list[str]
    env: dict[str, str]
    cwd: Path
    metadata: dict = field(default_factory=dict)
    secrets: list[str] = field(default_factory=list, repr=False)
    stdin_format: str = "text"
    keep_raw_output: bool = True
    parse_response: Callable[[str, str, int], ParsedResponse] | None = None
    execution_guard: Callable[[], AbstractContextManager[int | None]] | None = None
    credential_expires_at: float | None = None


@dataclass
class ParsedResponse:
    text: str
    observed_models: list[str] = field(default_factory=list)
    tools: list[dict] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    commentary: list[str] = field(default_factory=list)


@dataclass
class ProcessResult:
    stdout: str
    stderr: str
    exit_code: int | None
    status: str
    duration_seconds: float
    cleanup_error: str | None = None


@dataclass
class CapturedProcess:
    stdout: bytes
    stderr: bytes
    exit_code: int | None
    status: str
    duration_seconds: float
    cleanup_error: str | None


def write_private(path: Path, text: str) -> None:
    data = text.encode("utf-8")
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            os.fchmod(stream.fileno(), 0o600)
            stream.write(data)
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def resolve_command(command: list[str], *, node_launcher: bool = False) -> list[str]:
    if not isinstance(command, list) or not command or not all(
        isinstance(x, str) and x and "\x00" not in x for x in command
    ):
        raise RouteError("command must be a nonempty argv array, never a shell string")
    found = shutil.which(os.path.expanduser(command[0]))
    if not found:
        raise RouteError(f"Executable not found: {command[0]}")
    # Preserve symlinks: npm/Bun launchers can rely on their installed basename.
    argv = [os.path.abspath(found), *command[1:]]
    if node_launcher:
        launcher = Path(argv[0])
        if launcher.is_file():
            with launcher.open("rb") as stream:
                shebang = stream.readline(128).rstrip().split()
            if shebang in ([b"#!/usr/bin/env", b"node"], [b"#!", b"/usr/bin/env", b"node"]):
                node = shutil.which("node")
                if not node:
                    raise RouteError("Cannot find Node.js for the CLI launcher")
                argv.insert(0, os.path.abspath(node))
    return argv


def clean_environment(state: Path, command: list[str] | None = None) -> dict[str, str]:
    """Do not inherit provider keys, proxy endpoints, agent config or startup hooks."""
    env = {"LANG": "en_US.UTF-8", "LC_ALL": "en_US.UTF-8", "NO_COLOR": "1", "CI": "1"}
    directories = {
        "HOME": "home", "XDG_CONFIG_HOME": "config", "XDG_DATA_HOME": "data",
        "XDG_CACHE_HOME": "cache", "XDG_STATE_HOME": "state", "TMPDIR": "tmp",
    }
    for name, subdir in directories.items():
        path = state / subdir
        path.mkdir(parents=True, exist_ok=True, mode=0o700)
        env[name] = str(path)
    prefixes = ["/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin", "/usr/sbin", "/sbin"]
    if command:
        prefixes.insert(0, str(Path(command[0]).parent))
    env["PATH"] = os.pathsep.join(dict.fromkeys(prefixes))
    return env


def _signal_group(pid: int) -> str | None:
    try:
        os.killpg(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    except OSError as exc:
        return f"Cannot signal the process group ({type(exc).__name__})"
    return None


def _reap_leader(proc: subprocess.Popen, timeout: float) -> bool:
    try:
        proc.wait(timeout=timeout)
    except (subprocess.TimeoutExpired, OSError):
        return False
    return True


def _cleanup_process(proc: subprocess.Popen) -> str | None:
    group_error = _signal_group(proc.pid)
    if group_error:
        # macOS can report EPERM while an exited group leader is still a zombie.
        # Reap it, then signal again in case the group still has live children.
        _reap_leader(proc, 0.1)
        group_error = _signal_group(proc.pid)
    reaped = _reap_leader(proc, 0.2)
    if not reaped:
        try:
            proc.kill()
        except OSError:
            pass
        reaped = _reap_leader(proc, 0.3)
    if group_error and reaped:
        group_error = _signal_group(proc.pid)
    errors = [error for error in (group_error, None if reaped else "Cannot reap the process leader") if error]
    return ". ".join(errors) or None


def run_process(
    argv: list[str], *, cwd: Path, env: dict[str, str], prompt: str = "",
    timeout: float = DEFAULT_TIMEOUT_SECONDS, max_output_bytes: int = 4 * 1024 * 1024,
    cancel_event=None, stdin_format: str = "text", pass_fds: tuple[int, ...] = (), time_budget=None,
) -> ProcessResult:
    if stdin_format == "antigravity_ndjson":
        prompt = json.dumps({"event": "user", "message": {"content": prompt}}, ensure_ascii=False) + "\n"
    elif stdin_format != "text":
        raise RouteError("Unsupported subprocess input format")
    capture = capture_process(
        argv, cwd=cwd, env=env, input_bytes=prompt.encode("utf-8"),
        timeout=timeout, max_output_bytes=max_output_bytes, cancel_event=cancel_event, pass_fds=pass_fds, time_budget=time_budget,
    )
    return ProcessResult(
        capture.stdout.decode("utf-8", "replace"), capture.stderr.decode("utf-8", "replace"),
        capture.exit_code, capture.status, capture.duration_seconds, capture.cleanup_error,
    )


def capture_process(
    argv: list[str], *, cwd: Path, env: dict[str, str], input_bytes: bytes | None = None,
    timeout: float, max_output_bytes: int, cancel_event=None, pass_fds: tuple[int, ...] = (), time_budget=None,
) -> CapturedProcess:
    """Collect binary output from both pipes. Limit time and total output."""
    started = time.monotonic()
    deadline = started + timeout
    if cancel_event is not None and cancel_event.is_set():
        return CapturedProcess(b"", b"", None, "interrupted", 0.0, None)
    proc = subprocess.Popen(
        argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL if input_bytes is None else subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, start_new_session=True, shell=False, pass_fds=pass_fds,
    )
    output = {"stdout": bytearray(), "stderr": bytearray()}
    pending = memoryview(input_bytes or b"")
    available = max(0, max_output_bytes)
    status = "ok"
    try:
        with selectors.DefaultSelector() as selector:
            for stream, name in ((proc.stdout, "stdout"), (proc.stderr, "stderr")):
                os.set_blocking(stream.fileno(), False)
                selector.register(stream, selectors.EVENT_READ, name)
            if pending:
                os.set_blocking(proc.stdin.fileno(), False)
                selector.register(proc.stdin, selectors.EVENT_WRITE, "stdin")
            elif proc.stdin is not None:
                proc.stdin.close()
            while selector.get_map():
                if cancel_event is not None and cancel_event.is_set():
                    status = "interrupted"
                    break
                remaining = time_budget.remaining() if time_budget is not None else deadline - time.monotonic()
                if remaining <= 0:
                    status = "timeout"
                    break
                for key, _ in selector.select(min(0.1, remaining)):
                    if key.data == "stdin":
                        try:
                            size = os.write(key.fd, pending[:65536])
                            pending = pending[size:]
                        except BrokenPipeError:
                            pending = memoryview(b"")
                        if not pending:
                            selector.unregister(key.fileobj)
                            key.fileobj.close()
                    else:
                        chunk = os.read(key.fd, min(65536, available + 1))
                        if not chunk:
                            selector.unregister(key.fileobj)
                            key.fileobj.close()
                            continue
                        output[key.data].extend(chunk[:available])
                        if len(chunk) > available:
                            status = "output_limit"
                            break
                        available -= len(chunk)
                if status != "ok":
                    break
            if status == "ok":
                while proc.poll() is None:
                    if cancel_event is not None and cancel_event.is_set():
                        status = "interrupted"
                        break
                    remaining = time_budget.remaining() if time_budget is not None else deadline - time.monotonic()
                    if remaining <= 0:
                        status = "timeout"
                        break
                    try:
                        proc.wait(timeout=min(0.1, remaining))
                    except subprocess.TimeoutExpired:
                        continue
                if status == "ok" and proc.returncode:
                    status = "process_error"
    finally:
        try:
            cleanup_error = _cleanup_process(proc)
        finally:
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream is not None and not stream.closed:
                    stream.close()
    if status == "ok" and cleanup_error:
        status = "cleanup_error"
    return CapturedProcess(
        bytes(output["stdout"]), bytes(output["stderr"]), proc.returncode, status,
        round(time.monotonic() - started, 6), cleanup_error,
    )


def verify_version(command: list[str], expected: str, cwd: Path, env: dict[str, str], *, cancel_event=None) -> str:
    if not re.fullmatch(r"\d+\.\d+\.\d+", expected):
        raise RouteError("An exact audited CLI version is required")
    options = {"cancel_event": cancel_event} if cancel_event is not None else {}
    result = run_process([*command, "--version"], cwd=cwd, env=env, timeout=15, max_output_bytes=16384, **options)
    if result.status == "interrupted":
        raise CollectionCancelled
    versions = re.findall(r"(?<![\w.])v?(\d+\.\d+\.\d+)(?![\w.+-])", result.stdout.strip())
    if result.status != "ok" or versions != [expected]:
        raise RouteError(f"CLI version contract mismatch; required {expected}; no provider call made")
    return expected


def redact(value, secrets: list[str]):
    """Redact known credential values, including keys echoed by a failed CLI."""
    if isinstance(value, str):
        for secret in sorted(set(secrets), key=len, reverse=True):
            if secret:
                value = value.replace(secret, "[REDACTED]")
        return value
    if isinstance(value, list):
        return [redact(x, secrets) for x in value]
    if isinstance(value, dict):
        return {k: redact(v, secrets) for k, v in value.items()}
    return value

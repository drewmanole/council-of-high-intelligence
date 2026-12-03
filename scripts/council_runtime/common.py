"""Shared adapter contracts and bounded subprocess execution."""

from __future__ import annotations

import os
import re
import selectors
import shutil
import signal
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path


class RouteError(Exception):
    """An explicit route cannot be used safely; never select a replacement."""


@dataclass
class PreparedCommand:
    argv: list[str]
    env: dict[str, str]
    cwd: Path
    metadata: dict = field(default_factory=dict)
    secrets: list[str] = field(default_factory=list, repr=False)


@dataclass
class ParsedResponse:
    text: str
    observed_models: list[str] = field(default_factory=list)
    tools: list[dict] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


@dataclass
class ProcessResult:
    stdout: str
    stderr: str
    exit_code: int | None
    status: str
    duration_seconds: float


def write_private(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        stream.write(text)
    path.chmod(0o600)


def resolve_command(command: list[str]) -> list[str]:
    if not isinstance(command, list) or not command or not all(
        isinstance(x, str) and x and "\x00" not in x for x in command
    ):
        raise RouteError("command must be a nonempty argv array, never a shell string")
    found = shutil.which(os.path.expanduser(command[0]))
    if not found:
        raise RouteError(f"Executable not found: {command[0]}")
    # Preserve symlinks: npm/Bun launchers can rely on their installed basename.
    return [os.path.abspath(found), *command[1:]]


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


def _kill_group(proc: subprocess.Popen) -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def run_process(
    argv: list[str], *, cwd: Path, env: dict[str, str], prompt: str = "",
    timeout: float = 240, max_output_bytes: int = 4 * 1024 * 1024,
) -> ProcessResult:
    """Bound wall time/output, close stdin, and reap the whole process group.

    Streaming stdout AND stderr avoids pipe deadlocks. No shell is ever used.
    Killing the process group also covers a child holding a pipe after its parent
    exits. A timeout never leads to a new request or to a different provider.
    """
    started = time.monotonic()
    proc = subprocess.Popen(
        argv, cwd=cwd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, start_new_session=True, shell=False,
    )
    output = {"stdout": bytearray(), "stderr": bytearray()}
    pending = memoryview(prompt.encode("utf-8"))
    status = "ok"
    with selectors.DefaultSelector() as selector:
        for stream, name in ((proc.stdout, "stdout"), (proc.stderr, "stderr")):
            os.set_blocking(stream.fileno(), False)
            selector.register(stream, selectors.EVENT_READ, name)
        if pending:
            os.set_blocking(proc.stdin.fileno(), False)
            selector.register(proc.stdin, selectors.EVENT_WRITE, "stdin")
        else:
            proc.stdin.close()
        try:
            while selector.get_map():
                remaining = timeout - (time.monotonic() - started)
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
                        chunk = os.read(key.fd, 65536)
                        if not chunk:
                            selector.unregister(key.fileobj)
                            key.fileobj.close()
                            continue
                        current = sum(len(b) for b in output.values())
                        available = max(0, max_output_bytes - current)
                        output[key.data].extend(chunk[:available])
                        if len(chunk) > available:
                            status = "output_limit"
                            break
                if status != "ok":
                    break
            if status == "ok":
                try:
                    proc.wait(timeout=max(0.001, timeout - (time.monotonic() - started)))
                except subprocess.TimeoutExpired:
                    status = "timeout"
        finally:
            # A CLI must not leave background processes after a request completes.
            _kill_group(proc)
            proc.wait()
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if not stream.closed:
                    stream.close()
    if status == "ok" and proc.returncode:
        status = "process_error"
    return ProcessResult(
        output["stdout"].decode("utf-8", "replace"),
        output["stderr"].decode("utf-8", "replace"), proc.returncode, status,
        round(time.monotonic() - started, 6),
    )


def verify_version(command: list[str], expected: str, cwd: Path, env: dict[str, str]) -> str:
    if not re.fullmatch(r"\d+\.\d+\.\d+", expected):
        raise RouteError("An exact audited CLI version is required")
    result = run_process([*command, "--version"], cwd=cwd, env=env, timeout=15, max_output_bytes=16384)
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

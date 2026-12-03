"""Durable local collection jobs. A worker lock, not a chat turn, owns the run."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

try:
    import fcntl
except ImportError:
    fcntl = None

from .common import RouteError, write_private
from .config import load_config
from .context import digest
from .runner import interrupt_result, run_council, utc_now


# Keep child handles until they can be reaped when used as a Python library.
_CHILDREN: list[subprocess.Popen] = []
_ACTIVE = {"starting", "running"}


def collection_exit_code(result: dict) -> int:
    return 0 if result["status"] == "complete" else (3 if result["status"] == "failed" else 2)


def _read_json(path: Path) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeError):
        raise RouteError(f"Cannot read {path.name}; inspect the saved run directory") from None
    if not isinstance(value, dict):
        raise RouteError(f"Invalid {path.name}; expected a JSON object")
    return value


def _write_job(output: Path, job: dict) -> None:
    job["updated_at"] = utc_now()
    write_private(output / "job.json", json.dumps(job, indent=2) + "\n")


def _terminal(result: dict | None) -> bool:
    return result is not None and result.get("pipeline_status") not in (None, "collecting")


def _lock_file(output: Path) -> int:
    if fcntl is None or os.name != "posix":
        raise RouteError("Detached Council jobs require POSIX process sessions and advisory file locks")
    return os.open(output / "worker.lock", os.O_RDWR | os.O_NOFOLLOW)


def _worker_environment(config: dict, source_env: dict[str, str]) -> dict[str, str]:
    # Do not persist this mapping. Only selected credential variables enter it.
    names = {"HOME", "PATH", "LANG", "LC_ALL", "TMPDIR"}
    for participant in config["participants"]:
        names.update(participant["auth"][name] for name in ("env", "project_env")
                     if name in participant["auth"])
    return {name: source_env[name] for name in names if name in source_env}


def start_job(config: dict, *, question: str, mode: str, repo: Path | None,
              materials: list[Path], diff_ref: str | None, include: list[str],
              output: Path, source_env: dict[str, str] | None = None,
              startup_timeout: float = 5.0) -> dict:
    """Return after a bounded worker acknowledgement. Never wait for providers."""
    if fcntl is None or os.name != "posix":
        raise RouteError("Detached Council jobs require POSIX process sessions and advisory file locks")
    if not question.strip():
        raise RouteError("The question must not be empty")
    if mode == "review" and repo is None:
        raise RouteError("Review mode requires --repo")
    if startup_timeout <= 0 or startup_timeout > 30:
        raise RouteError("The startup timeout must be between 0 and 30 seconds")
    output = output.resolve()
    output.mkdir(parents=True, exist_ok=False, mode=0o700)
    run_id = uuid.uuid4().hex
    config_text = json.dumps(config, ensure_ascii=False, indent=2) + "\n"
    write_private(output / "config.json", config_text)
    request = {"schema_version": 1, "run_id": run_id, "config_sha256": digest(config_text),
               "question": question, "mode": mode, "repo": str(repo.resolve()) if repo else None,
               "materials": [str(path.resolve()) for path in materials], "diff_ref": diff_ref,
               "include": include}
    request_text = json.dumps(request, ensure_ascii=False, indent=2) + "\n"
    write_private(output / "launch.json", request_text)
    job = {"schema_version": 1, "run_id": run_id, "job_status": "starting", "pid": None,
           "started_at": utc_now(), "launch_acknowledged": False, "exit_code": None}
    fd = os.open(output / "worker.lock", os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)
    proc = None
    try:
        # Pass the same locked open-file description to the child. There is no
        # interval in which status can mistake a new worker for a dead one.
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        _write_job(output, job)
        argv = [sys.executable, str(Path(__file__).resolve().parents[1] / "council.py"),
                "_worker", "--run-dir", str(output), "--lock-fd", str(fd),
                "--launch-sha256", digest(request_text)]
        environment = _worker_environment(config, dict(os.environ if source_env is None else source_env))
        proc = subprocess.Popen(
            # Preserve relative executable resolution from the foreground route.
            # Providers still run only in their separate disposable workspaces.
            argv, cwd=Path.cwd(), env=environment, stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            shell=False, close_fds=True, pass_fds=(fd,), start_new_session=True,
        )
        _CHILDREN.append(proc)
    except (OSError, ValueError) as exc:
        job.update(job_status="failed", exit_code=1,
                   error=f"Cannot start the collection worker ({type(exc).__name__}).")
        _write_job(output, job)
    finally:
        os.close(fd)
    deadline = time.monotonic() + startup_timeout
    while proc is not None and time.monotonic() < deadline:
        job = _read_json(output / "job.json")
        if job.get("launch_acknowledged") or proc.poll() is not None:
            break
        time.sleep(0.02)
    receipt = read_status(output)
    receipt["start_exit_code"] = (0 if receipt["launch_acknowledged"] else
                                  1 if receipt["job_status"] in {"failed", "interrupted"} else 2)
    return receipt


def run_worker(output: Path, lock_fd: int, launch_sha256: str) -> int:
    """Run once under the inherited lock. No credential values are written."""
    if fcntl is None or os.name != "posix":
        return 1
    try:
        held = os.fstat(lock_fd)
        expected = (output / "worker.lock").stat(follow_symlinks=False)
        if (held.st_dev, held.st_ino) != (expected.st_dev, expected.st_ino):
            raise RouteError("The worker lock does not belong to this run")
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except (OSError, RouteError):
        return 1
    job = _read_json(output / "job.json")
    cancelled = threading.Event()
    old_handlers = {}
    for signum in (signal.SIGTERM, signal.SIGINT):
        old_handlers[signum] = signal.signal(signum, lambda _number, _frame: cancelled.set())
    try:
        text = (output / "launch.json").read_text(encoding="utf-8")
        if digest(text) != launch_sha256:
            raise RouteError("The saved launch request changed before startup")
        request = json.loads(text)
        if request.get("schema_version") != 1 or request.get("run_id") != job.get("run_id"):
            raise RouteError("The launch request does not match this job")
        config_path = output / "config.json"
        if digest(config_path.read_bytes()) != request["config_sha256"]:
            raise RouteError("The selected configuration changed before startup")
        config = load_config(config_path)
        if digest(json.dumps(config, ensure_ascii=False, indent=2) + "\n") != request["config_sha256"]:
            raise RouteError("The loaded configuration does not match the selected routes")
        job.update(job_status="running", pid=os.getpid(), launch_acknowledged=True)
        _write_job(output, job)
        result = run_council(
            config, question=request["question"], mode=request["mode"],
            repo=Path(request["repo"]) if request["repo"] else None,
            materials=[Path(path) for path in request["materials"]], diff_ref=request["diff_ref"],
            include=request["include"], output=output, reserved_output=True, cancel_event=cancelled,
        )
        code = collection_exit_code(result)
        job.update(job_status="interrupted" if result["status"] == "interrupted" else "finished",
                   exit_code=code, finished_at=utc_now())
        _write_job(output, job)
        return code
    except BaseException as exc:
        # Exception strings and raw stderr can contain credential material.
        job.update(job_status="interrupted" if (output / "run.json").exists() else "failed",
                   exit_code=1, finished_at=utc_now(),
                   error=f"The worker stopped before completion ({type(exc).__name__}).")
        _write_job(output, job)
        return 1
    finally:
        for signum, handler in old_handlers.items():
            signal.signal(signum, handler)
        os.close(lock_fd)


def read_status(output: Path) -> dict:
    """Inspect a saved run. Recover abandoned checkpoints without provider calls."""
    for child in list(_CHILDREN):
        if child.poll() is not None:
            _CHILDREN.remove(child)
    output = output.resolve()
    job_path, result_path = output / "job.json", output / "run.json"
    result = _read_json(result_path) if result_path.exists() else None
    if not job_path.exists():
        if result is None:
            raise RouteError("No saved Council run exists at this path")
        job = {"job_status": "untracked", "launch_acknowledged": False}
        alive = None
    else:
        fd = _lock_file(output)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                alive = False
            except BlockingIOError:
                alive = True
            job = _read_json(job_path)
            result = _read_json(result_path) if result_path.exists() else None
            if not alive and job["job_status"] in _ACTIVE:
                if _terminal(result):
                    job.update(job_status="interrupted" if result["status"] == "interrupted" else "finished",
                               exit_code=collection_exit_code(result), finished_at=utc_now())
                else:
                    reason = "The collection worker stopped. Saved evidence is incomplete. No requests were retried."
                    if result is not None:
                        result = interrupt_result(output, result, reason)
                    job.update(job_status="interrupted", exit_code=2, finished_at=utc_now(), error=reason)
                _write_job(output, job)
        finally:
            os.close(fd)
    return {"run_dir": str(output), "run_id": job.get("run_id"), "job_status": job["job_status"],
            "launch_acknowledged": job.get("launch_acknowledged", False), "worker_alive": alive,
            "status": result["status"] if result else job["job_status"],
            "pipeline_status": result.get("pipeline_status", "collecting") if result else "initializing",
            "chairman": result["chairman"]["status"] if result else "pending",
            "counts": result.get("counts") if result else None, "phase": result.get("phase") if result else None,
            "exit_code": job.get("exit_code"), "error": job.get("error"),
            "artifacts": {name: str(output / name) for name in
                          ("run.json", "report.md", "initial-context.txt", "chairman.md", "final.md", "verification.json")
                          if (output / name).is_file()}}


def read_results(output: Path) -> dict:
    read_status(output)
    if not (output / "run.json").exists():
        raise RouteError("No collection evidence has been saved yet; inspect status for this run")
    return _read_json(output / "run.json")

"""Durable local collection jobs. A worker lock, not a chat turn, owns the run."""

from __future__ import annotations

import contextlib
import json
import os
import signal
import stat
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

from .common import RouteError, state_lock, write_private
from .config import load_config, validate_config
from .timeouts import auto_settings, resolved_participants, timeout_status
from .context import absolute_source, digest, repository_root, resolve_diff_ref
from .runner import interrupt_result, run_council, utc_now
from .event_journal import merge_event_journals


# Keep child handles until they can be reaped when used as a Python library.
_CHILDREN: list[subprocess.Popen] = []
_CHILDREN_LOCK = threading.Lock()
_ACTIVE = {"starting", "running"}
_TERMINAL = {"finished", "failed", "interrupted"}


def collection_exit_code(result: dict) -> int:
    return 0 if result["status"] == "complete" else (3 if result["status"] == "failed" else 2)


def _read_json(path: Path) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeError):
        raise RouteError(f"Cannot read {path.name}. Inspect the saved run directory.") from None
    if not isinstance(value, dict):
        raise RouteError(f"Invalid {path.name}. Expected a JSON object.")
    return value


def _read_job(output: Path) -> dict:
    job = _read_json(output / "job.json")
    status = job.get("job_status")
    if not isinstance(status, str) or status not in _ACTIVE | _TERMINAL:
        raise RouteError("Invalid job.json. Expected a valid job_status.")
    return job


def _read_checkpoint(output: Path) -> dict | None:
    path = output / "run.json"
    if not path.exists():
        return None
    result = _read_json(path)
    chairman = result.get("chairman")
    if (not isinstance(result.get("status"), str) or not isinstance(chairman, dict)
            or not isinstance(chairman.get("status"), str)
            or not isinstance(result.get("pipeline_status", "collecting"), str)):
        raise RouteError("Invalid run.json. Expected collection and chairman status fields.")
    return result


def _write_job(output: Path, job: dict) -> None:
    job["updated_at"] = utc_now()
    write_private(output / "job.json", json.dumps(job, indent=2) + "\n")


def _terminal(result: dict | None) -> bool:
    return result is not None and result.get("pipeline_status") not in (None, "collecting")


def _worker_alive(output: Path) -> bool | None:
    if fcntl is None or os.name != "posix":
        return None
    try:
        fd = os.open(output / "worker.lock", os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        return False
    except BlockingIOError:
        return True
    except OSError:
        return None
    finally:
        os.close(fd)


def _worker_environment(config: dict, source_env: dict[str, str]) -> dict[str, str]:
    # XDG_CONFIG_HOME is used by Git. Provider processes get a fresh environment.
    names = {"HOME", "PATH", "LANG", "LC_ALL", "TMPDIR", "XDG_CONFIG_HOME", "XDG_STATE_HOME"}
    for participant in config["participants"]:
        names.update(participant["auth"][name] for name in ("env", "project_env")
                     if name in participant["auth"])
    environment = {name: source_env[name] for name in names if name in source_env}
    if any(name.startswith(("LD_", "DYLD_")) for name in environment):
        raise RouteError("A selected credential variable controls the process loader.")
    return environment


def _request_inputs(question: str, mode: str, repo: Path | None,
                    materials: list[Path], diff_ref: str | None) -> tuple[str | None, list[str], str | None]:
    if not question.strip():
        raise RouteError("The question must not be empty")
    if mode not in {"review", "architecture"}:
        raise RouteError("Select review or architecture mode")
    if mode == "review" and repo is None:
        raise RouteError("Review mode requires --repo")
    for path in materials:
        if not path.is_file() or not os.access(path, os.R_OK):
            raise RouteError(f"Cannot read material file {path.name}. Select a readable regular file.")
    repo = repository_root(repo) if repo else None
    revision = resolve_diff_ref(repo, diff_ref) if diff_ref is not None else None
    return str(repo) if repo else None, [str(path.resolve()) for path in materials], revision


def _initialize(output: Path, config_text: str, request_text: str) -> int:
    """Create only the private files needed before the worker starts."""
    output.mkdir(parents=True, exist_ok=False, mode=0o700)
    try:
        write_private(output / "config.json", config_text)
        write_private(output / "launch.json", request_text)
        return os.open(output / "worker.lock", os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)
    except (OSError, ValueError):
        _discard_unlaunched(output)
        raise RouteError("Cannot initialize the private run directory. No worker was started.") from None


def _discard_unlaunched(output: Path) -> None:
    # The launcher owns this new directory. Remove only the files it prepared.
    for name in ("config.json", "launch.json", "worker.lock"):
        with contextlib.suppress(OSError):
            (output / name).unlink(missing_ok=True)
    with contextlib.suppress(OSError):
        output.rmdir()


def start_job(config: dict, *, question: str, mode: str, repo: Path | None,
              materials: list[Path], diff_ref: str | None, include: list[str],
              output: Path, source_env: dict[str, str] | None = None,
              startup_timeout: float = 5.0, source_paths: list[Path] | None = None, timeout_override=None,
              auto_override=None, max_extensions_override=None, session_overrides=None) -> dict:
    """Return after a bounded worker acknowledgement. Never wait for providers."""
    if fcntl is None or os.name != "posix":
        raise RouteError("Detached Council jobs require POSIX process sessions and advisory file locks")
    output = output.resolve()
    if output.exists():
        raise RouteError("The run directory already exists. Inspect its status or select a new directory.")
    if not 0 < startup_timeout <= 30:
        raise RouteError("The startup timeout must be between 0 and 30 seconds")
    config = validate_config(config)
    resolved_participants(config, timeout_override)
    auto_settings(config, timeout_override, auto_override, max_extensions_override)
    environment = _worker_environment(config, dict(os.environ if source_env is None else source_env))
    repo_path, material_paths, revision = _request_inputs(question, mode, repo, materials, diff_ref)
    run_id = uuid.uuid4().hex
    config_text = json.dumps(config, ensure_ascii=False, indent=2) + "\n"
    request = {"schema_version": 1, "run_id": run_id, "config_sha256": digest(config_text),
               "question": question, "mode": mode, "repo": repo_path, "materials": material_paths,
               "diff_ref": revision, "include": include, "timeout_override": timeout_override,
               "auto_override": auto_override, "max_extensions_override": max_extensions_override}
    if session_overrides is not None:
        request["session_overrides"] = session_overrides
    if source_paths:
        request["source_paths"] = [str(absolute_source(path)) for path in source_paths]
    request_text = json.dumps(request, ensure_ascii=False, indent=2) + "\n"
    job = {"schema_version": 1, "run_id": run_id, "job_status": "starting", "pid": None,
           "started_at": utc_now(), "launch_acknowledged": False, "exit_code": None}
    fd = _initialize(output, config_text, request_text)
    proc = None
    try:
        # The worker inherits the same exclusive lock, held before job.json appears.
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        _write_job(output, job)
    except (OSError, ValueError):
        os.close(fd)
        _discard_unlaunched(output)
        raise RouteError("Cannot save the initial job state. No worker was started.") from None
    try:
        argv = [sys.executable, "-E", "-s", str(Path(__file__).resolve().parents[1] / "council.py"),
                "_worker", "--run-dir", str(output), "--lock-fd", str(fd),
                "--launch-sha256", digest(request_text)]
        proc = subprocess.Popen(
            # Preserve relative executable resolution. Providers use separate workspaces.
            argv, cwd=Path.cwd(), env=environment, stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            shell=False, close_fds=True, pass_fds=(fd,), start_new_session=True,
        )
        with _CHILDREN_LOCK:
            _CHILDREN.append(proc)
    except (OSError, ValueError) as exc:
        job.update(job_status="failed", exit_code=1, finished_at=utc_now(),
                   error=f"Cannot start the collection worker ({type(exc).__name__}).")
        _write_job(output, job)
    finally:
        os.close(fd)
    deadline = time.monotonic() + startup_timeout
    while proc is not None and time.monotonic() < deadline:
        job = _read_job(output)
        if job.get("launch_acknowledged") or proc.poll() is not None:
            break
        time.sleep(0.02)
    receipt = read_status(output)
    if receipt["job_status"] in {"failed", "interrupted"}:
        receipt["start_exit_code"] = 1
    else:
        receipt["start_exit_code"] = 0 if receipt["launch_acknowledged"] else 2
    return receipt


def _cancellation_requested(output: Path, run_id: object) -> bool:
    if not isinstance(run_id, str) or not run_id:
        return False
    path = output / "cancel.json"
    if not path.exists():
        return False
    try:
        marker = _read_json(path)
    except RouteError:
        return False
    return marker.get("run_id") == run_id


class _JobCancellation:
    def __init__(self, output: Path, run_id: str):
        self.output = output
        self.run_id = run_id
        self.signal = threading.Event()

    def set(self) -> None:
        self.signal.set()

    def is_set(self) -> bool:
        if _cancellation_requested(self.output, self.run_id):
            self.signal.set()
        return self.signal.is_set()


def _record_terminal_job(output: Path, job: dict) -> None:
    # Keep the stop receipt consistent with the final worker state.
    with state_lock(output):
        _write_job(output, job)


def _finish_from_result(job: dict, result: dict) -> None:
    status = result["status"]
    if status == "failed" and result.get("phase") == "preparing_context":
        job.update(job_status="failed", exit_code=1, error=result.get("collection_error"))
    elif status == "interrupted":
        job.update(job_status="interrupted", exit_code=2, error=result.get("collection_error"))
    else:
        job.update(job_status="finished", exit_code=collection_exit_code(result))
    job["finished_at"] = utc_now()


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
        os.set_inheritable(lock_fd, False)
    except (OSError, RouteError):
        return 1
    job = None
    old_handlers = {}
    try:
        job = _read_job(output)
        run_id = job.get("run_id")
        if not isinstance(run_id, str) or not run_id:
            raise RouteError("Invalid job.json. Expected the worker run ID.")
        cancelled = _JobCancellation(output, run_id)
        for signum in (signal.SIGTERM, signal.SIGINT):
            old_handlers[signum] = signal.signal(signum, lambda _number, _frame: cancelled.set())
        request = _read_launch(output, launch_sha256, run_id)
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
            source_paths=[Path(path) for path in request.get("source_paths", [])],
            include=request["include"], output=output, reserved_output=True, cancel_event=cancelled,
            timeout_override=request.get("timeout_override"), run_id=run_id,
            auto_override=request.get("auto_override"),
            max_extensions_override=request.get("max_extensions_override"),
            session_overrides=request.get("session_overrides"),
        )
        _finish_from_result(job, result)
        _record_terminal_job(output, job)
    except BaseException as exc:
        if job is None:
            return 1
        try:
            result = _read_checkpoint(output)
        except RouteError:
            result = None
        if _terminal(result):
            _finish_from_result(job, result)
        else:
            # A raw exception or worker log can contain provider credentials.
            job.update(job_status="interrupted" if result else "failed", exit_code=1,
                       finished_at=utc_now(), error=f"The worker stopped before completion ({type(exc).__name__}).")
        _record_terminal_job(output, job)
    finally:
        for signum, handler in old_handlers.items():
            signal.signal(signum, handler)
        os.close(lock_fd)
    return job["exit_code"]


def _read_launch(output: Path, launch_sha256: str, run_id: str) -> dict:
    text = (output / "launch.json").read_text(encoding="utf-8")
    if digest(text) != launch_sha256:
        raise RouteError("The saved launch request changed before startup")
    request = json.loads(text)
    if request.get("schema_version") != 1 or request.get("run_id") != run_id:
        raise RouteError("The launch request does not match this job")
    return request


def _recover(output: Path, job: dict, result: dict | None) -> tuple[dict, dict | None]:
    if _terminal(result):
        _finish_from_result(job, result)
    else:
        reason = "The collection worker stopped. Saved evidence is incomplete. No requests were retried."
        if result is not None:
            try:
                result = interrupt_result(output, result, reason)
            except (KeyError, TypeError, ValueError, AttributeError):
                raise RouteError("Invalid run.json. Cannot recover the saved collection.") from None
        job.update(job_status="interrupted", exit_code=2, finished_at=utc_now(), error=reason)
    _write_job(output, job)
    return job, result


def _read_saved_run(output: Path) -> tuple[dict, dict | None, bool | None, str | None]:
    with _CHILDREN_LOCK:
        _CHILDREN[:] = [child for child in _CHILDREN if child.poll() is None]
    if not (output / "job.json").exists():
        result = _read_checkpoint(output)
        if result is None:
            raise RouteError("No saved Council run exists at this path")
        return {"job_status": "untracked", "launch_acknowledged": False}, result, None, None

    job = _read_job(output)
    alive = _worker_alive(output)
    if alive is None:
        return job, _read_checkpoint(output), None, "Cannot verify the worker lock. Saved status is shown."
    if alive or job["job_status"] in _TERMINAL:
        return job, _read_checkpoint(output), alive, None

    try:
        with state_lock(output, blocking=False) as acquired:
            job, result = _read_job(output), _read_checkpoint(output)
            if job["job_status"] in _TERMINAL:
                alive = _worker_alive(output)
                warning = "Cannot verify the worker lock. Saved status is shown." if alive is None else None
                return job, result, alive, warning
            if not acquired:
                return job, result, False, "Another reader is recovering this run."
            alive = _worker_alive(output)
            if alive is False:
                job, result = _recover(output, job, result)
                return job, result, False, None
            warning = "Cannot verify the worker lock. Saved status is shown." if alive is None else None
            return job, result, alive, warning
    except OSError:
        return (_read_job(output), _read_checkpoint(output), _worker_alive(output),
                "Cannot write recovery state. Saved status is shown.")


def _participant_progress(row: dict) -> dict:
    fields = ("participant_id", "stage", "status", "error", "error_code", "error_details",
              "tool_events", "source_reads", "compaction_events", "journal_issue", "journal_events",
              "review_error_code", "review_error_details", "review_processing", "effective_review_attempt",
              "prompt_bytes", "prompt_limit_bytes")
    progress = {key: row[key] for key in fields if key in row}
    if "delivery" in row:
        delivery_fields = ("method", "logical_prompt_bytes", "inline_prompt_bytes", "effective_inline_limit_bytes",
                           "effective_limits", "capabilities", "artifact_path")
        progress["delivery"] = {key: row["delivery"][key] for key in delivery_fields if key in row["delivery"]}
    if "review_attempts" in row:
        attempt_fields = ("attempt", "kind", "status", "attempts", "reserved_at", "started_at", "finished_at",
                          "error", "error_code", "review_error_code", "review_error_details", "request_outcome",
                          "prompt_bytes", "prompt_limit_bytes", "artifact_path")
        progress["review_attempts"] = [{key: attempt[key] for key in attempt_fields if key in attempt}
                                       for attempt in row["review_attempts"]]
    return progress


def read_status(output: Path) -> dict:
    """Inspect a saved run and recover abandoned checkpoints without provider calls."""
    output = output.resolve()
    job, result, alive, warning = _read_saved_run(output)
    if result is not None:
        result = merge_event_journals(output, result, active=alive is not False and job["job_status"] not in _TERMINAL)
    terminal_job = job["job_status"] in _TERMINAL
    chairman = result["chairman"]["status"] if result else ("unavailable" if terminal_job else "pending")
    artifact_names = ("run.json", "initial-context.txt", "chairman.md")
    final_names = ("final.md", "verification.json", "coverage.json", "fidelity.json")
    if chairman == "complete":
        artifact_names += ("report.md", *final_names)
    elif not any((output / name).is_file() for name in final_names):
        artifact_names += ("report.md",)
    timestamps = [value for value in (job.get("updated_at"), (result or {}).get("updated_at"),
                                     (result or {}).get("finished_at")) if isinstance(value, str)]
    input_issues = [
        {key: value for key, value in _participant_progress(record).items()
         if key in {"participant_id", "stage", "status", "error", "prompt_bytes", "prompt_limit_bytes", "delivery"}}
        for stage in ("stage1", "stage2")
        for record in (result or {}).get(stage, [])
        if record.get("status") in {"input_too_large", "input_unavailable", "input_incomplete"}
    ]
    return {"run_dir": str(output), "run_id": job.get("run_id"), "job_status": job["job_status"],
            "launch_acknowledged": job.get("launch_acknowledged", False), "worker_alive": alive,
            "status": result["status"] if result else job["job_status"],
            "pipeline_status": result.get("pipeline_status", "collecting") if result else
                (job["job_status"] if terminal_job else "initializing"),
            "chairman": chairman,
            "fidelity_status": ((result or {}).get("chairman", {}).get("fidelity") or {}).get("status", "not_recorded"),
            "counts": (result or {}).get("counts"), "phase": (result or {}).get("phase"),
            "timeouts": timeout_status(output),
            "input_issues": input_issues,
            "participant_progress": [
                _participant_progress(row)
                for stage in ("stage1", "stage2") for row in (result or {}).get(stage, [])
            ],
            "stage2_skip_reason": (result or {}).get("stage2_skip_reason"),
            "context_ready_at": (result or {}).get("context_ready_at"),
            "context_sha256": (result or {}).get("context_sha256"),
            "cancellation_requested": _cancellation_requested(output, job.get("run_id")),
            "updated_at": max(timestamps, default=None), "warning": warning,
            "exit_code": job.get("exit_code"), "error": job.get("error") or (result or {}).get("collection_error"),
            "artifacts": {name: str(output / name) for name in artifact_names
                          if (output / name).is_file()}}


def request_stop(output: Path) -> dict:
    """Record an idempotent cancellation request for this run, without signaling a PID."""
    output = output.resolve()
    status = read_status(output)
    if status["job_status"] == "untracked":
        raise RouteError("Only detached Council jobs can be stopped")
    if status["job_status"] in _TERMINAL:
        return status
    with state_lock(output):
        job = _read_job(output)
        if job["job_status"] in _ACTIVE and not _terminal(_read_checkpoint(output)):
            run_id = job.get("run_id")
            if not isinstance(run_id, str) or not run_id:
                raise RouteError("Invalid job.json. Cannot identify the run to stop.")
            if not _cancellation_requested(output, run_id):
                marker = {"run_id": run_id, "requested_at": utc_now()}
                write_private(output / "cancel.json", json.dumps(marker, indent=2) + "\n")
    return read_status(output)


def read_results(output: Path) -> dict:
    output = output.resolve()
    job, result, alive, _ = _read_saved_run(output)
    if result is None:
        raise RouteError("No collection evidence has been saved yet. Inspect status for this run.")
    return merge_event_journals(output, result, active=alive is not False and job["job_status"] not in _TERMINAL)

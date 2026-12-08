"""Per-request budgets and durable, serialized increases for one collection."""

from __future__ import annotations

import json
import math
import os
import stat
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

from .common import DEFAULT_TIMEOUT_SECONDS, RouteError, state_lock, write_private

MAX_TIMEOUT_SECONDS = 3600


def validate_timeout(value):
    if (isinstance(value, bool) or not isinstance(value, (int, float))
            or not 0.05 <= value <= MAX_TIMEOUT_SECONDS or not math.isfinite(value)):
        raise RouteError("timeout_seconds must be a finite number between 0.05 and 3600")
    return value


def resolve_timeout(config: dict, participant: dict, override=None) -> tuple[float, str]:
    if override is not None:
        return validate_timeout(override), "launch"
    if "timeout_seconds" in participant:
        return validate_timeout(participant["timeout_seconds"]), "participant"
    if "timeout_seconds" in config:
        return validate_timeout(config["timeout_seconds"]), "config"
    return DEFAULT_TIMEOUT_SECONDS, "default"


def resolved_participants(config: dict, override=None) -> list[dict]:
    return [dict(p, timeout_seconds=resolve_timeout(config, p, override)[0]) for p in config["participants"]]


def _read(output: Path) -> dict:
    try:
        with os.fdopen(os.open(output / "timeouts.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)) as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise ValueError
            data = json.load(stream)
        if (type(data["schema_version"]) is not int or data["schema_version"] != 1
                or not isinstance(data["run_id"], str) or not data["run_id"]
                or type(data["active"]) is not bool or type(data["revision"]) is not int
                or data["revision"] < 0 or not isinstance(data["participants"], dict)
                or not data["participants"] or not isinstance(data["requests"], dict)
                or not isinstance(data["history"], list)):
            raise ValueError
        for policy in data["participants"].values():
            validate_timeout(policy["timeout_seconds"])
            if policy["source"] not in {"default", "config", "participant", "launch", "runtime"}:
                raise ValueError
        for row in data["requests"].values():
            validate_timeout(row["timeout_seconds"])
            if (row["participant_id"] not in data["participants"]
                    or row["status"] not in {"running", "finished", "timeout", "interrupted"}
                    or row["stage"] not in (1, 2)):
                raise ValueError
            for field in ("started_at", "started_monotonic"):
                if type(row[field]) not in (int, float) or not math.isfinite(row[field]):
                    raise ValueError
        job_path = output / "job.json"
        if job_path.exists():
            job = json.loads(job_path.read_text(encoding="utf-8"))
            if data["run_id"] != job["run_id"]:
                raise ValueError
        return data
    except (OSError, ValueError, KeyError, TypeError, OverflowError):
        raise RouteError("Cannot read timeout state. This run may not support live increases.") from None


def _write(output: Path, data: dict) -> None:
    write_private(output / "timeouts.json", json.dumps(data, indent=2, allow_nan=False) + "\n")


def _owner_alive(output: Path) -> bool:
    import fcntl

    fd = os.open(output / "timeouts.lock", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise RouteError("Cannot verify the collection lock.")
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        return False
    finally:
        os.close(fd)


def timeout_status(output: Path) -> dict | None:
    if not (output / "timeouts.json").exists():
        return None
    data = _read(output)
    # Monotonic timestamps are used only while the original owner is alive.
    alive = _owner_alive(output)
    now = time.monotonic()
    for row in data["requests"].values():
        elapsed = (max(0, now - row["started_monotonic"]) if row["status"] == "running" and alive
                   else row.get("elapsed_seconds"))
        row["elapsed_seconds"] = elapsed
        row["remaining_seconds"] = max(0, row["timeout_seconds"] - elapsed) if elapsed is not None else None
        row.pop("started_monotonic", None)
        row.pop("credential_expires_at", None)
    data["active"] = data["active"] and alive
    data["owner_alive"] = alive
    return data


def extend_timeout(output: Path, *, timeout_seconds=None, add_seconds=None) -> dict:
    """Increase all policies once. Never launch or repeat a provider request."""
    if (timeout_seconds is None) == (add_seconds is None):
        raise RouteError("Select exactly one of --timeout-seconds and --add-seconds.")
    if timeout_seconds is not None:
        validate_timeout(timeout_seconds)
    elif (isinstance(add_seconds, bool) or not isinstance(add_seconds, (int, float))
          or not 0 < add_seconds <= MAX_TIMEOUT_SECONDS or not math.isfinite(add_seconds)):
        raise RouteError("add_seconds must be a positive finite number of at most 3600 seconds.")
    output = output.resolve()
    with state_lock(output):
        data = _read(output)
        if not _owner_alive(output) or not data["active"]:
            raise RouteError("The collection is not active. No limit was changed.")
        checkpoint = output / "run.json"
        if checkpoint.exists():
            saved_run = json.loads(checkpoint.read_text(encoding="utf-8"))
            if saved_run.get("pipeline_status") != "collecting":
                raise RouteError("The collection has finished. No limit was changed.")
        cancel_path = output / "cancel.json"
        if cancel_path.exists():
            marker = json.loads(cancel_path.read_text(encoding="utf-8"))
            if marker.get("run_id") == data["run_id"]:
                raise RouteError("Collection cancellation was requested. No limit was changed.")
        policies = data["participants"]
        values = {pid: validate_timeout(timeout_seconds if timeout_seconds is not None else
                                        row["timeout_seconds"] + add_seconds) for pid, row in policies.items()}
        if any(values[pid] < row["timeout_seconds"] for pid, row in policies.items()):
            raise RouteError("A live change cannot reduce any participant timeout.")
        for row in data["requests"].values():
            expiry = row.get("credential_expires_at")
            if (row["status"] == "running" and expiry is not None
                    and row["started_at"] + values[row["participant_id"]] + 60 >= expiry):
                raise RouteError("The new limit exceeds the checked Codex login lifetime. No limit was changed.")
        if any(values[pid] != row["timeout_seconds"] for pid, row in policies.items()):
            data["revision"] += 1
            data["history"].append({"id": uuid.uuid4().hex, "revision": data["revision"],
                                    "changed_at": time.time(), "operation": "set" if timeout_seconds is not None else "add",
                                    "value": timeout_seconds if timeout_seconds is not None else add_seconds,
                                    "previous": {pid: row["timeout_seconds"] for pid, row in policies.items()},
                                    "current": values})
            for pid, row in policies.items():
                row.update(timeout_seconds=values[pid], source="runtime")
            for row in data["requests"].values():
                if row["status"] == "running":
                    row.update(timeout_seconds=values[row["participant_id"]], source="runtime")
            _write(output, data)
        receipt = {"run_id": data["run_id"], "revision": data["revision"],
                   "participants": data["participants"]}
        saved = _read(output)
        if saved["run_id"] != receipt["run_id"] or saved["revision"] != receipt["revision"]:
            raise RouteError("Cannot confirm the timeout change. Inspect status before another increase.")
        return receipt


class TimeoutController:
    def __init__(self, output: Path, config: dict, override=None, run_id=None):
        self.output = output
        self.run_id = run_id or uuid.uuid4().hex
        self.config = config
        self.override = override

    def __enter__(self):
        import fcntl

        self.fd = os.open(self.output / "timeouts.lock", os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with state_lock(self.output):
                policies = {}
                for p in self.config["participants"]:
                    value, source = resolve_timeout(self.config, p, self.override)
                    policies[p["id"]] = {"timeout_seconds": value, "source": source}
                _write(self.output, {"schema_version": 1, "run_id": self.run_id, "active": True,
                                     "revision": 0, "participants": policies, "requests": {}, "history": []})
        except BaseException:
            os.close(self.fd)
            raise
        return self

    def __exit__(self, *_args):
        try:
            with state_lock(self.output):
                data = _read(self.output)
                data["active"] = False
                for row in data["requests"].values():
                    if row["status"] == "running":
                        row.update(status="interrupted", elapsed_seconds=time.monotonic() - row["started_monotonic"])
                _write(self.output, data)
        finally:
            os.close(self.fd)

    def selected(self, participant: dict) -> dict:
        data = _read(self.output)
        return dict(participant, timeout_seconds=data["participants"][participant["id"]]["timeout_seconds"])

    @contextmanager
    def request(self, participant_id: str, stage: int, credential_expires_at=None):
        key = uuid.uuid4().hex
        with state_lock(self.output):
            data = _read(self.output)
            policy = data["participants"][participant_id]
            now = time.time()
            if credential_expires_at is not None and now + policy["timeout_seconds"] + 60 >= credential_expires_at:
                raise RouteError("The selected Codex login cannot cover the current request limit.")
            data["requests"][key] = {"participant_id": participant_id, "stage": stage,
                                      "status": "running", "started_at": now, "started_monotonic": time.monotonic(),
                                      "credential_expires_at": credential_expires_at, **policy}
            _write(self.output, data)
        budget = RequestBudget(self.output, key)
        try:
            yield budget
        finally:
            with state_lock(self.output):
                data = _read(self.output)
                row = data["requests"][key]
                if row["status"] == "running":
                    row["status"] = "finished"
                row["elapsed_seconds"] = time.monotonic() - row["started_monotonic"]
                _write(self.output, data)


class RequestBudget:
    def __init__(self, output: Path, key: str):
        self.output, self.key = output, key

    def remaining(self) -> float:
        with state_lock(self.output):
            data = _read(self.output)
            row = data["requests"][self.key]
            if row["status"] != "running":
                return 0
            remaining = row["timeout_seconds"] - (time.monotonic() - row["started_monotonic"])
            if remaining <= 0:
                # Claim expiry under the same lock used by extend_timeout.
                row.update(status="timeout", elapsed_seconds=time.monotonic() - row["started_monotonic"])
                _write(self.output, data)
            return remaining

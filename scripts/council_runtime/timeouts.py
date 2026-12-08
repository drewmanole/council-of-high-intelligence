"""Per-request budgets and durable, serialized increases for one collection."""

from __future__ import annotations

import json
import math
import os
import stat
import sqlite3
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

from .common import DEFAULT_TIMEOUT_SECONDS, RouteError, state_lock, write_private
from .latency import LatencyHistory

MAX_TIMEOUT_SECONDS = 3600
AUTO_DEFAULTS = {"enabled": True, "max_extensions": 2,
                 "learn_from_history": True}


def auto_settings(config: dict, override=None, auto_override=None, max_extensions_override=None) -> dict:
    supplied = config.get("auto_timeout", {})
    if isinstance(supplied, dict) and {"grace_seconds", "max_seconds"} & supplied.keys():
        raise RouteError("Remove auto_timeout.grace_seconds and auto_timeout.max_seconds. "
                         "Use auto_timeout.max_extensions instead. Each extension adds half the round base.")
    if not isinstance(supplied, dict) or set(supplied) - AUTO_DEFAULTS.keys():
        raise RouteError("Unknown auto_timeout fields")
    settings = dict(AUTO_DEFAULTS, **supplied)
    for field in ("enabled", "learn_from_history"):
        if type(settings[field]) is not bool:
            raise RouteError(f"auto_timeout.{field} must be a boolean")
    if max_extensions_override is not None:
        settings["max_extensions"] = max_extensions_override
    if type(settings["max_extensions"]) is not int or settings["max_extensions"] < 0:
        raise RouteError("auto_timeout.max_extensions must be a nonnegative integer")
    if auto_override is not None and type(auto_override) is not bool:
        raise RouteError("The automatic timeout override must be a boolean")
    if override is not None and auto_override is True:
        raise RouteError("Select --auto-timeout or --timeout-seconds, not both.")
    if override is not None and max_extensions_override is not None:
        raise RouteError("Select --max-extensions or --timeout-seconds, not both.")
    if auto_override is not None:
        settings["enabled"] = auto_override
    settings["reason"] = "enabled" if settings["enabled"] else "disabled"
    values = {resolve_timeout(config, p, override)[0] for p in config["participants"]}
    if override is not None:
        settings.update(enabled=False, reason="launch_fixed")
    elif len(values) != 1:
        settings.update(enabled=False, reason="different_participant_limits")
    return settings


def reset_stage_base(plan: dict, base: float, settings: dict) -> None:
    """Set the frozen base and its derived extension limits before dispatch."""
    step = base / 2
    # Bound the multiplier before arithmetic, including very large user counts.
    count = min(settings["max_extensions"], math.ceil((MAX_TIMEOUT_SECONDS - base) / step))
    plan.update(base_seconds=base, budget_seconds=base, step_seconds=step,
                max_seconds=min(MAX_TIMEOUT_SECONDS, base + count * step), extensions_used=0)


def stage_plan(config: dict, participants: list[dict], stage: int, mode: str,
               settings: dict, history=None) -> dict:
    configured = max(p.get("timeout_seconds", DEFAULT_TIMEOUT_SECONDS) for p in participants)
    estimates = {}
    if settings["enabled"] and settings["learn_from_history"]:
        history = history if history is not None else LatencyHistory()
        for participant in participants:
            estimates[participant["id"]] = history.estimate(participant, mode=mode, stage=stage)
    learned = [row["estimate_seconds"] for row in estimates.values() if row["estimate_seconds"] is not None]
    base = (min(MAX_TIMEOUT_SECONDS, max([configured, *learned]))
            if settings["enabled"] else configured)
    plan = {"configured_seconds": configured,
            "threshold": max(2, math.ceil(2 * len(participants) / 3)),
            "participant_ids": [p["id"] for p in participants], "successful_participants": [],
            "estimates": estimates, "started_monotonic": None,
            "reason": settings["reason"]}
    reset_stage_base(plan, base, settings)
    return plan


def _cancelled(output: Path, data: dict) -> bool:
    path = output / "cancel.json"
    return path.exists() and json.loads(path.read_text(encoding="utf-8")).get("run_id") == data["run_id"]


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
        if (type(data["schema_version"]) is not int or data["schema_version"] not in (1, 2)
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
        if data["schema_version"] == 2:
            settings = data["automatic"]
            if (not isinstance(settings, dict) or not isinstance(data["stages"], dict)
                    or type(settings["enabled"]) is not bool
                    or type(settings["max_extensions"]) is not int or settings["max_extensions"] < 0
                    or type(settings["learn_from_history"]) is not bool):
                raise ValueError
            for plan in data["stages"].values():
                for field in ("configured_seconds", "base_seconds", "budget_seconds", "max_seconds"):
                    validate_timeout(plan[field])
                step = plan["step_seconds"]
                if (type(step) not in (int, float) or not math.isfinite(step) or step <= 0
                        or type(plan["extensions_used"]) is not int
                        or not 0 <= plan["extensions_used"] <= settings["max_extensions"]):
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
    for stage in data.get("stages", {}).values():
        stage.pop("started_monotonic", None)
        stage.pop("credential_expiries", None)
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
        current = {pid: row["timeout_seconds"] for pid, row in policies.items()}
        stages = data.get("stages", {})
        if stages and data.get("automatic", {}).get("enabled", False):
            stage = stages[max(stages, key=int)]
            for pid in stage["participant_ids"]:
                current[pid] = max(current[pid], stage["budget_seconds"])
        for row in data["requests"].values():
            if row["status"] == "running":
                current[row["participant_id"]] = max(current[row["participant_id"]], row["timeout_seconds"])
        values = {pid: validate_timeout(timeout_seconds if timeout_seconds is not None else
                                        current[pid] + add_seconds) for pid in policies}
        if any(values[pid] < value for pid, value in current.items()):
            raise RouteError("A live change cannot reduce any participant timeout.")
        for row in data["requests"].values():
            expiry = row.get("credential_expires_at")
            if (row["status"] == "running" and expiry is not None
                    and row["started_at"] + values[row["participant_id"]] + 60 >= expiry):
                raise RouteError("The new limit exceeds the checked Codex login lifetime. No limit was changed.")
        if (any(values[pid] != row["timeout_seconds"] for pid, row in policies.items())
                or data.get("automatic", {}).get("enabled", False)):
            data["revision"] += 1
            data["history"].append({"id": uuid.uuid4().hex, "revision": data["revision"],
                                    "changed_at": time.time(), "operation": "set" if timeout_seconds is not None else "add",
                                    "value": timeout_seconds if timeout_seconds is not None else add_seconds,
                                    "previous": current,
                                    "current": values})
            if "automatic" in data:
                data["automatic"].update(enabled=False, reason="runtime_fixed")
                if stages:
                    stage = stages[max(stages, key=int)]
                    stage.update(budget_seconds=max(values[pid] for pid in stage["participant_ids"]),
                                 reason="runtime_fixed")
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
    def __init__(self, output: Path, config: dict, override=None, run_id=None, *,
                 auto_override=None, max_extensions_override=None, mode="architecture", history=None, cancel_event=None):
        self.output = output
        self.run_id = run_id or uuid.uuid4().hex
        self.config = config
        self.override = override
        self.settings = auto_settings(config, override, auto_override, max_extensions_override)
        self.mode = mode
        self.history = history if history is not None else LatencyHistory()
        self.history_available = True
        self.cancel_event = cancel_event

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
                _write(self.output, {"schema_version": 2, "run_id": self.run_id, "active": True,
                                     "revision": 0, "participants": policies, "requests": {}, "history": [],
                                     "automatic": self.settings, "stages": {}, "warnings": []})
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

    def begin_stage(self, participants: list[dict], stage: int) -> None:
        data = _read(self.output)
        settings = dict(data["automatic"])
        selected = [self.selected(p) for p in participants]
        try:
            plan = stage_plan(self.config, selected, stage, self.mode, settings, self.history)
        except (OSError, sqlite3.Error, ValueError):
            self._history_failed()
            settings["learn_from_history"] = False
            plan = stage_plan(self.config, selected, stage, self.mode, settings)
        with state_lock(self.output):
            data = _read(self.output)
            # A manual increase can arrive while the history is read.
            if not data["automatic"]["enabled"]:
                selected = [dict(p, **data["participants"][p["id"]]) for p in participants]
                plan = stage_plan(self.config, selected, stage, self.mode, data["automatic"])
            data["stages"][str(stage)] = plan
            _write(self.output, data)

    def _history_failed(self) -> None:
        self.history_available = False
        with state_lock(self.output):
            data = _read(self.output)
            data["automatic"]["learn_from_history"] = False
            warning = "Latency history is unavailable. The configured base remains in use."
            if warning not in data["warnings"]:
                data["warnings"].append(warning)
            _write(self.output, data)

    def ready_stage(self, stage: int, prepared: list) -> None:
        """Keep a learned increase within the credentials checked before dispatch."""
        with state_lock(self.output):
            data = _read(self.output)
            plan = data["stages"][str(stage)]
            expiries = {record["participant_id"]: command.credential_expires_at
                        for record, command in prepared
                        if command is not None and command.credential_expires_at is not None}
            plan["credential_expiries"] = expiries
            plan["dispatchable_participants"] = [record["participant_id"] for record, command in prepared
                                                if command is not None]
            if (data["automatic"]["enabled"] and plan["base_seconds"] > plan["configured_seconds"]
                    and any(time.time() + plan["base_seconds"] + 60 >= expiry for expiry in expiries.values())):
                reset_stage_base(plan, plan["configured_seconds"], data["automatic"])
                plan["reason"] = "credential_lifetime"
            _write(self.output, data)

    def selected(self, participant: dict, stage=None, kind="initial") -> dict:
        data = _read(self.output)
        policy = self._policy(data, participant["id"], stage, kind)
        return dict(participant, timeout_seconds=policy["timeout_seconds"])

    @staticmethod
    def _policy(data: dict, participant_id: str, stage, kind: str) -> dict:
        policy = dict(data["participants"][participant_id])
        plan = data.get("stages", {}).get(str(stage))
        if plan and data["automatic"]["enabled"]:
            value = plan["budget_seconds"] if kind == "initial" else plan["base_seconds"]
            policy["timeout_seconds"] = max(policy["timeout_seconds"], value)
        return policy

    def complete(self, participant: dict, stage: int, budget, status: str) -> None:
        if budget is None:
            return
        with state_lock(self.output):
            data = _read(self.output)
            row = data["requests"][budget.key]
            cancelled = ((self.cancel_event is not None and self.cancel_event.is_set())
                         or _cancelled(self.output, data))
            plan = data.get("stages", {}).get(str(stage))
            if (not cancelled and status == "ok" and row["status"] == "finished" and plan
                    and participant["id"] not in plan["successful_participants"]):
                plan["successful_participants"].append(participant["id"])
            _write(self.output, data)
            observation = dict(row)
        if (not cancelled and self.history_available
                and (observation.get("outcome") == "timeout"
                     or (observation.get("outcome") == "completed" and status in {"ok", "invalid_review"}))):
            try:
                self.history.record(participant, mode=self.mode, stage=stage, kind=row["kind"],
                                    run_id=self.run_id, request_id=budget.key,
                                    duration_seconds=observation["duration_seconds"], outcome=observation["outcome"])
            except (OSError, sqlite3.Error, ValueError):
                self._history_failed()

    @contextmanager
    def request(self, participant_id: str, stage: int, credential_expires_at=None, *, kind="initial"):
        key = uuid.uuid4().hex
        with state_lock(self.output):
            data = _read(self.output)
            policy = self._policy(data, participant_id, stage, kind)
            now = time.time()
            if credential_expires_at is not None and now + policy["timeout_seconds"] + 60 >= credential_expires_at:
                raise RouteError("The selected Codex login cannot cover the current request limit.")
            data["requests"][key] = {"participant_id": participant_id, "stage": stage,
                                      "kind": kind,
                                      "status": "running", "started_at": now, "started_monotonic": time.monotonic(),
                                      "credential_expires_at": credential_expires_at, **policy}
            plan = data.get("stages", {}).get(str(stage))
            if plan and kind == "initial" and plan["started_monotonic"] is None:
                plan["started_monotonic"] = data["requests"][key]["started_monotonic"]
            _write(self.output, data)
        budget = RequestBudget(self.output, key, cancel_event=self.cancel_event)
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
    def __init__(self, output: Path, key: str, *, cancel_event=None):
        self.output, self.key = output, key
        self.cancel_event = cancel_event

    def _extend(self, data: dict, row: dict, now: float) -> None:
        """Grant at most one shared increase before this request claims expiry."""
        if (data["schema_version"] != 2 or row["kind"] != "initial" or not data["active"]
                or not data["automatic"]["enabled"]
                or (self.cancel_event is not None and self.cancel_event.is_set())
                or _cancelled(self.output, data)):
            return
        plan = data["stages"].get(str(row["stage"]))
        if not plan:
            return
        if len(plan["successful_participants"]) < plan["threshold"]:
            plan["reason"] = "insufficient_successes"
            return
        if plan["extensions_used"] >= data["automatic"]["max_extensions"]:
            plan["reason"] = "extensions_exhausted"
            return
        previous = plan["budget_seconds"]
        value = min(plan["max_seconds"], previous + plan["step_seconds"])
        if value <= previous:
            plan["reason"] = "system_limit"
            return
        if now - row["started_monotonic"] >= value:
            plan["reason"] = "extension_window_elapsed"
            return
        initial = {item["participant_id"]: item for item in data["requests"].values()
                   if item["stage"] == row["stage"] and item["kind"] == "initial"}
        running = [item for item in initial.values() if item["status"] == "running"]
        pending = set(plan.get("dispatchable_participants", plan["participant_ids"])) - initial.keys()
        expiries = dict(plan.get("credential_expiries", {}))
        expiries.update({item["participant_id"]: item["credential_expires_at"] for item in running
                         if item.get("credential_expires_at") is not None})
        active = pending | {item["participant_id"] for item in running}
        wall_now = time.time()
        if any((initial[pid]["started_at"] if pid in initial else wall_now) + value + 60 >= expiry
               for pid, expiry in expiries.items() if pid in active):
            plan["reason"] = "credential_lifetime"
            return
        plan.update(budget_seconds=value, extensions_used=plan["extensions_used"] + 1,
                    reason="quorum_extension")
        for item in running:
            item["timeout_seconds"] = value
        data["revision"] += 1
        data["history"].append({"id": uuid.uuid4().hex, "revision": data["revision"],
            "changed_at": wall_now, "operation": "auto_extension", "stage": row["stage"], "value": value,
            "extensions_used": plan["extensions_used"],
            "previous": {pid: previous for pid in plan["participant_ids"]},
            "current": {pid: value for pid in plan["participant_ids"]}})

    def record_process(self, process) -> None:
        with state_lock(self.output):
            data = _read(self.output)
            row = data["requests"][self.key]
            row["duration_seconds"] = process.duration_seconds
            row["outcome"] = {"ok": "completed", "timeout": "timeout"}.get(process.status)
            _write(self.output, data)

    def remaining(self) -> float:
        with state_lock(self.output):
            data = _read(self.output)
            row = data["requests"][self.key]
            if row["status"] != "running":
                return 0
            now = time.monotonic()
            remaining = row["timeout_seconds"] - (now - row["started_monotonic"])
            if remaining <= 0:
                self._extend(data, row, now)
                remaining = row["timeout_seconds"] - (now - row["started_monotonic"])
                # Claim expiry under the same lock used by extend_timeout.
                if remaining <= 0:
                    row.update(status="timeout", elapsed_seconds=now - row["started_monotonic"])
                _write(self.output, data)
            return remaining

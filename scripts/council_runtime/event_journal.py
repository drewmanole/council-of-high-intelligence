"""Private, bounded tool evidence that survives worker termination."""

from __future__ import annotations

import copy
import datetime
import json
import os
import re
import stat
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit


class JournalError(Exception):
    def __init__(self, code: str, details: dict | None = None):
        self.code = code
        self.details = details or {}
        super().__init__(code)


def _text(value, limit=512):
    if not isinstance(value, str) or len(value) > limit or any(ord(c) < 32 for c in value):
        raise ValueError("Invalid journal text.")
    value.encode("utf-8")
    return re.sub(r"(?i)(bearer\s+|(?:api[_-]?key|token|password|secret)\s*[=:]\s*)\S+", r"\1[redacted]", value)


def _scope(participant_id, stage):
    if not isinstance(participant_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", participant_id):
        raise ValueError("Invalid journal participant.")
    if type(stage) is not int or stage not in (1, 2):
        raise ValueError("Invalid journal stage.")


def _data(kind, data):
    if not isinstance(data, dict):
        raise ValueError("Invalid journal data.")
    if kind == "web":
        if set(data) - {"tool", "id", "status", "query", "action"} or data.get("tool") != "web_search":
            raise ValueError("Invalid web journal event.")
        result = {key: _text(data[key], 2048 if key == "query" else 128)
                  for key in ("tool", "id", "status", "query") if key in data}
        if result.get("status") not in {"completed", "failed"} or "id" not in result:
            raise ValueError("Invalid web journal status.")
        action = data.get("action")
        if action is not None:
            fields = {"search": {"type", "query", "queries"}, "openPage": {"type", "url"},
                      "findInPage": {"type", "url", "pattern"}, "other": {"type"}}
            if not isinstance(action, dict) or action.get("type") not in fields or set(action) - fields[action["type"]]:
                raise ValueError("Invalid web journal action.")
            safe = {}
            for key, value in action.items():
                if value is None:
                    safe[key] = None
                elif key == "queries":
                    if not isinstance(value, list) or len(value) > 32:
                        raise ValueError("Invalid web journal queries.")
                    safe[key] = [_text(item, 2048) for item in value]
                elif key == "url":
                    url = urlsplit(_text(value, 4096))
                    safe[key] = urlunsplit((url.scheme, url.hostname or "", url.path, "", ""))
                else:
                    safe[key] = _text(value, 2048)
            result["action"] = safe
        return result
    if kind == "read":
        if set(data) - {"source_id", "status", "start_line", "end_line"}:
            raise ValueError("Invalid read journal event.")
        result = {"source_id": _text(data.get("source_id"), 128), "status": _text(data.get("status"), 32)}
        if result["status"] not in {"completed", "failed", "denied"}:
            raise ValueError("Invalid read journal status.")
        for key in ("start_line", "end_line"):
            if key in data:
                if type(data[key]) is not int or not 1 <= data[key] <= 2**53:
                    raise ValueError("Invalid read journal range.")
                result[key] = data[key]
        if ("start_line" in result) != ("end_line" in result) or result.get("start_line", 1) > result.get("end_line", 1):
            raise ValueError("Invalid read journal range.")
        return result
    if kind == "compaction":
        if set(data) - {"id", "status", "method"} or data.get("status") not in {"started", "completed", "incomplete"}:
            raise ValueError("Invalid compaction journal event.")
        if data.get("method") not in {"item/started", "item/completed", "thread/compacted", "turn/completed"}:
            raise ValueError("Invalid compaction journal method.")
        return {key: _text(value, 128) for key, value in data.items()}
    if kind == "failure":
        if set(data) != {"error_code", "error_details"} or not isinstance(data["error_details"], dict):
            raise ValueError("Invalid failure journal event.")
        allowed = {"phase", "method", "item_type", "check", "tool"}
        if set(data["error_details"]) - allowed:
            raise ValueError("Invalid failure journal details.")
        details = {key: _text(value, 128) if isinstance(value, str) else value
                   for key, value in data["error_details"].items()}
        if any(type(value) not in (str, int, bool) and value is not None for value in details.values()):
            raise ValueError("Invalid failure journal detail type.")
        return {"error_code": _text(data["error_code"], 128), "error_details": details}
    raise ValueError("Invalid journal event kind.")


def _directory(path: Path, create=False):
    """Open each directory without following symbolic links."""
    if not path.is_absolute():
        raise OSError("Journal paths must be absolute.")
    fd = os.open("/", os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in path.parts[1:]:
            if part in (".", ".."):
                raise OSError("Invalid journal directory.")
            if create:
                try:
                    os.mkdir(part, mode=0o700, dir_fd=fd)
                except FileExistsError:
                    pass
            next_fd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = next_fd
        return fd
    except BaseException:
        os.close(fd)
        raise


def _file(path, flags, create=False):
    parent = _directory(path.parent, create)
    try:
        directory_info = os.fstat(parent)
        if directory_info.st_uid != os.getuid() or directory_info.st_mode & 0o077:
            raise OSError("The journal directory must be private.")
        fd = os.open(path.name, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=parent)
    finally:
        os.close(parent)
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        os.close(fd)
        raise OSError("The journal must be a private regular file.")
    return fd


class EventJournal:
    def __init__(self, path: Path, max_bytes: int, participant_id: str, stage: int):
        _scope(participant_id, stage)
        if type(max_bytes) is not int or max_bytes < 1:
            raise ValueError("Invalid journal size limit.")
        self.path, self.max_bytes = Path(path), max_bytes
        self.participant_id, self.stage, self.sequence = participant_id, stage, 0
        try:
            fd = _file(self.path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, True)
            info = os.fstat(fd)
            self.identity = (info.st_dev, info.st_ino)
            os.close(fd)
        except OSError:
            raise JournalError("journal_io_error", {"check": "create"}) from None

    def append(self, kind: str, data: dict) -> None:
        try:
            data = _data(kind, data)
            event = {"schema_version": 1, "sequence": self.sequence + 1,
                     "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                     "participant_id": self.participant_id, "stage": self.stage, "kind": kind, "data": data}
            payload = (json.dumps(event, ensure_ascii=False, allow_nan=False, separators=(",", ":")) + "\n").encode()
        except (ValueError, TypeError, UnicodeError):
            raise JournalError("journal_invalid_event", {"check": "schema"}) from None
        try:
            fd = _file(self.path, os.O_WRONLY | os.O_APPEND)
            try:
                info = os.fstat(fd)
                if (info.st_dev, info.st_ino) != self.identity:
                    raise OSError("The journal changed.")
                if info.st_size + len(payload) > self.max_bytes:
                    raise JournalError("journal_limit", {"check": "max_bytes"})
                view = memoryview(payload)
                while view:
                    written = os.write(fd, view)
                    if not written:
                        raise OSError("Cannot append journal evidence.")
                    view = view[written:]
                os.fsync(fd)
                self.sequence += 1
            finally:
                os.close(fd)
        except OSError:
            raise JournalError("journal_io_error", {"check": "append"}) from None


def _unique(pairs):
    data = {}
    for key, value in pairs:
        if key in data:
            raise ValueError("Duplicate journal field.")
        data[key] = value
    return data


def read_event_journal(path: Path, max_bytes: int, participant_id: str, stage: int,
                       *, allow_incomplete_tail: bool = True) -> tuple[list[dict], dict | None]:
    events = []
    try:
        _scope(participant_id, stage)
        if type(max_bytes) is not int or not 1 <= max_bytes <= 100_000_000:
            raise ValueError("Invalid journal size limit.")
        fd = _file(path, os.O_RDONLY)
        with os.fdopen(fd, "rb") as stream:
            payload = stream.read(max_bytes + 1)
        overflow = len(payload) > max_bytes
        payload = payload[:max_bytes]
        for line in payload.splitlines(keepends=True):
            if not line.endswith(b"\n"):
                if allow_incomplete_tail or overflow:
                    break
                return events, {"error_code": "journal_incomplete", "error_details": {"check": "incomplete_tail"}}
            event = json.loads(line, object_pairs_hook=_unique,
                               parse_constant=lambda value: (_ for _ in ()).throw(ValueError("Non-finite JSON.")))
            if (not isinstance(event, dict) or set(event) != {"schema_version", "sequence", "timestamp", "participant_id", "stage", "kind", "data"}
                    or type(event["schema_version"]) is not int or event["schema_version"] != 1
                    or type(event["sequence"]) is not int or event["sequence"] != len(events) + 1
                    or event["participant_id"] != participant_id or type(event["stage"]) is not int or event["stage"] != stage):
                raise ValueError("Invalid journal scope or sequence.")
            _text(event["timestamp"], 64)
            datetime.datetime.fromisoformat(event["timestamp"])
            event["data"] = _data(event["kind"], event["data"])
            events.append(event)
        return events, ({"error_code": "journal_limit", "error_details": {"check": "max_bytes"}} if overflow else None)
    except FileNotFoundError:
        return events, None
    except (OSError, ValueError, TypeError, UnicodeError, KeyError):
        return events, {"error_code": "journal_corrupt", "error_details": {"check": "read"}}


def _extend_unique(target, values):
    seen = {json.dumps(row, sort_keys=True) for row in target}
    for value in values:
        key = json.dumps(value, sort_keys=True)
        if key not in seen:
            target.append(value)
            seen.add(key)


def merge_event_journals(output: Path, result: dict, *, active: bool | None = None) -> dict:
    """Add saved evidence without changing answers, ballots, or counts."""
    if "event_journal_limit_bytes" not in result:
        return result
    merged = copy.deepcopy(result)
    if active is None:
        active = merged.get("collection_status") == "running"
    limit = merged["event_journal_limit_bytes"]
    if type(limit) is not int or not 1 <= limit <= 100_000_000:
        merged["journal_error"] = "Invalid event journal size limit."
        return merged
    participant_limits = merged.get("event_journal_participant_limits", {})
    if (not isinstance(participant_limits, dict)
            or any(not isinstance(pid, str) or type(value) is not int or not 1 <= value <= 100_000_000
                   for pid, value in participant_limits.items())):
        merged["journal_error"] = "Invalid participant event journal size limits."
        return merged
    # Resolve the trusted run root, including macOS /var and /tmp aliases.
    # Keep no-follow checks on every component below this root.
    output = Path(output).resolve()
    participants = merged.get("event_journal_participants", merged.get("configured_participants", []))
    if not isinstance(participants, list):
        merged["journal_error"] = "Invalid event journal participants."
        return merged
    known_other_routes = {row.get("participant_id") for stage in (1, 2)
                          for row in merged.get(f"stage{stage}", [])
                          if row.get("route", {}).get("type") not in (None, "codex_exec")}
    for stage in (1, 2):
        records = merged.setdefault(f"stage{stage}", [])
        by_id = {row["participant_id"]: row for row in records}
        for pid in participants:
            if pid in known_other_routes:
                continue
            try:
                _scope(pid, stage)
            except ValueError:
                continue
            events, issue = read_event_journal(output / "events" / f"stage-{stage}" / f"{pid}.jsonl",
                                               participant_limits.get(pid, limit), pid, stage,
                                               allow_incomplete_tail=active)
            if not events and not issue:
                continue
            if pid not in by_id:
                row = {"participant_id": pid, "stage": stage, "status": "running" if merged.get("collection_status") == "running" else "interrupted",
                       "model": "Not recorded", "route": {"type": "codex_exec"}, "text": "", "attempts": 1,
                       "evidence_only": True}
                records.append(row)
                by_id[pid] = row
            row = by_id[pid]
            # Final stdout and the journal contain the same completed web calls.
            # Apply the same sanitation before comparing the two sources.
            if "tool_events" in row:
                row["tool_events"] = [_data("web", tool) if tool.get("tool") == "web_search" else tool
                                      for tool in row["tool_events"]]
            for kind, field in (("web", "tool_events"), ("read", "source_reads"), ("compaction", "compaction_events")):
                values = [event["data"] for event in events if event["kind"] == kind]
                if values:
                    _extend_unique(row.setdefault(field, []), values)
            failures = [event["data"] for event in events if event["kind"] == "failure"]
            if failures and "error_code" not in row:
                row.update(failures[-1])
            if issue:
                row["journal_issue"] = issue
            row["journal_events"] = len(events)
    return merged

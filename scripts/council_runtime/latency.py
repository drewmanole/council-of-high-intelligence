"""Private request durations and percentile estimates with timeout observations."""

from __future__ import annotations

import hashlib
import json
import math
import os
from contextlib import closing
from pathlib import Path
import sqlite3
import stat
import time
from urllib.parse import urlsplit


MIN_SAMPLES = 30
WINDOW_SIZE = 200
MAX_AGE_SECONDS = 90 * 24 * 60 * 60
PERCENTILE = 0.95


def route_key(participant: dict, *, mode: str, stage: int, kind: str = "initial") -> str:
    """Hash execution properties. Do not retain prompts or authentication fields."""
    endpoint = participant.get("base_url")
    if endpoint:
        url = urlsplit(endpoint)
        port = url.port or (443 if url.scheme.lower() == "https" else 80)
        route = [url.scheme.lower(), (url.hostname or "").lower(), port, url.path.rstrip("/")]
    else:
        command = participant.get("command", [])
        route = list(command)
    provider = participant.get("provider") if participant.get("type") == "opencode" else None
    if provider is not None:
        url = urlsplit(provider["base_url"])
        endpoint = [url.scheme.lower(), (url.hostname or "").lower(),
                    url.port or (443 if url.scheme.lower() == "https" else 80),
                    url.path.rstrip("/"), url.query]
        descriptor = [provider["id"], provider["package"], endpoint]
        legacy = ["venice", "@opencode/ai/providers/venice",
                  ["https", "api.venice.ai", 443, "/api/v1", ""]]
        # An explicit description of the legacy route keeps its existing history.
        if descriptor != legacy:
            route = [route, descriptor]
    properties = [participant["type"], participant["model"], participant.get("reasoning_effort"),
                  route, mode, bool(participant.get("web_search", False)), stage, kind]
    return hashlib.sha256(json.dumps(properties, ensure_ascii=True, separators=(",", ":")).encode()).hexdigest()


def _percentile(observations: list[tuple[float, int]]) -> float | None:
    """Use the Kaplan-Meier product limit. A timeout supplies a lower bound."""
    at_risk = len(observations)
    survival = 1.0
    index = 0
    ordered = sorted(observations)
    while index < len(ordered):
        duration = ordered[index][0]
        completed = censored = 0
        while index < len(ordered) and ordered[index][0] == duration:
            if ordered[index][1]:
                completed += 1
            else:
                censored += 1
            index += 1
        # At equal times, completions occur before observations leave the sample.
        survival *= (at_risk - completed) / at_risk
        if 1.0 - survival >= PERCENTILE - 1e-12:
            return duration
        at_risk -= completed + censored
    return None


class LatencyHistory:
    def __init__(self, path: Path | None = None):
        root = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state")
        self.path = Path(path) if path is not None else root / "council" / "latency.sqlite3"

    def _check_file(self) -> None:
        metadata = self.path.lstat()
        if not stat.S_ISREG(metadata.st_mode):
            raise OSError("Latency history must be a regular file.")
        if metadata.st_mode & 0o077:
            raise OSError("Latency history must have private file permissions.")

    def estimate(self, participant: dict, *, mode: str, stage: int, kind: str = "initial") -> dict:
        """Read existing history. A missing database does not create a directory."""
        key = route_key(participant, mode=mode, stage=stage, kind=kind)
        try:
            self._check_file()
        except FileNotFoundError:
            return {"estimate_seconds": None, "samples": 0, "reason": "insufficient_history"}
        uri = self.path.absolute().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=2)) as connection:
            if connection.execute("PRAGMA user_version").fetchone()[0] != 1:
                raise sqlite3.DatabaseError("Unsupported latency history schema.")
            rows = connection.execute(
                "SELECT duration_seconds, completed FROM observations "
                "WHERE route_key = ? AND recorded_at >= ? "
                "ORDER BY recorded_at DESC, rowid DESC LIMIT ?",
                (key, time.time() - MAX_AGE_SECONDS, WINDOW_SIZE),
            ).fetchall()
        if any(type(duration) not in (int, float) or not math.isfinite(duration) or duration < 0
               or completed not in (0, 1) for duration, completed in rows):
            raise sqlite3.DatabaseError("Invalid latency observation.")
        if len(rows) < MIN_SAMPLES:
            return {"estimate_seconds": None, "samples": len(rows), "reason": "insufficient_history"}
        estimate = _percentile(rows)
        return {"estimate_seconds": estimate, "samples": len(rows),
                "reason": "ready" if estimate is not None else "percentile_unavailable"}

    def record(self, participant: dict, *, mode: str, stage: int, kind: str,
               run_id: str, request_id: str, duration_seconds: float, outcome: str) -> None:
        """Save one completed or timed-out request. Repeated saves have no effect."""
        if outcome not in {"completed", "timeout"}:
            raise ValueError("Latency outcome must be completed or timeout.")
        if (isinstance(duration_seconds, bool) or not isinstance(duration_seconds, (int, float))
                or not math.isfinite(duration_seconds) or duration_seconds < 0):
            raise ValueError("Latency duration must be a nonnegative finite number.")
        if not isinstance(run_id, str) or not run_id or not isinstance(request_id, str) or not request_id:
            raise ValueError("Latency observations require run and request identifiers.")
        key = route_key(participant, mode=mode, stage=stage, kind=kind)
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            descriptor = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
        except FileExistsError:
            pass
        else:
            os.close(descriptor)
        self._check_file()
        now = time.time()
        with closing(sqlite3.connect(self.path, timeout=2)) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            if version not in (0, 1):
                raise sqlite3.DatabaseError("Unsupported latency history schema.")
            connection.execute(
                "CREATE TABLE IF NOT EXISTS observations ("
                "run_id TEXT NOT NULL, request_id TEXT NOT NULL, route_key TEXT NOT NULL, "
                "recorded_at REAL NOT NULL, duration_seconds REAL NOT NULL CHECK (duration_seconds >= 0), "
                "completed INTEGER NOT NULL CHECK (completed IN (0, 1)), PRIMARY KEY (run_id, request_id))"
            )
            connection.execute("CREATE INDEX IF NOT EXISTS observations_route ON observations (route_key, recorded_at)")
            connection.execute("PRAGMA user_version = 1")
            connection.execute(
                "INSERT OR IGNORE INTO observations VALUES (?, ?, ?, ?, ?, ?)",
                (run_id, request_id, key, now, duration_seconds, int(outcome == "completed")),
            )
            connection.execute("DELETE FROM observations WHERE recorded_at < ?", (now - MAX_AGE_SECONDS,))
            connection.execute(
                "DELETE FROM observations WHERE route_key = ? AND rowid NOT IN "
                "(SELECT rowid FROM observations WHERE route_key = ? "
                "ORDER BY recorded_at DESC, rowid DESC LIMIT ?)",
                (key, key, WINDOW_SIZE),
            )

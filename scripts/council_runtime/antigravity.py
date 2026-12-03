"""Recognize the official agy contract and refuse unverified execution.

The current build has session settings and headless JSON output. It does not
yet provide an audited personal-account and zero-tool contract for Council.
No prompt, credential, or user configuration reaches this adapter's probes.
See docs/antigravity-contract.md for evidence and the remaining gates.
"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import stat
import tempfile
from pathlib import Path

from .common import RouteError, clean_environment, run_process, verify_version


VERSION = "1.5.23"
# Use the executable hashes from the verified Google updater archives.
PROBE_SHA256 = {
    ("Linux", "x86_64"): "df8abb2cbdec63537fef6ff2dc4b9cc5791b5de73630dfcc0e6c83339d18d6c9",
    ("Darwin", "arm64"): "11b89f933b5657a42eb487f3ba20ede6520441989d89776a4a30a41ceb4b7744",
}
REQUIRED_FLAGS = frozenset({"--settings", "--print", "--model", "--agent",
                            "--output-format", "--disable-slash-commands", "--print-timeout"})
CONTRACT_STATUS = "blocked_unverified_permissions_and_personal_auth"
PROBE_CANCELLED = "Antigravity probe was cancelled. No prompt or credential was sent."
BLOCKED_REASON = (
    "Antigravity 1.5.23 route unavailable: isolated personal Google subscription "
    "authentication, read-only review, and zero-tool anonymous evaluation are not "
    "verified. No prompt or credential was sent. See docs/antigravity-contract.md."
)


def validate(participant: dict) -> None:
    if participant.get("version") != VERSION:
        raise RouteError(f"Antigravity requires the inspected exact CLI version {VERSION}")
    command = participant.get("command")
    if not isinstance(command, list) or len(command) != 1 or not isinstance(command[0], str) \
            or not command[0] or any(ord(c) < 32 or ord(c) == 127 for c in command[0]):
        raise RouteError("Antigravity command must name one native agy executable without arguments")
    model = participant.get("model")
    if not isinstance(model, str) or not re.fullmatch(r"[a-z0-9][a-z0-9._-]{2,199}", model) \
            or model in {"auto", "default", "latest"} or "orchestrator" in model:
        raise RouteError("Antigravity requires an explicit single-model slug, not an automatic model or orchestrator")
    if participant.get("auth") != {"mode": "google_subscription"}:
        raise RouteError("Antigravity auth must be exactly mode=google_subscription; API keys, ADC, and auth fallback are disabled")


def _copy_verified_probe(source: Path, target: Path, *, cancel_event=None) -> str:
    system = platform.system(), platform.machine()
    expected = PROBE_SHA256.get(system)
    if expected is None:
        raise RouteError(f"No inspected Antigravity CLI build for {system[0]} {system[1]}. No executable was started")
    if cancel_event is not None and cancel_event.is_set():
        raise RouteError(PROBE_CANCELLED)

    # Run the verified copy so an update cannot replace the probed executable.
    try:
        digest = hashlib.sha256()
        size_limit = 512 * 1024 * 1024
        fd = os.open(source, os.O_RDONLY | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream, target.open("xb") as copy:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > size_limit:
                raise ValueError("The executable must be a regular file within the size limit")
            copied = 0
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                if cancel_event is not None and cancel_event.is_set():
                    raise RouteError(PROBE_CANCELLED)
                copied += len(chunk)
                if copied > size_limit:
                    raise ValueError("The executable exceeds the size limit")
                digest.update(chunk)
                copy.write(chunk)
            if digest.hexdigest() != expected:
                raise RouteError(f"Unrecognized Antigravity CLI build for {system[0]} {system[1]} {VERSION}. No executable was started")
            os.fchmod(copy.fileno(), 0o500)
    except (OSError, ValueError):
        raise RouteError("Cannot verify the selected Antigravity executable; no executable was started") from None
    return expected


def inspect_cli(participant: dict, state: Path, *, cancel_event=None) -> dict:
    """Run only version/help on the fingerprinted build, with empty state."""
    validate(participant)
    state.mkdir(parents=True, exist_ok=True, mode=0o700)
    options = {"cancel_event": cancel_event} if cancel_event is not None else {}
    with tempfile.TemporaryDirectory(prefix="agy-probe-", dir=state) as directory:
        probe = Path(directory)
        binary = probe / "agy"
        digest = _copy_verified_probe(Path(participant["command"][0]), binary, **options)
        workspace = probe / "workspace"
        workspace.mkdir(mode=0o700)
        command = [str(binary)]
        env = clean_environment(probe / "private", command)
        try:
            verify_version(command, VERSION, workspace, env, **options)
        except RouteError:
            if cancel_event is not None and cancel_event.is_set():
                raise RouteError(PROBE_CANCELLED) from None
            raise
        result = run_process([*command, "--help"], cwd=workspace, env=env,
                             timeout=15, max_output_bytes=32768, **options)
    if result.status == "interrupted":
        raise RouteError(PROBE_CANCELLED)
    if result.status != "ok":
        raise RouteError("Antigravity help contract check failed; no prompt or credential was sent")
    flags = set(re.findall(r"^\s+(--[a-z-]+)(?=\s|$)", result.stdout + "\n" + result.stderr, re.MULTILINE))
    if not REQUIRED_FLAGS <= flags:
        raise RouteError("Antigravity headless flag contract mismatch; no prompt or credential was sent")
    return {"version": VERSION, "binary_sha256": digest,
            "headless_flags": sorted(REQUIRED_FLAGS), "policy_contract": CONTRACT_STATUS,
            "provider_calls": 0, "credentials_supplied": False}


def prepare(participant: dict, stage: int, workspace: Path, state: Path,
            base_env: dict, source_env: dict, *, cancel_event=None):
    validate(participant)
    if stage not in (1, 2, 3):
        raise RouteError("Unknown council stage")
    # Do not consult source_env, the user's profile, keyring, or credentials.
    # Help/version evidence is useful, but cannot establish the missing gates.
    inspect_cli(participant, state, cancel_event=cancel_event)
    raise RouteError(BLOCKED_REASON)


def inspect_headless(stdout: str) -> dict:
    """Parse only safe diagnostic facts from the documented JSON envelope."""
    try:
        payload = json.loads(stdout)
    except (ValueError, TypeError):
        raise RouteError("Antigravity did not return a valid headless JSON envelope") from None
    statuses = {"SUCCESS", "ERROR", "CANCELED", "INTERRUPTED", "INVALID", "WAITING", "RUNNING"}
    if not isinstance(payload, dict) or not isinstance(payload.get("status"), str) \
            or payload["status"] not in statuses or not isinstance(payload.get("response"), str):
        raise RouteError("Antigravity headless status or response is invalid")
    # Provider messages and raw stderr can contain auth URLs and tokens.
    # Return no response, error message, account identifier, or conversation ID.
    return {"status": payload["status"], "has_response": bool(payload["response"].strip()),
            "has_error": bool(payload.get("error")), "has_denied_actions": bool(payload.get("denied_actions"))}


def parse(stdout: str, expected_model: str, stage: int):
    diagnostic = inspect_headless(stdout)
    if diagnostic["status"] != "SUCCESS" or diagnostic["has_error"] \
            or diagnostic["has_denied_actions"] or not diagnostic["has_response"]:
        raise RouteError(f"Antigravity headless result is unusable ({diagnostic['status']}); provider details withheld")
    # SUCCESS describes turn completion, not enforcement or model attestation.
    raise RouteError("Antigravity SUCCESS does not verify model, auth, or tool restrictions; result excluded")

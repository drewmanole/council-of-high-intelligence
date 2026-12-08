"""Run one verified Antigravity CLI turn with a managed profile."""

from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import stat
import tempfile
from pathlib import Path
from contextlib import contextmanager

from . import compatibility

from .antigravity_hook import WEB_TOOLS, source_fingerprint
from .antigravity_profile import AGENT_BY_STAGE, TOOL_DENIED_REASON, prepare_profile, profile_run_guard
from .common import (
    CollectionCancelled, ParsedResponse, PreparedCommand, RouteError, check_cancelled,
    clean_environment, run_process,
)


# Keep space for the text that the CLI adds before it sends the request.
PROMPT_LIMIT_BYTES = 180_000
GOOGLE_TEAM_ID = "EQHXZ8M8AV"
_NATIVE_HEADERS = {b"\x7fELF", b"\xcf\xfa\xed\xfe", b"\xce\xfa\xed\xfe", b"\xfe\xed\xfa\xcf",
                   b"\xfe\xed\xfa\xce", b"\xca\xfe\xba\xbe", b"\xbe\xba\xfe\xca"}
REQUIRED_FLAGS = frozenset({"--settings", "--input-format", "--model", "--agent",
                            "--output-format", "--disable-slash-commands"})
CONTRACT_STATUS = "managed_hook_controls_tool_execution"
READ_TOOLS = {"read_file"}
READ_LIMIT_LINES = 800
READ_LIMIT_BYTES = 8192
DENIED_TOOL_MESSAGE = f"tool call denied by pre-tool hook: {TOOL_DENIED_REASON}"
PROBE_CANCELLED = "Antigravity probe was cancelled. No prompt or credential was sent."
MISSING_PROFILE = "Antigravity route unavailable. Set auth.profile_home to a profile prepared with agy-login."


def validate(participant: dict) -> None:
    command = participant.get("command")
    if not isinstance(command, list) or len(command) != 1 or not isinstance(command[0], str) \
            or not command[0] or any(ord(c) < 32 or ord(c) == 127 for c in command[0]):
        raise RouteError("Antigravity command must name one native agy executable without arguments")
    model = participant.get("model")
    if not isinstance(model, str) or not re.fullmatch(r"[a-z0-9][a-z0-9._-]{2,199}", model) \
            or model in {"auto", "default", "latest"} or "orchestrator" in model:
        raise RouteError("Antigravity requires an explicit single-model slug, not an automatic model or orchestrator")
    auth = participant.get("auth")
    if not isinstance(auth, dict) or auth.get("mode") != "google_subscription" or set(auth) - {"mode", "profile_home"}:
        raise RouteError("Antigravity needs google_subscription and a managed profile. Keep API keys and ADC out of this route.")
    if "profile_home" in auth:
        path = auth["profile_home"]
        if not isinstance(path, str) or not path or any(ord(c) < 32 or ord(c) == 127 for c in path) \
                or not (Path(path).is_absolute() or (path.startswith("~/") and len(path) > 2)):
            raise RouteError("Antigravity profile_home must be an absolute path or start with ~/.")


def _copy_verified_probe(source: Path, target: Path, *, cancel_event=None) -> str:
    system = platform.system()
    if system not in {"Darwin", "Linux"}:
        raise RouteError("Antigravity requires a native macOS or Linux executable.")
    if cancel_event is not None and cancel_event.is_set():
        raise RouteError(PROBE_CANCELLED)
    try:
        digest = hashlib.sha256()
        size_limit = 512 * 1024 * 1024
        fd = os.open(source, os.O_RDONLY | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream, target.open("xb") as copy:
            before = os.fstat(stream.fileno())
            if not stat.S_ISREG(before.st_mode) or not 0 < before.st_size <= size_limit:
                raise ValueError("The executable must be a bounded regular file")
            header = stream.read(4)
            if header not in _NATIVE_HEADERS:
                raise ValueError("The executable must be native")
            digest.update(header)
            copy.write(header)
            copied = len(header)
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                if cancel_event is not None and cancel_event.is_set():
                    raise RouteError(PROBE_CANCELLED)
                copied += len(chunk)
                if copied > size_limit:
                    raise ValueError("The executable exceeds the size limit")
                digest.update(chunk)
                copy.write(chunk)
            after = os.fstat(stream.fileno())
            if (before.st_ino, before.st_size, before.st_mtime_ns) != (after.st_ino, after.st_size, after.st_mtime_ns):
                raise ValueError("The executable changed during the copy")
            os.fchmod(copy.fileno(), 0o500)
    except (OSError, ValueError):
        raise RouteError("Cannot copy the selected native Antigravity executable; no executable was started") from None
    if system == "Darwin":
        requirement = f'=anchor apple generic and certificate leaf[subject.OU] = "{GOOGLE_TEAM_ID}"'
        result = run_process(["/usr/bin/codesign", "--verify", "--strict", "--test-requirement", requirement, str(target)],
                             cwd=target.parent, env=clean_environment(target.parent / "signature-state", [str(target)]),
                             timeout=20, max_output_bytes=16384, cancel_event=cancel_event)
        if result.status != "ok":
            raise RouteError("Antigravity requires a valid Google signature on macOS; no executable was started")
    return digest.hexdigest()


def _inspect_verified(binary: Path, digest: str, *, cancel_event=None) -> dict:
    """Check the executable that the caller will use, in a blank profile."""
    options = {"cancel_event": cancel_event} if cancel_event is not None else {}
    workspace = binary.parent / "workspace"
    workspace.mkdir(mode=0o700, exist_ok=True)
    command = [str(binary)]
    env = clean_environment(binary.parent / "private", command)
    try:
        version = compatibility._version(command, binary.parent, cancel_event)
    except CollectionCancelled:
        raise RouteError(PROBE_CANCELLED) from None
    result = run_process(compatibility.offline_command([*command, "--help"]), cwd=workspace, env=env,
                         timeout=15, max_output_bytes=32768, **options)
    if result.status == "interrupted":
        raise RouteError(PROBE_CANCELLED)
    if result.status != "ok":
        raise RouteError("Antigravity help contract check failed; no prompt or credential was sent")
    flags = set(re.findall(r"^\s+(--[a-z-]+)(?=\s|$)", result.stdout + "\n" + result.stderr, re.MULTILINE))
    if not REQUIRED_FLAGS <= flags:
        raise RouteError("Antigravity headless flag contract mismatch; no prompt or credential was sent")
    return {"version": version, "binary_sha256": digest,
            "headless_flags": sorted(REQUIRED_FLAGS), "policy_contract": CONTRACT_STATUS,
            "provider_calls": 0, "credentials_supplied": False}


def inspect_cli(participant: dict, state: Path, *, cancel_event=None) -> dict:
    """Run only version/help on the fingerprinted build, with empty state."""
    validate(participant)
    state.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.TemporaryDirectory(prefix="agy-probe-", dir=state) as directory:
        binary = Path(directory) / "agy"
        digest = _copy_verified_probe(Path(participant["command"][0]), binary, cancel_event=cancel_event)
        return _inspect_verified(binary, digest, cancel_event=cancel_event)


def _profile_path(policy: dict, source_env: dict) -> Path:
    path = policy.get("profile_home")
    if path is None:
        raise RouteError(MISSING_PROFILE)
    if path.startswith("~/"):
        home = source_env.get("HOME", "")
        if not home or not Path(home).is_absolute():
            raise RouteError("Cannot resolve the Antigravity profile. Set an absolute profile_home path.")
        return Path(home) / path[2:]
    return Path(path)


def _settings(stage: int, *, source_mode: bool = False, web_search: bool = False) -> dict:
    denied = ["command(*)", "write_file(*)", "read_url(*)", "execute_url(*)", "mcp(*)"]
    if not web_search:
        denied += ["search_web(*)"]
    can_read = stage == 1 or source_mode
    if not can_read:
        denied.append("read_file(*)")
    return {"agentMode": "", "toolPermission": "request-review" if can_read or web_search else "strict",
            "allowNonWorkspaceAccess": False, "useG1Credits": False,
            "permissions": {"allow": [], "ask": [], "deny": denied}}


def prepare(participant: dict, stage: int, workspace: Path, state: Path,
            base_env: dict, source_env: dict, *, cancel_event=None,
            source_files: dict[str, str] | None = None) -> PreparedCommand:
    validate(participant)
    check_cancelled(cancel_event)
    if stage not in AGENT_BY_STAGE:
        raise RouteError("Antigravity supports the first opinion and peer review stages.")
    profile = _profile_path(participant["auth"], source_env)
    if any((parent / ".git").exists() for parent in [workspace, *workspace.parents]):
        raise RouteError("Antigravity needs a private snapshot outside any Git worktree.")
    source_mode = source_files is not None
    web_search = participant.get("web_search", False)
    requested_prompt_bytes = participant.get("limits", {}).get("max_prompt_bytes")
    if requested_prompt_bytes is not None and (type(requested_prompt_bytes) is not int or requested_prompt_bytes < 1):
        raise RouteError("Set max_prompt_bytes to a positive integer or null.")
    prompt_bytes = max(PROMPT_LIMIT_BYTES, requested_prompt_bytes or PROMPT_LIMIT_BYTES)
    if stage == 2 and not source_mode and any(workspace.iterdir()):
        raise RouteError("Antigravity peer review needs an empty workspace.")
    if source_files is not None:
        source_files = dict(source_files)
        try:
            source_fingerprint(source_files)
            canonical_workspace = workspace.resolve(strict=True)
            for relative in source_files.values():
                path = canonical_workspace / relative
                if path != path.resolve(strict=True) or not path.is_file():
                    raise ValueError("Not a regular source file")
        except (OSError, RuntimeError, ValueError):
            raise RouteError("Cannot verify the selected Antigravity files.") from None
    execution_dir = state / "agy-runtime"
    execution_dir.mkdir(parents=True, mode=0o700)
    binary = execution_dir / "agy"
    try:
        digest = _copy_verified_probe(Path(participant["command"][0]), binary, cancel_event=cancel_event)
        from .antigravity_probe import run as probe
        def verify_prompt_limit(size):
            return compatibility.ensure(
                [str(binary)], state, source_env, adapter="antigravity",
                profile={"model": participant["model"], "source_mode": source_mode, "web_search": web_search,
                         "prompt_bytes": size},
                probe=lambda: probe([str(binary)], model=participant["model"], source_mode=source_mode,
                                    web_mode=web_search, prompt_bytes=size,
                                    cancel_event=cancel_event), cancel_event=cancel_event,
            )
        requested_limit_verified = True
        try:
            checked = verify_prompt_limit(prompt_bytes)
        except compatibility.CompatibilityError as error:
            check_cancelled(cancel_event)
            # A missing payload is a measured transport failure. Other failures
            # can indicate a changed CLI or unavailable isolation and must stop.
            if prompt_bytes == PROMPT_LIMIT_BYTES or not str(error).endswith("complete prompt capture."):
                raise
            prompt_bytes = PROMPT_LIMIT_BYTES
            checked = verify_prompt_limit(prompt_bytes)
            requested_limit_verified = False
            checked["warnings"] = [*checked.get("warnings", []),
                                   "The CLI did not preserve the requested inline limit. Use the verified limit or file delivery."]
    except RouteError:
        check_cancelled(cancel_event)
        raise
    check_cancelled(cancel_event)
    env, read_receipt = prepare_profile(profile, base_env, stage=stage, workspace=workspace, state=state,
                                        source_files=source_files, web_search=web_search)
    managed_home = Path(env["HOME"])

    def parse_managed(stdout: str, model: str, phase: int) -> ParsedResponse:
        return parse(stdout, model, phase, expected_conversation=read_receipt(), expected_workspace=workspace,
                     source_files=source_files, web_search=web_search)

    tool_policy = "snapshot reads only" if stage == 1 else "deny all tool execution"
    if source_mode:
        tool_policy = "selected source reads only"
    if web_search:
        tool_policy += "; web search enabled"

    @contextmanager
    def execution_guard():
        with compatibility.execution_guard(checked):
            with profile_run_guard(managed_home, require_file_mode=source_mode or web_search) as fd:
                yield fd

    return PreparedCommand(
        argv=[str(binary), "--input-format", "stream-json", "--output-format", "stream-json",
              "--disable-slash-commands", "--agent", AGENT_BY_STAGE[1 if source_mode else stage],
              "--model", participant["model"],
              "--settings", json.dumps(_settings(stage, source_mode=source_mode, web_search=web_search), separators=(",", ":"))],
        env=env, cwd=workspace,
        metadata={**checked, "adapter": "antigravity", "binary_sha256": digest,
                  "model": participant["model"], "model_evidence": "CLI init model",
                  "transport_capabilities": {"max_prompt_bytes": prompt_bytes, "source": "local_full_payload_test",
                                             "cli_version": checked["version"],
                                             "requested_max_prompt_bytes": requested_prompt_bytes,
                                             "requested_limit_verified": requested_limit_verified},
                  "auth_mode": "google_subscription", "useG1Credits": False,
                  "tool_policy": tool_policy, "web_search": web_search},
        stdin_format="antigravity_ndjson", keep_raw_output=False,
        parse_response=parse_managed, execution_guard=execution_guard,
    )


def describe_failure(stdout: str, stderr: str, status: str) -> str:
    """Map private CLI diagnostics to fixed descriptions."""
    if status == "timeout":
        return "Antigravity exceeded the time limit. Council did not retry."
    if status == "output_limit":
        return "Antigravity exceeded the output limit. Council did not retry."
    if status == "cleanup_error":
        return "Council could not confirm that the Antigravity process stopped."
    details = [stderr]
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if isinstance(event, dict) and event.get("event") == "result" and isinstance(event.get("result"), dict):
            error = event["result"].get("error")
            if isinstance(error, str):
                details.append(error)
    diagnostic = "\n".join(details).lower()
    if any(term in diagnostic for term in ("authentication required", "authentication failed", "please sign in")):
        return "Antigravity needs a Google sign-in. Run agy-login for this Council profile."
    if any(term in diagnostic for term in ("quota", "resource_exhausted", "rate limit", "too many requests")) or \
            re.search(r"\b429\b", diagnostic):
        return "Antigravity reported a quota or rate limit. Council did not retry or change the route."
    if any(term in diagnostic for term in ("invalid model", "unknown model", "model is not available", "not recognized as a known model")):
        return "The selected Antigravity model is unavailable. Check the model ID for this Google account."
    if "unknown agent" in diagnostic:
        return "Antigravity could not load the Council agent. Check the managed profile."
    return "Antigravity did not complete the request. Check the Council profile and the selected model."


def _session_workspace(value, expected: Path | None) -> Path | None:
    if not isinstance(value, str) or "\x00" in value or not Path(value).is_absolute():
        return None
    try:
        workspace = Path(value).resolve()
        return workspace if expected is None or workspace == expected.resolve() else None
    except (OSError, RuntimeError, ValueError):
        return None


def _tool_path(info: dict, workspace: Path) -> Path | None:
    params = info.get("parameters")
    path = params.get("Path") if isinstance(params, dict) else None
    if not isinstance(path, str) or not path:
        return None
    try:
        return (workspace / path).resolve()
    except (OSError, RuntimeError, ValueError):
        return None


def _tool_step(step, workspace: Path, stage: int, pending: dict, completed: set,
               sources_by_path: dict[Path, str] | None, web_search: bool = False) -> dict | None:
    name, index, state = step.get("tool_name"), step.get("step_index"), step.get("state")
    info = step.get("tool_info")
    if (not isinstance(name, str) or not re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_.:-]{0,127}", name)
            or type(index) is not int or index < 0 or index in completed or not isinstance(info, dict)
            or info.get("name") != name):
        raise RouteError("Antigravity reported an invalid tool event.")
    path = _tool_path(info, workspace) if name in READ_TOOLS else None
    parameters = info.get("parameters", {})
    requested_range = (parameters.get("StartLine"), parameters.get("EndLine")) if isinstance(parameters, dict) else (None, None)
    call = (name, path, requested_range)
    if state == "ACTIVE":
        if pending.setdefault(index, call) != call:
            raise RouteError("Antigravity changed a pending tool event.")
        return None
    if state not in ("DONE", "ERROR") or pending.pop(index, None) != call:
        raise RouteError("Antigravity reported an incomplete tool event.")
    completed.add(index)
    error = info.get("error")
    source_id = sources_by_path.get(path) if sources_by_path is not None else None
    record = {"name": name}
    if source_id is not None:
        record["source_id"] = source_id
    if state == "ERROR" and isinstance(error, dict) and error.get("type") == "TOOL_ERROR" and \
            error.get("message") == DENIED_TOOL_MESSAGE and "output" not in info:
        return {**record, "status": "denied"}
    if web_search and name in WEB_TOOLS:
        if state == "DONE" and error:
            raise RouteError("Antigravity reported conflicting tool results.")
        return {**record, "status": "completed" if state == "DONE" else "failed"}
    permitted = source_id is not None if sources_by_path is not None else stage == 1
    if not permitted or name not in READ_TOOLS or path is None or not path.is_relative_to(workspace):
        raise RouteError("Antigravity reported a tool outside the allowed snapshot reads.")
    if state == "DONE" and error:
        raise RouteError("Antigravity reported conflicting tool results.")
    record["status"] = "completed" if state == "DONE" else "failed"
    if state == "DONE" and source_id is not None:
        try:
            data = path.read_bytes()
            line_count = data.count(b"\n") + int(bool(data) and not data.endswith(b"\n"))
        except OSError:
            raise RouteError("Cannot verify the Antigravity source line count.") from None
        start = parameters.get("StartLine", 1)
        end = parameters.get("EndLine", start + READ_LIMIT_LINES - 1) if type(start) is int else None
        if type(start) is int and type(end) is int and 1 <= start <= min(end, line_count):
            end = min(end, line_count, start + READ_LIMIT_LINES - 1)
            offsets = [0, *(match.end() for match in re.finditer(b"\n", data))]
            end_offset = offsets[end] if end < len(offsets) else len(data)
            if end_offset - offsets[start - 1] <= READ_LIMIT_BYTES:
                record.update(start_line=start, end_line=end, read_evidence="verified_cli_requested_range")
    return record


def parse(stdout: str, expected_model: str, stage: int, *, expected_conversation: str,
          expected_workspace: Path | None = None, source_files: dict[str, str] | None = None,
          web_search: bool = False) -> ParsedResponse:
    if stage not in AGENT_BY_STAGE:
        raise RouteError("Antigravity supports the first opinion and peer review stages.")
    if not isinstance(expected_conversation, str) or not expected_conversation.strip():
        raise RouteError("Antigravity did not confirm the Council policy for this call.")
    conversation = None
    workspace = None
    result = None
    pending, completed, tools = {}, set(), []
    sources_by_path = None
    for line in stdout.splitlines():
        if not line.strip():
            continue
        try:
            event = json.loads(line)
        except (ValueError, RecursionError):
            raise RouteError("Antigravity output must contain JSON events.") from None
        if not isinstance(event, dict) or result is not None:
            raise RouteError("Antigravity returned an invalid event sequence.")
        kind = event.get("event")
        if not isinstance(kind, str) or kind not in ("init", "step_update", "result") or not isinstance(event.get(kind), dict):
            raise RouteError("Antigravity returned an unsupported event.")
        data = event[kind]
        if kind == "init":
            if (conversation is not None or not isinstance(event.get("conversation_id"), str)
                    or not event["conversation_id"].strip()):
                raise RouteError("Antigravity returned an invalid session start.")
            if event["conversation_id"] != expected_conversation:
                raise RouteError("The Antigravity response does not match the Council policy receipt.")
            expected_agent = AGENT_BY_STAGE[1 if source_files is not None else stage]
            if data.get("agent") != expected_agent or data.get("model") != expected_model:
                raise RouteError("Antigravity did not confirm the selected Council agent and model.")
            workspace = _session_workspace(data.get("cwd"), expected_workspace)
            if workspace is None:
                raise RouteError("Antigravity did not confirm the assigned workspace.")
            if source_files is not None:
                sources_by_path = {workspace / relative: source_id for source_id, relative in source_files.items()}
            conversation = event["conversation_id"]
        elif kind == "step_update":
            if conversation is None or data.get("conversation_id") != conversation:
                raise RouteError("Antigravity returned a step for another session.")
            if data.get("subagent_info"):
                raise RouteError("Antigravity reported subagent activity outside the Council policy.")
            if data.get("step_type") == "tool":
                record = _tool_step(data, workspace, stage, pending, completed, sources_by_path, web_search)
                if record is not None:
                    tools.append(record)
            elif data.get("tool_name") or data.get("tool_info"):
                raise RouteError("Antigravity reported an invalid tool event.")
        else:
            result = data
    if result is None or result.get("status") != "SUCCESS" or result.get("error") or result.get("denied_actions"):
        raise RouteError(describe_failure(stdout, "", "process_error"))
    text, turns = result.get("response"), result.get("num_turns")
    if (conversation is None or result.get("conversation_id") != conversation or pending
            or type(turns) is not int or turns != 1 or not isinstance(text, str) or not text.strip()):
        raise RouteError("Antigravity did not return one complete Council turn.")
    return ParsedResponse(text.strip(), observed_models=[expected_model], tools=tools)

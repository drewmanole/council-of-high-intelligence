"""Run restricted Council calls through the verified Codex CLI."""

from __future__ import annotations

import base64
import json
import os
import platform
import re
import stat
import sys
import time
from contextlib import contextmanager
from pathlib import Path, PurePosixPath

from .common import CollectionCancelled, ParsedResponse, PreparedCommand, RouteError, check_cancelled, run_process, write_private
from . import compatibility
from .timeouts import DEFAULT_TIMEOUT_SECONDS
from .context import exclusion_reason
from .codex_worker import _valid_effort, _valid_model, _web_event, safe_details


EFFORT = "high"
CONTRACT_STATUS = "codex_app_server_without_environment"
_TOKEN_FIELDS = ("access_token", "id_token", "account_id", "login_owner_id", "oauth_provenance")
_BUNDLE_EXECUTABLE = Path("Contents/MacOS/codex")
_SIGNER = 'anchor apple generic and identifier "codex" and certificate leaf[subject.OU] = "2DC432GLL2"'


def validate(participant: dict) -> None:
    if not _valid_model(participant.get("model")):
        raise RouteError("Set an explicit Codex model ID without whitespace or control characters (1-200 characters).")
    if not _valid_effort(participant.get("reasoning_effort")):
        raise RouteError("Set an explicit Codex reasoning effort ID without whitespace or control characters (1-200 characters).")
    command = participant.get("command")
    if not isinstance(command, list) or len(command) != 1 or not Path(command[0]).is_absolute():
        raise RouteError("Set an absolute path to one Codex executable.")
    auth = participant.get("auth")
    if not isinstance(auth, dict) or auth.get("mode") != "chatgpt_file" or set(auth) != {"mode", "path"}:
        raise RouteError("Codex requires chatgpt_file authentication and an explicit login file path.")


def _auth_path(path: str, source_env: dict) -> Path:
    if path.startswith("~/"):
        home = source_env.get("HOME")
        if not home or not Path(home).is_absolute():
            raise RouteError("Cannot expand the selected Codex login path.")
        return Path(home) / path[2:]
    return Path(path)


def _login_expiry(login: dict) -> int:
    encoded = login["tokens"]["access_token"].split(".")[1]
    claims = json.loads(base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)))
    return claims["exp"]


def _read_login(path: Path, minimum_seconds: float) -> tuple[dict, list[str]]:
    try:
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
                raise ValueError
            data = stream.read(65537)
        if len(data) > 65536:
            raise ValueError
        source = json.loads(data)
        tokens = source["tokens"]
        last_refresh = source["last_refresh"]
        if (source["auth_mode"] != "chatgpt" or source.get("OPENAI_API_KEY") or not isinstance(last_refresh, str)
                or any(not isinstance(tokens[key], str) or not tokens[key] for key in _TOKEN_FIELDS[:3])):
            raise ValueError
        expires_at = _login_expiry(source)
        if type(expires_at) is not int or expires_at <= time.time() + minimum_seconds:
            raise RouteError("The selected Codex login is near expiry. Refresh it in Codex and try again.")
    except (OSError, ValueError, KeyError, TypeError, IndexError, AttributeError, UnicodeError):
        raise RouteError("Cannot read a private ChatGPT login from the selected Codex file.") from None

    selected = {key: tokens[key] for key in _TOKEN_FIELDS if key in tokens}
    selected["refresh_token"] = ""
    return {"auth_mode": "chatgpt", "last_refresh": last_refresh, "tokens": selected}, [
        selected["access_token"], selected["id_token"]
    ]


def _copy_binary(source: Path, state: Path, workspace: Path,
                 env: dict[str, str], cancel_event=None) -> Path:
    if (platform.system(), platform.machine()) != ("Darwin", "arm64"):
        raise RouteError("The verified Codex CLI build requires macOS arm64.")
    check_cancelled(cancel_event)
    source = source.resolve()
    bundle = source.parent.parent.parent
    if bundle.suffix == ".app" and source == bundle / _BUNDLE_EXECUTABLE:
        origin, target = bundle, state / "CodexCLI.app"
        binary = target / _BUNDLE_EXECUTABLE
    else:
        if source.name == "codex.js":
            # Resolve the native executable without running the npm launcher.
            source = (source.parent.parent / "node_modules/@openai/codex-darwin-arm64/vendor/"
                      "aarch64-apple-darwin/bin/codex").resolve()
        origin, target = source, state / "codex"
        binary = target
    if not 0 < source.stat().st_size <= 512 * 1024 * 1024:
        raise RouteError("The selected Codex executable is outside the supported size limit.")
    commands = (
        (["/usr/bin/ditto", str(origin), str(target)], "Cannot copy the signed Codex CLI."),
        (["/usr/bin/codesign", "--verify", "--strict", "-R=" + _SIGNER, str(target)],
         "The copied Codex CLI did not pass signature verification."),
    )
    for command, error in commands:
        result = run_process(command, cwd=workspace, env=env, timeout=25, max_output_bytes=16384,
                             cancel_event=cancel_event)
        if result.status == "interrupted":
            raise CollectionCancelled
        if result.status != "ok":
            raise RouteError(error)

    with os.fdopen(os.open(binary, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= 512 * 1024 * 1024:
            raise RouteError("The copied bundle does not contain a supported Codex executable.")
    return binary


def _write_tool_policy(executable: Path, codex_home: Path, workspace: Path,
                       env: dict[str, str], model_slug: str, cancel_event=None, *,
                       effort: str = EFFORT, _offline: bool = False) -> dict:
    argv = [str(executable), "debug", "models", "--bundled"]
    if _offline:
        argv = compatibility.offline_command(argv)
    result = run_process(argv, cwd=workspace, env=env,
                         timeout=15, max_output_bytes=4 * 1024 * 1024, cancel_event=cancel_event)
    if result.status == "interrupted":
        raise CollectionCancelled
    try:
        if result.status != "ok":
            raise ValueError
        model, = (entry for entry in json.loads(result.stdout)["models"] if entry.get("slug") == model_slug)
        supported_efforts = [option["effort"] for option in model["supported_reasoning_levels"]]
        if not _valid_effort(effort) or effort not in supported_efforts:
            raise ValueError
    except (ValueError, TypeError, KeyError, AttributeError):
        raise RouteError("The bundled model catalog did not confirm the selected Codex model and effort.") from None

    capabilities = {"source": "bundled_catalog", "supported_reasoning_levels": supported_efforts}
    context_window = model.get("context_window")
    if type(context_window) is int and context_window > 0:
        capabilities["context_window_tokens"] = context_window
    # The model's tool mode takes precedence over feature flags in this build.
    model.update(tool_mode="direct", shell_type="disabled", apply_patch_tool_type=None,
                 experimental_supported_tools=[], supports_search_tool=False,
                 multi_agent_version=None, node_repl_disabled=True)
    catalog = codex_home / "council-models.json"
    write_private(catalog, json.dumps({"models": [model]}))
    write_private(codex_home / "config.toml", f"model_catalog_json = {json.dumps(str(catalog))}\n")
    return capabilities


def _verify_source_workspace(workspace: Path, source_files: dict[str, str], cancel_event=None) -> None:
    if not source_files:
        raise RouteError("Select at least one source for Codex file access.")
    for source_id, relative in source_files.items():
        if (not isinstance(source_id, str) or not re.fullmatch(r"M[0-9]{3,}", source_id)
                or not isinstance(relative, str) or not relative or "\x00" in relative
                or relative != PurePosixPath(relative).as_posix() or exclusion_reason(relative)):
            raise RouteError("The Codex source list contains an invalid entry.")
    expected = set(source_files.values())
    observed = set()
    for entry in workspace.rglob("*"):
        check_cancelled(cancel_event)
        if entry.is_symlink() or not (entry.is_dir() or entry.is_file()):
            raise RouteError("Codex needs a snapshot with regular source files.")
        if entry.is_file():
            observed.add(entry.relative_to(workspace).as_posix())
    if len(expected) != len(source_files) or observed != expected:
        raise RouteError("The Codex workspace does not match the selected sources.")


def prepare(participant: dict, stage: int, workspace: Path, state: Path,
            base_env: dict[str, str], source_env: dict[str, str], *, cancel_event=None,
            source_files: dict[str, str] | None = None, event_log_path: Path | None = None,
            event_limit: int | None = None) -> PreparedCommand:
    validate(participant)
    effort = participant["reasoning_effort"]
    if stage not in (1, 2):
        raise RouteError("Codex supports the first opinion and peer review stages.")
    if source_files is None:
        if any(workspace.iterdir()):
            raise RouteError("Codex requires an empty Council workspace in text mode.")
    else:
        _verify_source_workspace(workspace, source_files, cancel_event)
    check_cancelled(cancel_event)
    codex_home = state / "codex-home"
    codex_home.mkdir(mode=0o700)
    env = {**base_env, "CODEX_HOME": str(codex_home)}
    journal_metadata = {}
    if event_log_path is not None:
        if not event_log_path.is_absolute() or type(event_limit) is not int or event_limit < 1:
            raise RouteError("Set an absolute Codex event journal path and a positive byte limit.")
        env.update({"COUNCIL_CODEX_EVENT_LOG": str(event_log_path),
                    "COUNCIL_CODEX_EVENT_LIMIT": str(event_limit),
                    "COUNCIL_CODEX_PARTICIPANT_ID": participant["id"]})
        journal_metadata = {"event_log_path": str(event_log_path), "event_limit": event_limit}
    executable = _copy_binary(Path(participant["command"][0]), state, workspace, env, cancel_event)
    from .codex_probe import probe
    checked = compatibility.ensure(
        [str(executable)], state, source_env, adapter="codex_exec",
        probe=lambda: probe(executable, state, env, model=participant["model"], effort=effort,
                            source_mode=source_files is not None,
                            web_search=participant.get("web_search", False), cancel_event=cancel_event),
        profile={"model": participant["model"], "reasoning_effort": effort, "source_mode": source_files is not None,
                 "web_search": participant.get("web_search", False)},
        cancel_event=cancel_event,
    )
    model = participant["model"]
    capabilities = _write_tool_policy(executable, codex_home, workspace, env, model, cancel_event, effort=effort)
    path = _auth_path(participant["auth"]["path"], source_env)
    login, secrets = _read_login(path, participant.get("timeout_seconds", DEFAULT_TIMEOUT_SECONDS) + 60)
    auth_file = codex_home / "auth.json"

    @contextmanager
    def use_login():
        with compatibility.execution_guard(checked):
            write_private(auth_file, json.dumps(login))
            try:
                yield None
            finally:
                auth_file.unlink(missing_ok=True)

    argv = [sys.executable, "-I", str(Path(__file__).with_name("codex_worker.py")),
            str(executable), model, effort, str(stage)]
    web_search = participant.get("web_search", False)
    if web_search:
        argv.append("--web-search")
    if source_files is not None:
        manifest = state / "codex-source-files.json"
        write_private(manifest, json.dumps(source_files))
        argv.append(str(manifest))

    def parse_response(stdout: str, expected_model: str, response_stage: int) -> ParsedResponse:
        return parse(stdout, expected_model, response_stage, expected_effort=effort,
                     source_files=source_files, web_search=web_search)

    return PreparedCommand(
        argv,
        env, workspace, {"adapter": "codex_exec", **checked,
                         "model": model, "model_evidence": "app-server thread configuration",
                         "reasoning_effort": effort, "model_capabilities": capabilities, "auth_mode": "chatgpt_file",
                         "context_scope": "selected_sources" if source_files is not None else "supplied_materials_only",
                         "environment_access": "disabled", "web_search": "live" if web_search else "disabled",
                         **journal_metadata},
        secrets, keep_raw_output=False, execution_guard=use_login, parse_response=parse_response,
        credential_expires_at=_login_expiry(login),
    )


def parse(stdout: str, expected_model: str, stage: int, *,
          expected_effort: str = EFFORT, source_files: dict[str, str] | None = None,
          web_search: bool = False) -> ParsedResponse:
    try:
        result = json.loads(stdout)
        fields = {"model", "reasoning_effort", "text"}
        if source_files is not None:
            fields.add("source_reads")
        if web_search:
            fields.add("web_events")
        if (stage not in (1, 2) or set(result) != fields
                or result["model"] != expected_model or result["reasoning_effort"] != expected_effort
                or not isinstance(result["text"], str) or not result["text"].strip()):
            raise ValueError
        reads = result.get("source_reads", [])
        if not isinstance(reads, list):
            raise ValueError
        for event in reads:
            keys = {"source_id", "status"}
            if (not isinstance(event, dict) or not keys <= set(event) or source_files is None
                    or event["source_id"] not in source_files or event["status"] not in {"completed", "failed"}):
                raise ValueError
            if set(event) == keys:
                continue
            if (set(event) != keys | {"start_line", "end_line"} or event["status"] != "completed"
                    or type(event["start_line"]) is not int or type(event["end_line"]) is not int
                    or not 1 <= event["start_line"] <= event["end_line"]):
                raise ValueError
        events = result.get("web_events", [])
        if not isinstance(events, list):
            raise ValueError
        for event in events:
            if not isinstance(event, dict):
                raise ValueError
            if _web_event({"type": "webSearch", "id": event.get("id"),
                           "query": event.get("query"), "action": event.get("action")}) != event:
                raise ValueError
    except (ValueError, TypeError, KeyError):
        raise RouteError("Codex returned an invalid response or different model settings.") from None
    return ParsedResponse(result["text"].strip(), observed_models=[expected_model], tools=reads + events,
                          warnings=["The app server confirms the selected model and effort. The output does not attest the served model."])


def decode_failure(stderr: str) -> dict:
    """Read worker diagnostics without retaining arbitrary stderr."""
    legacy = {"protocol": "protocol_error", "policy": "policy_violation"}
    codes = {"account", "unavailable", "quota", "protocol_error", "policy_violation", "unsupported_event",
             "journal_io_error", "journal_limit", "journal_corrupt", "journal_invalid_event"}
    text = stderr.strip()
    if text in {*codes, *legacy}:
        return {"error_code": legacy.get(text, text), "error_details": {}}
    try:
        value = json.loads(text)
        if (not isinstance(value, dict) or set(value) != {"error_code", "error_details"}
                or value["error_code"] not in codes or not isinstance(value["error_details"], dict)):
            return {}
        return {"error_code": value["error_code"], "error_details": safe_details(value["error_details"])}
    except (ValueError, TypeError):
        return {}


def describe_failure(stdout: str, stderr: str, status: str) -> str:
    if status == "timeout":
        return "The Codex request reached its time limit."
    if status == "output_limit":
        return "The Codex response exceeded its size limit."
    messages = {
        "account": "Codex rejected the selected ChatGPT account or model.",
        "unavailable": "The selected ChatGPT account cannot use the requested Codex model.",
        "quota": "Codex reported a limit on requests for the selected account.",
        "protocol_error": "Codex returned an invalid app-server response.",
        "policy_violation": "Codex requested an operation outside the Council policy.",
        "unsupported_event": "Council does not support this Codex app-server event.",
        "journal_io_error": "Council could not write the Codex event journal.",
        "journal_limit": "The Codex event journal reached its size limit.",
        "journal_corrupt": "The Codex event journal is invalid.",
        "journal_invalid_event": "Council could not validate a Codex journal event.",
    }
    diagnostic = decode_failure(stderr)
    message = messages.get(diagnostic.get("error_code"), "Codex could not complete the selected request.")
    details = diagnostic.get("error_details", {})
    if details:
        message += " " + ", ".join(f"{key}={value}" for key, value in sorted(details.items())) + "."
    return message

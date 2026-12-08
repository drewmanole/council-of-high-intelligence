"""Audited Gemini CLI route, deliberately narrower than the upstream CLI.

A plain --model flag does not disable
Gemini's preview/auto/utility fallbacks. This adapter uses the explicit model
from the participant configuration, replaces availability chains with singleton
chains, and pins every internal alias to that model. It never uses plan/auto/yolo mode.
See docs/gemini-contract.md for upstream source references and limitations.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

from . import compatibility
from .common import ParsedResponse, PreparedCommand, RouteError, resolve_command, write_private


READ_TOOLS = ("read_file", "list_directory", "glob", "grep_search")
OAUTH_SECRET_FIELDS = ("access_token", "refresh_token", "id_token", "client_secret")

# Complete alias inventory from v0.72.0/defaultModelConfigs.ts. Replacement,
# rather than merging an auxiliary-only list, prevents an inherited model choice.
ALIASES = (
    "base", "chat-base", "chat-base-2.5", "chat-base-3",
    "gemini-3-pro-preview", "gemini-3-flash-preview", "gemini-3.1-pro-preview",
    "gemini-3.1-pro-preview-customtools", "gemini-3.1-flash-lite-preview",
    "gemini-2.5-pro", "gemini-2.5-flash", "gemini-2.5-flash-lite",
    "gemini-3.1-flash-lite", "gemini-3.5-flash-lite", "gemini-3.5-flash",
    "gemini-3.8-flash", "gemma-4-31b-it", "gemma-4-26b-a4b-it",
    "gemini-2.5-flash-base", "gemini-3-flash-base", "gemini-3.5-flash-base",
    "classifier", "prompt-completion", "fast-ack-helper", "edit-corrector",
    "summarizer-default", "summarizer-shell", "web-search", "web-fetch",
    "web-fetch-fallback", "loop-detection", "loop-detection-double-check",
    "llm-edit-fixer", "next-speaker-checker", "context-snapshotter",
    "chat-compression-3-pro", "chat-compression-3-flash",
    "chat-compression-3.1-flash-lite", "chat-compression-2.5-pro",
    "chat-compression-2.5-flash", "chat-compression-2.5-flash-lite",
    "chat-compression-default", "agent-history-provider-summarizer",
)


def validate(participant: dict) -> None:
    model = participant.get("model")
    if (not isinstance(model, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,199}", model)
            or model in {"auto", "auto-preview", "auto-default", "preview", "default",
                         "pro", "flash", "flash-lite", "lite"}):
        raise RouteError("Gemini requires an explicit model ID. Automatic routing aliases are unsupported.")
    command = participant.get("command")
    if not isinstance(command, list) or not command or not all(
        isinstance(arg, str) and arg and "\x00" not in arg for arg in command
    ):
        raise RouteError("Gemini command must be a nonempty argv array")
    if any(arg.startswith("-") for arg in command[1:]):
        raise RouteError("Gemini command prefixes cannot contain CLI flags; the adapter owns policy flags")
    auth = participant.get("auth")
    if not isinstance(auth, dict):
        raise RouteError("Gemini auth must explicitly select oauth or api_key")
    mode = auth.get("mode")
    if mode == "oauth":
        if set(auth) - {"mode", "credentials_file", "project_env"}:
            raise RouteError("Unknown Gemini OAuth auth field")
        if not isinstance(auth.get("credentials_file"), str) or not auth["credentials_file"]:
            raise RouteError("Gemini OAuth requires an explicit credentials_file")
    elif mode == "api_key":
        if set(auth) != {"mode", "env"}:
            raise RouteError("Gemini api_key auth requires exactly mode and env")
    else:
        raise RouteError("Gemini auth mode must be oauth or api_key; no automatic auth selection")
    for key in ("env", "project_env"):
        if key in auth and (not isinstance(auth[key], str) or not re.fullmatch(r"[A-Z_][A-Z0-9_]*", auth[key])):
            raise RouteError(f"Gemini auth {key} must name an environment variable")


def _policy(stage: int) -> str:
    # Fresh user policy tier; central config is rejected by prepare(). Unknown
    # tools remain denied, independently of built-in permission defaults.
    rules = ['[[rule]]\ntoolName = "*"\ndecision = "deny"\npriority = 900\n']
    if stage == 1:
        rules.extend(
            f'[[rule]]\ntoolName = "{name}"\ndecision = "allow"\npriority = 950\n'
            for name in READ_TOOLS
        )
    return "\n".join(rules)


def _settings(stage: int, auth_type: str, model: str) -> dict:
    return {
        "general": {"enableAutoUpdate": False, "enableAutoUpdateNotification": False,
                    "enablePromptCompletion": False},
        "security": {"auth": {"selectedType": auth_type, "enforcedType": auth_type},
                     "disableYoloMode": True, "folderTrust": {"enabled": False}},
        "tools": {"core": list(READ_TOOLS) if stage == 1 else [],
                  "allowed": [], "exclude": [], "disableLLMCorrection": True},
        "mcpServers": {}, "mcp": {"allowed": []},
        "skills": {"enabled": False}, "hooksConfig": {"enabled": False},
        "telemetry": {"enabled": False}, "ide": {"enabled": False},
        "billing": {"overageStrategy": "never"},
        "useWriteTodos": False,
        "context": {"fileName": [], "includeDirectoryTree": False},
        "advanced": {"ignoreLocalEnv": True},
        "model": {"name": model, "disableLoopDetection": True, "skipNextSpeakerCheck": True,
                  "maxSessionTurns": 40},
        "experimental": {"dynamicModelConfiguration": True, "autoMemory": False,
                         "contextManagement": False, "enableAgents": False,
                         "agentSessionNoninteractive": False},
        "modelConfigs": {
            "aliases": {name: {"modelConfig": {"model": model}} for name in (*ALIASES, model)},
            "overrides": [], "customAliases": {}, "customOverrides": [],
            "modelIdResolutions": {model: {"default": model, "contexts": []}},
            "classifierIdResolutions": {
                name: {"default": model, "contexts": []} for name in ("pro", "flash", "flash-lite")
            },
            "modelChains": {
                name: [{"model": model, "isLastResort": True, "maxAttempts": 1,
                        "actions": {reason: "prompt" for reason in ("terminal", "transient", "not_found", "unknown")},
                        "stateTransitions": {reason: "terminal" for reason in ("terminal", "transient", "not_found", "unknown")}}]
                for name in ("preview", "auto-preview", "default", "auto-default", "lite")
            },
        },
    }


def prepare(participant: dict, stage: int, workspace: Path, state: Path,
            base_env: dict, source_env: dict, *, cancel_event=None) -> PreparedCommand:
    validate(participant)
    if stage not in (1, 2, 3):
        raise RouteError("Unknown council stage")
    command = resolve_command(participant["command"], node_launcher=True)
    from .gemini_probe import run as probe
    profile = {"model": participant["model"], "source_mode": False, "web_search": False}
    checked = compatibility.ensure(
        command, state, source_env, adapter="gemini", profile=profile,
        probe=lambda: probe(command, model=participant["model"], cancel_event=cancel_event),
        cancel_event=cancel_event,
    )
    selected = {**participant, "command": command}
    prepared = _prepare_local(selected, stage, workspace, state, base_env, source_env,
                              cancel_event=cancel_event)
    prepared.metadata.update(checked)
    prepared.execution_guard = lambda: compatibility.execution_guard(checked)
    return prepared


def _prepare_local(participant: dict, stage: int, workspace: Path, state: Path,
                   base_env: dict, source_env: dict, *, cancel_event=None) -> PreparedCommand:
    validate(participant)
    model = participant["model"]
    if stage not in (1, 2, 3):
        raise RouteError("Unknown council stage")
    # Do not override an administrator or proceed with an unverified policy.
    # v0.72.0 requires root ownership for SYSTEM settings/policies, so a
    # private user profile with --policy is the supported non-root mechanism.
    system_root = Path("/Library/Application Support/GeminiCli" if sys.platform == "darwin"
                       else "/etc/gemini-cli")
    policy_root = system_root / "policies"
    try:
        if any((system_root / name).exists() for name in ("settings.json", "system-defaults.json")):
            raise RouteError("Central Gemini settings prevent isolated verified configuration; route unavailable")
        if policy_root.exists() and any(p.suffix == ".toml" for p in policy_root.iterdir()):
            raise RouteError("Central Gemini policies prevent isolated verified policy; route unavailable")
    except OSError:
        raise RouteError("Cannot verify central Gemini policy directory; route unavailable") from None
    env = dict(base_env)
    # GEMINI_CLI_HOME is a documented per-process storage root, not the user's
    # original configuration. Only the selected auth material enters this root.
    isolated_home = state / "gemini-home"
    isolated_home.mkdir(parents=True, exist_ok=True, mode=0o700)
    env.update({"GEMINI_CLI_HOME": str(isolated_home), "NO_BROWSER": "1"})
    auth = participant["auth"]
    auth_type = "oauth-personal" if auth["mode"] == "oauth" else "gemini-api-key"
    secrets: list[str] = []
    settings_file = isolated_home / ".gemini" / "settings.json"
    policy_file = state / "gemini-policy.toml"
    write_private(settings_file, json.dumps(_settings(stage, auth_type, model), indent=2) + "\n")
    write_private(policy_file, _policy(stage))
    # Gemini searches ancestors for .gemini/.env even with ignoreLocalEnv. This
    # empty, adapter-owned sentinel stops that search in the disposable workspace.
    write_private(workspace / ".gemini" / ".env", "")

    if auth["mode"] == "api_key":
        value = source_env.get(auth["env"])
        if not value or not isinstance(value, str):
            raise RouteError(f"Missing selected Gemini API credential environment: {auth['env']}")
        env["GEMINI_API_KEY"] = value
        secrets.append(value)
    else:
        raw_path = auth["credentials_file"]
        if raw_path.startswith("~/"):
            original_home = source_env.get("HOME")
            if not original_home:
                raise RouteError("Cannot resolve the selected OAuth credential file without original HOME")
            raw_path = str(Path(original_home) / raw_path[2:])
        path = Path(raw_path)
        if not path.is_absolute():
            raise RouteError("Gemini credentials_file must be absolute or start with ~/")
        try:
            if path.stat().st_size > 1024 * 1024:
                raise ValueError("oversized")
            credentials = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(credentials, dict) or not any(
                isinstance(credentials.get(k), str) and credentials[k]
                for k in ("access_token", "refresh_token")
            ) or credentials.get("type") not in (None, "authorized_user"):
                raise ValueError("invalid token document")
        except (OSError, ValueError, UnicodeError):
            raise RouteError("Selected Gemini OAuth credential file is missing or invalid; no auth fallback") from None
        secrets.extend(credentials[field] for field in OAUTH_SECRET_FIELDS
                       if isinstance(credentials.get(field), str) and credentials[field])
        write_private(isolated_home / ".gemini" / "oauth_creds.json", json.dumps(credentials))
        if "project_env" in auth:
            value = source_env.get(auth["project_env"])
            if not value or not isinstance(value, str):
                raise RouteError(f"Missing selected Google project environment: {auth['project_env']}")
            env["GOOGLE_CLOUD_PROJECT"] = value
    argv = [*participant["command"], "--model", model, "--prompt", "",
            "--output-format", "json", "--approval-mode", "default",
            "--extensions", "none", "--policy", str(policy_file)]
    return PreparedCommand(
        argv=argv, env=env, cwd=workspace, secrets=secrets,
        metadata={"provider": "google", "auth_mode": auth["mode"],
                  "model_policy": "singleton_availability_chains_and_pinned_internal_aliases",
                  "model_evidence": "CLI request telemetry; not independent provider attestation",
                  "permission_policy": "isolated_deny_all_with_read_allowlist" if stage == 1 else "isolated_deny_all",
                  "context_scope": "snapshot_read_only" if stage == 1 else "provided_materials_only",
                  "owned_workspace_files": {".gemini/.env": "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"}},
    )


def parse(stdout: str, expected_model: str, stage: int) -> ParsedResponse:
    try:
        payload = json.loads(stdout)
    except (ValueError, TypeError):
        raise RouteError("Gemini did not return the audited JSON output contract") from None
    if not isinstance(payload, dict):
        raise RouteError("Gemini JSON output must be an object")
    if payload.get("error"):
        error = payload["error"]
        message = error.get("message", "provider error") if isinstance(error, dict) else str(error)
        raise RouteError(f"Gemini error: {message}")
    response = payload.get("response")
    stats = payload.get("stats")
    if not isinstance(response, str) or not response.strip() or not isinstance(stats, dict):
        raise RouteError("Gemini response or model/tool telemetry is missing")
    models = stats.get("models")
    if not isinstance(models, dict) or set(models) != {expected_model}:
        raise RouteError("Gemini reported a missing or different model; result excluded, no fallback allowed")
    tool_stats = stats.get("tools")
    if not isinstance(tool_stats, dict) or not isinstance(tool_stats.get("byName"), dict):
        raise RouteError("Gemini tool telemetry is missing")
    tools = []
    for name, info in tool_stats["byName"].items():
        if not isinstance(info, dict):
            raise RouteError("Malformed Gemini tool telemetry")
        # A denied call may be present in telemetry. It is still a failed
        # participant rather than accepting an output outside this contract.
        if name not in READ_TOOLS or stage != 1:
            raise RouteError(f"Gemini attempted a tool outside the stage policy: {name}")
        tools.append({"name": name, "stats": info})
    if stage != 1 and tool_stats.get("totalCalls") != 0:
        raise RouteError("Gemini performed tools in a context-only stage")
    file_stats = stats.get("files", {})
    if not isinstance(file_stats, dict) or any(file_stats.get(k, 0) for k in ("totalLinesAdded", "totalLinesRemoved")):
        raise RouteError("Gemini reported filesystem modifications in a read-only route")
    warnings = payload.get("warnings", [])
    if not isinstance(warnings, list) or not all(isinstance(item, str) for item in warnings):
        raise RouteError("Malformed Gemini warning telemetry")
    if warnings:
        raise RouteError("Gemini stopped with warnings: " + "; ".join(warnings))
    return ParsedResponse(text=response, observed_models=sorted(models), tools=tools)

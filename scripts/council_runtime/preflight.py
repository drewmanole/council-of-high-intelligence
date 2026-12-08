"""Check local participant routes without sending provider requests."""

from __future__ import annotations

import concurrent.futures
import os
import re
import shutil
import sqlite3
import tempfile
import time
from pathlib import Path

from .common import RouteError, clean_environment, resolve_command, run_process
from .config import adapter_for
from .timeouts import auto_settings, resolved_participants, resolve_timeout, reset_stage_base, stage_plan
from .compatibility import CompatibilityError
from .capabilities import check_tokens, describe, effective_limits


def _node_version(kind: str, command: list[str], workspace: Path, env: dict[str, str]) -> str | None:
    executable = Path(command[0])
    if executable.name in {"node", "nodejs"}:
        node = str(executable)
    elif kind == "gemini":
        node = shutil.which("node", path=env["PATH"])
        if node is None:
            raise RouteError("Gemini requires Node.js 20 or later in the isolated environment")
    else:
        return None

    result = run_process([node, "--version"], cwd=workspace, env=env, timeout=15, max_output_bytes=16384)
    version = re.fullmatch(r"v(\d+)\.\d+\.\d+", result.stdout.strip())
    if result.status != "ok" or version is None:
        raise RouteError("Cannot verify the Node.js version in the isolated environment")
    if kind == "gemini" and int(version[1]) < 20:
        raise RouteError("Gemini requires Node.js 20 or later in the isolated environment")
    return version[0]


def _check(participant: dict, root: Path, source_env: dict[str, str]) -> dict:
    kind = participant["type"]
    checks = {}
    record = {"participant_id": participant["id"], "type": kind, "model": participant["model"],
              "auth_mode": participant["auth"]["mode"], "provider_authorization": "not_checked",
              "status": "unavailable", "checks": checks}
    check = "isolated_workspace"
    try:
        workspace, state = root / "workspace", root / "private"
        workspace.mkdir(parents=True, mode=0o700)
        state.mkdir(mode=0o700)
        selected = dict(participant)
        command = None
        if kind != "openai-compatible":
            check = "executable"
            try:
                command = resolve_command(participant["command"], node_launcher=kind != "codex_exec")
            except RouteError:
                raise RouteError("Cannot resolve the selected CLI executable or its interpreter") from None
            selected["command"] = command
            checks["executable"] = "available"

        check = "isolated_environment"
        env = clean_environment(state, command)
        if command is not None:
            check = "node_version"
            node_version = _node_version(kind, command, workspace, env)
            if node_version is not None:
                checks["node_version"] = node_version

        check = "route_preparation"
        adapter = adapter_for(participant)
        if getattr(adapter, "CONTRACT_STATUS", None):
            checks["policy_contract"] = adapter.CONTRACT_STATUS
        # Use the collection route. Compatibility probes use fixture data and a
        # loopback server. Never execute the prepared provider command here.
        prepared = adapter.prepare(selected, 1, workspace, state, env, source_env)
        record["capabilities"] = describe(participant, prepared.metadata)
        check = "input_token_budget"
        check_tokens(participant, participant.get("limits", {}), "")
        if prepared.credential_expires_at is not None:
            record["credential_expires_at"] = prepared.credential_expires_at
        if command is not None:
            checks["cli_version"] = prepared.metadata.get("version")
        for field in ("binary_sha256", "command_sha256", "compatibility", "warnings"):
            if field in prepared.metadata:
                checks[field] = prepared.metadata[field]
        web_search = participant.get("web_search", False)
        web_tools = {"opencode": ["webfetch", "websearch"], "antigravity": ["search_web"],
                     "codex_exec": ["web_search"]}.get(kind, []) if web_search else []
        checks["web_search"] = web_search
        checks["web_tools"] = web_tools
        checks["first_opinion_tools"] = sorted(set(getattr(adapter, "READ_TOOLS", ())) | set(web_tools))
        if kind == "antigravity":
            checks["authorization_source"] = "profile_available_locally"
            checks["peer_review_tool_execution"] = "managed_hook_scoped" if web_search else "denied_by_managed_hook"
        elif kind == "codex_exec":
            checks["authorization_source"] = "chatgpt_login_available_locally"
            checks["peer_review_tool_execution"] = "hosted_web_only" if web_search else "environment_disabled"
        else:
            checks["authorization_source"] = "available_locally"
            checks["peer_review_tools"] = web_tools
        record["status"] = "ready"
    except RouteError as error:
        if isinstance(error, CompatibilityError):
            checks.update(error.metadata)
            checks["cli_version"] = checks.pop("version")
        record.update(failed_check=check, error=str(error))
    except Exception:
        record.update(failed_check=check, error="Cannot complete the local route check")
    return record


def preflight(config: dict, source_env: dict[str, str] | None = None, *, timeout_override=None,
              auto_override=None, max_extensions_override=None, mode="architecture", session_overrides=None) -> dict:
    """Return local readiness for each participant in a validated configuration."""
    environment = dict(os.environ) if source_env is None else source_env
    participants = resolved_participants(config, timeout_override)
    participants = [dict(participant, limits=effective_limits(config.get("limits", {}), participant))
                    for participant in participants]
    settings = auto_settings(config, timeout_override, auto_override, max_extensions_override)
    warnings = []
    try:
        plans = {str(stage): stage_plan(config, participants, stage, mode, settings) for stage in (1, 2)}
    except (OSError, sqlite3.Error, ValueError):
        settings["learn_from_history"] = False
        warnings.append("Latency history is unavailable. The configured base remains in use.")
        plans = {str(stage): stage_plan(config, participants, stage, mode, settings) for stage in (1, 2)}
    with tempfile.TemporaryDirectory(prefix="council-preflight-") as temporary:
        with concurrent.futures.ThreadPoolExecutor(max_workers=len(participants)) as executor:
            root = Path(temporary)
            checks = [executor.submit(_check, participant, root / participant["id"], environment)
                      for participant in participants]
            reports = [check.result() for check in checks]
    expiries = [report.pop("credential_expires_at") for report in reports if "credential_expires_at" in report]
    for plan in plans.values():
        if (plan["base_seconds"] > plan["configured_seconds"]
                and any(time.time() + plan["base_seconds"] + 60 >= expiry for expiry in expiries)):
            reset_stage_base(plan, plan["configured_seconds"], settings)
            plan["reason"] = "credential_lifetime"
    for report, participant in zip(reports, participants):
        value, source = resolve_timeout(config, participant, timeout_override)
        report.update(timeout_seconds=value, timeout_source=source)
        report["effective_limits"] = participant["limits"]
    ready = sum(report["status"] == "ready" for report in reports)
    status = "ready" if ready == len(reports) else "partial" if ready else "unavailable"
    return {"status": status, "participants": reports, "provider_calls": 0,
            "automatic": settings, "stages": plans, "warnings": warnings, "mode": mode,
            "overflow_policy": config.get("overflow_policy", "continue_partial"),
            "session_overrides": session_overrides, "stage2_input_size": "unknown_until_stage1_finishes"}

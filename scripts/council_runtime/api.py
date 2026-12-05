"""Explicit OpenAI-compatible HTTP route, with supplied context only."""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from urllib.parse import urlsplit

from .common import ParsedResponse, PreparedCommand, RouteError, check_cancelled, write_private


def validate(participant: dict) -> None:
    endpoint = participant.get("base_url", "")
    parsed = urlsplit(endpoint)
    loopback = parsed.scheme == "http" and parsed.hostname in {"127.0.0.1", "localhost", "::1"}
    if (parsed.scheme != "https" and not (loopback and participant.get("allow_http_loopback") is True)) or not parsed.hostname:
        raise RouteError("API base_url must use HTTPS (explicit loopback HTTP is allowed for local tests)")
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise RouteError("API base_url must not contain credentials, a query, or a fragment")
    auth = participant.get("auth", {})
    if set(auth) != {"mode", "env"} or auth["mode"] != "env" or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", auth["env"]):
        raise RouteError("API auth requires exactly mode=env and an environment variable name")
    if "command" in participant or "version" in participant:
        raise RouteError("API participants use base_url, not a CLI command/version")
    if type(participant.get("max_tokens", 4096)) is not int or not 1 <= participant.get("max_tokens", 4096) <= 131072:
        raise RouteError("max_tokens must be between 1 and 131072")


def prepare(participant: dict, stage: int, workspace: Path, state: Path,
            base_env: dict[str, str], source_env: dict[str, str], *, cancel_event=None) -> PreparedCommand:
    check_cancelled(cancel_event)
    validate(participant)
    key = source_env.get(participant["auth"]["env"], "")
    if not isinstance(key, str) or not key.strip():
        raise RouteError(f"Missing API credential environment variable: {participant['auth']['env']}")
    if any(character in key for character in "\x00\r\n"):
        raise RouteError("The selected API credential contains a forbidden character")
    env = dict(base_env)
    env["COUNCIL_API_KEY"] = key
    request = {"url": participant["base_url"].rstrip("/") + "/chat/completions",
               "model": participant["model"], "max_tokens": participant.get("max_tokens", 4096),
               "timeout": participant.get("timeout_seconds", 240)}
    request_path = state / "api-request.json"
    write_private(request_path, json.dumps(request))
    return PreparedCommand(
        [sys.executable, "-I", str(Path(__file__).with_name("api_worker.py")), str(request_path)],
        env, workspace,
        {"method": "POST", "endpoint": request["url"], "model": participant["model"],
         "auth_mode": "env", "auth_env": participant["auth"]["env"],
         "context_scope": "supplied_materials_only", "tools": [], "redirects": "denied",
         "retries": 0, "fallback": "disabled"}, [key],
    )


def parse(stdout: str, expected_model: str, stage: int) -> ParsedResponse:
    try:
        result = json.loads(stdout)
        if not isinstance(result, dict):
            raise RouteError("API response must be a JSON object")
        if result.get("error"):
            raise RouteError("API returned an error response")
        if result.get("model") != expected_model:
            raise RouteError("API response model does not match the explicitly requested model")
        choices = result["choices"]
        if not isinstance(choices, list) or len(choices) != 1:
            raise RouteError("API must return exactly one choice")
        choice = choices[0]
        if not isinstance(choice, dict):
            raise RouteError("API choice must be an object")
        if choice.get("finish_reason") != "stop":
            raise RouteError("API response did not finish normally (truncation/tool call/filter)")
        message = choice["message"]
        if not isinstance(message, dict):
            raise RouteError("API message must be an object")
        if message.get("tool_calls") or message.get("function_call"):
            raise RouteError("API tools are forbidden in the supplied-context route")
        text = message["content"]
        if not isinstance(text, str) or not text.strip():
            raise RouteError("API returned empty content")
        return ParsedResponse(text.strip(), [result["model"]])
    except (ValueError, TypeError, KeyError, IndexError, RecursionError):
        raise RouteError("Malformed API response") from None

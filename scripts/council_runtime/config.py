"""Small strict JSON configuration; no discovery, implicit seats or fallback."""

from __future__ import annotations

import importlib
import json
import re
from pathlib import Path
from urllib.parse import urlsplit

from .common import RouteError


ADAPTERS = {"opencode": "opencode", "gemini": "gemini", "antigravity": "antigravity",
            "codex_exec": "codex_exec", "openai-compatible": "api"}
COMMON_FIELDS = {"id", "type", "model", "auth", "timeout_seconds", "identity_aliases", "web_search"}
EXTRA_FIELDS = {
    "opencode": {"command", "version"},
    "gemini": {"command", "version"},
    "antigravity": {"command", "version"},
    "codex_exec": {"command", "version", "reasoning_effort"},
    "openai-compatible": {"base_url", "allow_http_loopback", "max_tokens"},
}


def adapter_for(participant: dict):
    return importlib.import_module("." + ADAPTERS[participant["type"]], __package__)


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise RouteError(f"Duplicate configuration key: {key}")
        result[key] = value
    return result


def _plain_string(value) -> bool:
    if not isinstance(value, str) or not value or any(ord(character) < 32 or ord(character) == 127 for character in value):
        return False
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _api_route(participant: dict) -> tuple:
    endpoint = participant.get("base_url")
    if not _plain_string(endpoint) or any(character.isspace() for character in endpoint):
        raise RouteError("API base_url must be an explicit URL string without whitespace")
    if "allow_http_loopback" in participant and not isinstance(participant["allow_http_loopback"], bool):
        raise RouteError("allow_http_loopback must be a boolean")
    tokens = participant.get("max_tokens", 4096)
    if isinstance(tokens, bool) or not isinstance(tokens, int) or not 1 <= tokens <= 131072:
        raise RouteError("max_tokens must be an integer between 1 and 131072")
    try:
        parsed = urlsplit(endpoint)
        port = parsed.port
    except ValueError:
        raise RouteError("API base_url has an invalid host or port") from None
    if port is not None and not 1 <= port <= 65535:
        raise RouteError("API base_url has an invalid port")
    # request construction strips trailing slashes. Hostnames are case-insensitive
    # and default ports do not make another provider/model route.
    default_port = 443 if parsed.scheme == "https" else 80
    return (parsed.scheme, parsed.hostname, port or default_port, parsed.path.rstrip("/"))


def load_config(path: Path) -> dict:
    try:
        config = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique_object,
                            parse_constant=lambda value: (_ for _ in ()).throw(RouteError("Non-finite JSON number")))
    except (OSError, ValueError) as exc:
        raise RouteError(f"Cannot read JSON configuration: {type(exc).__name__}") from None
    return validate_config(config)


def validate_config(config: dict) -> dict:
    """Validate programmatic input and return a configuration with limits."""
    if not isinstance(config, dict) or set(config) - {"schema_version", "participants", "chairman", "limits", "review_repair"}:
        raise RouteError("Unknown configuration fields")
    if type(config.get("schema_version")) is not int or config["schema_version"] != 1:
        raise RouteError("schema_version must be 1")
    if config.get("chairman", {"type": "codex-chat"}) != {"type": "codex-chat"}:
        raise RouteError("This minimal runtime supports chairman.type=codex-chat only")
    repair = config.get("review_repair", {"max_requests": 0})
    if (not isinstance(repair, dict) or set(repair) != {"max_requests"}
            or type(repair["max_requests"]) is not int or repair["max_requests"] not in (0, 1)):
        raise RouteError("review_repair must contain max_requests with the integer 0 or 1")
    participants = config.get("participants")
    if not isinstance(participants, list) or not 2 <= len(participants) <= 12:
        raise RouteError("Configure between 2 and 12 explicit participants")
    identifiers, routes = set(), set()
    for participant in participants:
        if not isinstance(participant, dict):
            raise RouteError("Each participant must be an object")
        kind = participant.get("type")
        if not isinstance(kind, str) or kind not in ADAPTERS:
            raise RouteError("Unsupported participant type. Select opencode, gemini, antigravity, codex_exec or openai-compatible.")
        if set(participant) - COMMON_FIELDS - EXTRA_FIELDS[kind]:
            raise RouteError(f"Unknown participant fields for {kind}")
        if type(participant.get("web_search", False)) is not bool:
            raise RouteError("web_search must be a boolean")
        if participant.get("web_search", False) and kind not in {"opencode", "antigravity", "codex_exec"}:
            raise RouteError("Web search requires an OpenCode, Antigravity, or Codex CLI route")
        pid = participant.get("id", "")
        if not isinstance(pid, str) or not re.fullmatch(r"[a-z][a-z0-9_-]{2,63}", pid) or pid in identifiers:
            raise RouteError("Participant ids must be distinct lowercase names (3-64 characters)")
        if pid == "chairman":
            raise RouteError("The current Codex chat uses the reserved id chairman")
        identifiers.add(pid)
        model = participant.get("model", "")
        if not _plain_string(model) or len(model) > 200 or any(x.isspace() for x in model):
            raise RouteError("Each participant needs an explicit model id")
        aliases = participant.get("identity_aliases", [])
        if not isinstance(aliases, list) or not all(_plain_string(alias) and alias.strip() for alias in aliases):
            raise RouteError("identity_aliases must be a list of nonempty UTF-8 strings without control characters")
        route = (kind, _api_route(participant) if kind == "openai-compatible" else "", model)
        if route in routes:
            raise RouteError("Duplicate model route: repeated personas do not create real model diversity")
        routes.add(route)
        timeout = participant.get("timeout_seconds", 240)
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not 0.05 <= timeout <= 3600:
            raise RouteError("timeout_seconds must be between 0.05 and 3600")
        if not isinstance(participant.get("auth"), dict) or not participant["auth"]:
            raise RouteError("Each participant needs an explicit auth object")
        if not all(_plain_string(value) for value in participant["auth"].values()):
            raise RouteError("Authentication fields must be nonempty strings naming a mode, environment variable, or credential location")
        for field in ("path", "credentials_file"):
            if field in participant["auth"]:
                path_value = participant["auth"][field]
                if not Path(path_value).is_absolute() and not path_value.startswith("~/"):
                    raise RouteError("Credential file paths must be absolute or start with ~/")
        if kind != "openai-compatible":
            command = participant.get("command")
            if not isinstance(command, list) or not command or not all(_plain_string(x) for x in command):
                raise RouteError("CLI command must be a nonempty argv array")
            if any(argument.startswith("-") for argument in command[1:]):
                raise RouteError("Command prefixes cannot contain CLI flags; the adapter owns routing and policy flags")
            if kind in {"opencode", "codex_exec"}:
                baseline = participant.get("version")
                if "version" in participant and (not isinstance(baseline, str) or not re.fullmatch(
                        r"\d+\.\d+\.\d+(?:-[A-Za-z0-9.-]+)?(?:\+[A-Za-z0-9.-]+)?", baseline)):
                    raise RouteError("The optional CLI version baseline must be a version string")
            elif not isinstance(participant.get("version"), str) or not re.fullmatch(
                    r"\d+\.\d+\.\d+", participant["version"]):
                raise RouteError("CLI version must be pinned to an exact stable version")
        try:
            adapter_for(participant).validate(participant)
        except (TypeError, ValueError, AttributeError):
            raise RouteError(f"Malformed {kind} route configuration") from None
    limits = config.get("limits", {})
    defaults = {"max_context_bytes": 1_000_000, "max_file_bytes": 2_000_000,
                "max_snapshot_bytes": 50_000_000, "max_output_bytes": 4 * 1024 * 1024}
    if not isinstance(limits, dict) or set(limits) - defaults.keys():
        raise RouteError("Unknown limits")
    normalized_limits = dict(limits)
    for name, default in defaults.items():
        value = normalized_limits.setdefault(name, default)
        if isinstance(value, bool) or not isinstance(value, int) or not 1024 <= value <= 100_000_000:
            raise RouteError(f"Invalid {name}; must be an integer between 1024 and 100000000")
    return dict(config, limits=normalized_limits, review_repair=dict(repair))

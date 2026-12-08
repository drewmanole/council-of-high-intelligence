"""Small strict JSON configuration; no discovery, implicit seats or fallback."""

from __future__ import annotations

import importlib
import copy
import json
import math
import re
from pathlib import Path
from urllib.parse import urlsplit

from .common import RouteError
from .timeouts import auto_settings, validate_timeout


ADAPTERS = {"opencode": "opencode", "gemini": "gemini", "antigravity": "antigravity",
            "codex_exec": "codex_exec", "openai-compatible": "api"}
COMMON_FIELDS = {"id", "type", "model", "auth", "timeout_seconds", "identity_aliases", "web_search", "limits"}
EXTRA_FIELDS = {
    "opencode": {"command", "version", "provider"},
    "gemini": {"command", "version"},
    "antigravity": {"command", "version"},
    "codex_exec": {"command", "version", "reasoning_effort"},
    "openai-compatible": {"base_url", "allow_http_loopback", "max_tokens"},
}
LIMIT_DEFAULTS = {"max_context_bytes": 1_000_000, "max_file_bytes": 2_000_000,
                  "max_snapshot_bytes": 50_000_000, "max_output_bytes": 4 * 1024 * 1024,
                  "max_prompt_bytes": None, "max_input_tokens": None}
PARTICIPANT_LIMITS = {"max_context_bytes", "max_prompt_bytes", "max_input_tokens", "max_output_bytes"}


def validate_limits(limits: dict, *, participant: bool = False) -> dict:
    allowed = PARTICIPANT_LIMITS if participant else LIMIT_DEFAULTS.keys()
    if not isinstance(limits, dict) or set(limits) - set(allowed):
        raise RouteError("Unknown participant limits" if participant else "Unknown limits")
    result = dict(limits) if participant else dict(LIMIT_DEFAULTS, **limits)
    for name, value in result.items():
        if name in {"max_prompt_bytes", "max_input_tokens"}:
            if value is not None and (type(value) is not int or value <= 0):
                raise RouteError(f"Invalid {name}; must be a positive integer or null")
        elif type(value) is not int or not 1024 <= value <= 100_000_000:
            raise RouteError(f"Invalid {name}; must be an integer between 1024 and 100000000")
    return result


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


def _model_route(participant: dict) -> tuple:
    kind = participant["type"]
    if kind == "openai-compatible":
        endpoint = _api_route(participant)
    elif kind == "opencode":
        provider = adapter_for(participant).provider_config(participant)
        url = urlsplit(provider["base_url"])
        endpoint = (provider["id"], provider["package"], url.scheme, url.hostname,
                    url.port or 443, url.path.rstrip("/"))
    else:
        endpoint = ""
    return kind, endpoint, participant["model"]


def _read_config_json(path: Path):
    def finite_float(text):
        value = float(text)
        if not math.isfinite(value):
            raise RouteError("Non-finite JSON number")
        return value

    try:
        config = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique_object,
                            parse_float=finite_float,
                            parse_constant=lambda value: (_ for _ in ()).throw(RouteError("Non-finite JSON number")))
    except (OSError, ValueError) as exc:
        raise RouteError(f"Cannot read JSON configuration: {type(exc).__name__}") from None
    return config


def load_config(path: Path) -> dict:
    return validate_config(_read_config_json(path))


def apply_session_config(config: dict, session: dict) -> dict:
    """Apply one launch's explicit changes without mutating either input."""
    if (not isinstance(session, dict)
            or set(session) - {"schema_version", "participants", "limits", "overflow_policy"}
            or type(session.get("schema_version")) is not int or session["schema_version"] != 1):
        raise RouteError("Session configuration requires schema_version 1 and known fields")
    if not isinstance(config, dict) or not isinstance(config.get("participants"), list):
        raise RouteError("The base configuration must contain explicit participants")
    result = copy.deepcopy(config)
    participants = result["participants"]
    if any(not isinstance(p, dict) or not isinstance(p.get("id"), str) for p in participants):
        raise RouteError("Base participants must have explicit ids")
    by_id = {p["id"]: index for index, p in enumerate(participants)}
    if len(by_id) != len(participants):
        raise RouteError("Base participant ids must be distinct")
    changes = session.get("participants", [])
    if not isinstance(changes, list):
        raise RouteError("Session participants must be a list of overrides")
    seen = set()
    for change in changes:
        if not isinstance(change, dict) or not isinstance(change.get("id"), str):
            raise RouteError("Each session participant needs an existing id")
        pid = change["id"]
        if pid not in by_id or pid in seen:
            raise RouteError("Session participant ids must be existing and distinct")
        seen.add(pid)
        previous = participants[by_id[pid]]
        if "type" in change and change["type"] != previous.get("type"):
            selected = copy.deepcopy(change)
        else:
            selected = dict(previous, **copy.deepcopy(change))
            if "limits" in change:
                if not isinstance(previous.get("limits", {}), dict):
                    raise RouteError("Base participant limits must be an object")
                selected["limits"] = {**previous.get("limits", {}),
                                      **validate_limits(change["limits"], participant=True)}
        participants[by_id[pid]] = selected
    if "limits" in session:
        validate_limits(session["limits"])
        if not isinstance(result.get("limits", {}), dict):
            raise RouteError("Base limits must be an object")
        result["limits"] = {**result.get("limits", {}), **session["limits"]}
    if "overflow_policy" in session:
        result["overflow_policy"] = session["overflow_policy"]
    return validate_config(result)


def load_session_config(base_path: Path, session_path: Path | None = None) -> tuple[dict, dict | None]:
    config = _read_config_json(base_path)
    if session_path is None:
        return validate_config(config), None
    session = _read_config_json(session_path)
    return apply_session_config(config, session), session


def validate_config(config: dict) -> dict:
    """Validate programmatic input and return a configuration with limits."""
    if not isinstance(config, dict) or set(config) - {"schema_version", "participants", "chairman", "limits", "review_repair", "timeout_seconds", "auto_timeout", "overflow_policy"}:
        raise RouteError("Unknown configuration fields")
    if type(config.get("schema_version")) is not int or config["schema_version"] != 1:
        raise RouteError("schema_version must be 1")
    if config.get("chairman", {"type": "codex-chat"}) != {"type": "codex-chat"}:
        raise RouteError("This minimal runtime supports chairman.type=codex-chat only")
    repair = config.get("review_repair", {"max_requests": 0})
    if (not isinstance(repair, dict) or set(repair) != {"max_requests"}
            or type(repair["max_requests"]) is not int or repair["max_requests"] not in (0, 1)):
        raise RouteError("review_repair must contain max_requests with the integer 0 or 1")
    if "timeout_seconds" in config:
        validate_timeout(config["timeout_seconds"])
    overflow_policy = config.get("overflow_policy", "continue_partial")
    if overflow_policy not in ("continue_partial", "require_all"):
        raise RouteError("overflow_policy must be continue_partial or require_all")
    participants = config.get("participants")
    if not isinstance(participants, list) or not 2 <= len(participants) <= 12:
        raise RouteError("Configure between 2 and 12 explicit participants")
    identifiers, routes = set(), set()
    normalized_participants = []
    for participant in participants:
        if not isinstance(participant, dict):
            raise RouteError("Each participant must be an object")
        participant = dict(participant)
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
        route = _model_route(participant)
        if route in routes:
            raise RouteError("Duplicate model route: repeated personas do not create real model diversity")
        routes.add(route)
        if "timeout_seconds" in participant:
            validate_timeout(participant["timeout_seconds"])
        if "limits" in participant:
            participant["limits"] = validate_limits(participant["limits"], participant=True)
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
            if "version" in participant:
                legacy_version = participant.pop("version")
                if not _plain_string(legacy_version) or not legacy_version.strip():
                    raise RouteError("The legacy CLI version field must be a nonempty string")
        try:
            adapter_for(participant).validate(participant)
        except (TypeError, ValueError, AttributeError):
            raise RouteError(f"Malformed {kind} route configuration") from None
        normalized_participants.append(participant)
    normalized_limits = validate_limits(config.get("limits", {}))
    auto_settings(config)
    return dict(config, participants=normalized_participants, limits=normalized_limits,
                review_repair=dict(repair), overflow_policy=overflow_policy)

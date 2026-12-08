"""Run one restricted Codex app-server turn over private stdio."""

from __future__ import annotations

import io
import json
import os
import re
import subprocess
import sys
from collections import deque
from itertools import islice
from pathlib import Path
from typing import BinaryIO

if __package__ in ("", None):
    # Isolated Python does not add this worker's script directory to sys.path.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from council_runtime.common import RouteError
from council_runtime.context import _read_beneath
from council_runtime.event_journal import EventJournal, JournalError


MAX_LINE = 8 * 1024 * 1024
MAX_STREAM = 24 * 1024 * 1024
MAX_SOURCE_BYTES = 100_000_000  # The upper limit for max_file_bytes.
MAX_SOURCE_CHUNK = 8192
MAX_SOURCE_LINES = 100
READ_TOOL = "read_material"
DISABLED_FEATURES = (
    "shell_tool", "unified_exec", "code_mode", "code_mode_host",
    "multi_agent", "multi_agent_v2", "apps", "hooks", "plugins", "remote_plugin",
    "browser_use", "computer_use", "skill_search", "sleep_tool", "tool_suggest",
    "standalone_web_search", "request_permissions_tool", "goals", "view_image", "image_generation",
    "default_mode_request_user_input",
)
STATUS_NOTIFICATIONS = {
    "account/updated", "account/rateLimits/updated", "thread/started",
    "thread/status/changed", "thread/tokenUsage/updated", "turn/moderationMetadata",
    "remoteControl/status/changed", "thread/settings/updated",
}
TURN_NOTIFICATIONS = {
    "turn/started", "turn/completed", "item/started", "item/completed",
    "item/agentMessage/delta", "item/reasoning/summaryTextDelta",
    "item/reasoning/summaryPartAdded", "item/reasoning/textDelta",
    "thread/compacted",
}
TEXT_ITEM_TYPES = {"userMessage", "agentMessage", "reasoning"}


class WorkerError(Exception):
    """Carry a fixed error code across the worker boundary."""

    def __init__(self, code: str, **details):
        super().__init__(code)
        self.error_code = {"policy": "policy_violation", "protocol": "protocol_error"}.get(code, code)
        self.error_details = safe_details(details)


def safe_details(details: dict) -> dict:
    """Keep diagnostic names. Do not keep provider payloads."""
    result = {}
    for key, value in details.items():
        if not isinstance(value, str) or value.startswith(("eyJ", "sk", "ghp", "gho", "github")):
            continue
        allowed = False
        if key == "phase":
            allowed = value in {"initialize", "thread/start", "turn/start", "collect", "worker"}
        elif key == "method":
            allowed = len(value) <= 80 and re.fullmatch(r"[a-z][A-Za-z]{0,31}(?:/[a-z][A-Za-z]{0,31}){1,2}", value)
        elif key == "item_type":
            allowed = re.fullmatch(r"[a-z][A-Za-z]{0,31}", value)
        elif key == "check":
            allowed = re.fullmatch(r"[a-z][a-z_]{0,47}", value)
        elif key == "tool":
            allowed = value in {READ_TOOL, "exec_command", "shell_command", "unified_exec", "apply_patch",
                                "write_file", "web_search"}
        if allowed:
            result[key] = value
    return result


def _valid_model(value) -> bool:
    if (not isinstance(value, str) or not 0 < len(value) <= 200
            or any(character.isspace() or ord(character) < 32 or ord(character) == 127 for character in value)):
        return False
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _valid_effort(value) -> bool:
    return _valid_model(value)


def _read_tool() -> dict:
    return {
        "type": "function",
        "name": READ_TOOL,
        "description": "Read lines from a selected Council source. Use the returned next values to continue.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "source_id": {"type": "string", "description": "The source ID from the Council prompt."},
                "start_line": {"type": "integer", "minimum": 1, "description": "The first line. Default: 1."},
                "line_count": {"type": "integer", "minimum": 1, "maximum": MAX_SOURCE_LINES},
                "byte_offset": {"type": "integer", "minimum": 0,
                                "description": "Use the byte offset from a previous next value."},
            },
            "required": ["source_id"],
            "additionalProperties": False,
        },
    }


def _source_excerpt(data: bytes, start: int, count: int, offset: int) -> tuple[dict, dict]:
    if start > len(data) + 1:
        raise ValueError
    lines = islice(io.BytesIO(data), start - 1, start - 1 + count + 1)
    content = bytearray()
    first_complete = last_complete = None
    position = start
    next_offset = 0
    has_next = False
    for line in lines:
        if position == start + count:
            has_next = True
            break
        if offset >= len(line) or line[offset] & 0xC0 == 0x80:
            raise ValueError
        segment = line[offset:]
        remaining = MAX_SOURCE_CHUNK - len(content)
        if len(segment) > remaining:
            has_next = True
            next_offset = offset
            if not content:
                # Keep the end of the fragment on a UTF-8 character boundary.
                while segment[remaining] & 0xC0 == 0x80:
                    remaining -= 1
                content.extend(segment[:remaining])
                next_offset += remaining
            break
        content.extend(segment)
        if offset == 0:
            first_complete = position if first_complete is None else first_complete
            last_complete = position
        position += 1
        offset = 0
    if not content and (data or start != 1 or offset):
        raise ValueError
    result = {
        "start_line": start,
        "text": content.decode("utf-8"),
        "next": {"start_line": position, "line_count": count, "byte_offset": next_offset} if has_next else None,
    }
    coverage = {} if first_complete is None else {"start_line": first_complete, "end_line": last_complete}
    return result, coverage


def _read_source(arguments, files: dict[str, str]) -> tuple[dict, dict | None, bool]:
    source_id = arguments.get("source_id") if isinstance(arguments, dict) else None
    if not isinstance(source_id, str) or source_id not in files:
        return {"error": "Select a source ID from the Council prompt."}, None, False
    event = {"source_id": source_id, "status": "failed"}
    start = arguments.get("start_line", 1)
    count = arguments.get("line_count", MAX_SOURCE_LINES)
    offset = arguments.get("byte_offset", 0)
    if (set(arguments) - {"source_id", "start_line", "line_count", "byte_offset"}
            or type(start) is not int or start < 1
            or type(count) is not int or not 1 <= count <= MAX_SOURCE_LINES
            or type(offset) is not int or offset < 0):
        return {"error": "Supply a valid line range or use the previous next value."}, event, False
    try:
        data = _read_beneath(Path.cwd(), files[source_id], MAX_SOURCE_BYTES)
        excerpt, coverage = _source_excerpt(data, start, count, offset)
    except (OSError, RouteError, ValueError, OverflowError):
        return {"error": "Cannot read the selected source range."}, event, False
    return {"source_id": source_id, **excerpt}, {**event, "status": "completed", **coverage}, True


def _provider_error(error) -> WorkerError:
    """Classify diagnostics without copying provider text to the report."""
    info = error.get("codexErrorInfo") if isinstance(error, dict) else None
    data = json.dumps(error).casefold()
    if info == "modelNotFound" or any(
        marker in data for marker in ("model_not_found", "model_not_in_accessible_catalog")
    ):
        return WorkerError("unavailable", check="provider_error")
    if info in ("usageLimitExceeded", "rateLimitExceeded", "sessionBudgetExceeded") or any(
        marker in data for marker in ("quota", "rate limit", "usage_limit_reached")
    ):
        return WorkerError("quota", check="provider_error")
    if any(marker in data for marker in ("unauthorized", "not logged in", "authentication", "token_expired")):
        return WorkerError("account", check="provider_error")
    return WorkerError("protocol", check="provider_error")


def _object(value) -> dict:
    if not isinstance(value, dict):
        raise WorkerError("protocol")
    return value


def _identifier(value) -> str:
    if not isinstance(value, str) or not value:
        raise WorkerError("protocol")
    return value


def _unique(pairs: list[tuple]) -> dict:
    unique = {}
    for key, value in pairs:
        if key in unique:
            raise WorkerError("protocol")
        unique[key] = value
    return unique


def _constant(_value: str):
    raise WorkerError("protocol")


class _Rpc:
    def __init__(self, incoming: BinaryIO, outgoing: BinaryIO, journal: EventJournal | None = None):
        self.incoming = incoming
        self.outgoing = outgoing
        self.remaining = MAX_STREAM
        self.turn_events: deque[dict] = deque()
        self.journal = journal
        self.phase = "initialize"
        self.last_message: dict = {}
        self.expected_settings: dict | None = None

    def record(self, kind: str, data: dict) -> None:
        if self.journal is not None:
            self.journal.append(kind, data)

    def send(self, method: str, params: dict | None = None, request_id: int | None = None) -> None:
        message = {"method": method}
        if params is not None:
            message["params"] = params
        if request_id is not None:
            message["id"] = request_id
        self._write(message)

    def _write(self, message: dict) -> None:
        self.outgoing.write(json.dumps(message, ensure_ascii=False).encode("utf-8") + b"\n")
        self.outgoing.flush()

    def tool_result(self, request_id: int | str, content: dict, success: bool) -> None:
        self._write({
            "id": request_id,
            "result": {
                "contentItems": [{"type": "inputText", "text": json.dumps(content, ensure_ascii=False)}],
                "success": success,
            },
        })

    def receive(self) -> dict:
        line = self.incoming.readline(min(MAX_LINE, self.remaining) + 1)
        self.remaining -= len(line)
        if not line.endswith(b"\n") or len(line) > MAX_LINE or self.remaining < 0:
            raise WorkerError("protocol", phase=self.phase, check="stream_boundary")
        try:
            self.last_message = _object(json.loads(line.decode("utf-8"), object_pairs_hook=_unique,
                                                  parse_constant=_constant))
        except (ValueError, UnicodeError, RecursionError):
            raise WorkerError("protocol", phase=self.phase, check="message_json") from None
        return self.last_message

    def notification(self, message: dict, *, file_mode: bool = False, web_search: bool = False) -> tuple[str, dict]:
        if "id" in message:
            # Tool requests go through the active turn's source policy.
            raise WorkerError("policy", phase=self.phase, method=message.get("method"), check="server_request")
        method = message.get("method")
        params = _object(message.get("params", {}))
        if method == "error":
            raise _provider_error(params.get("error"))
        if not isinstance(method, str):
            raise WorkerError("protocol")
        if method not in STATUS_NOTIFICATIONS and method not in TURN_NOTIFICATIONS and not (
            file_mode and method == "serverRequest/resolved"
        ):
            raise WorkerError("unsupported_event", phase=self.phase, method=method, check="notification_method")
        if method == "remoteControl/status/changed" and (
            params.get("status") != "disabled" or params.get("environmentId") is not None
        ):
            raise WorkerError("policy")
        if method == "thread/settings/updated":
            self._check_settings(params)
        if method in {"item/started", "item/completed"}:
            try:
                _check_item(params.get("item"), file_mode, web_search)
            except WorkerError as exc:
                exc.error_details.update(safe_details({"phase": self.phase, "method": method}))
                raise
        return method, params

    def _check_settings(self, params: dict) -> None:
        expected = self.expected_settings
        settings = _object(params.get("threadSettings"))
        mode = _object(settings.get("collaborationMode"))
        mode_settings = _object(mode.get("settings"))
        if (expected is None or params.get("threadId") != expected["threadId"]
                or any(settings.get(key) != expected[key] for key in ("model", "modelProvider", "effort", "cwd"))
                or settings.get("environments") != [] or settings.get("approvalPolicy") != "never"
                or settings.get("disabledPluginIds") != []
                or settings.get("sandboxPolicy") != {"type": "readOnly", "networkAccess": False}
                or mode.get("mode") != "default" or mode_settings.get("model") != expected["model"]
                or mode_settings.get("reasoning_effort") != expected["effort"]):
            raise WorkerError("policy", phase=self.phase, method="thread/settings/updated", check="session_settings")

    def request(self, request_id: int, method: str, params: dict, *, file_mode: bool = False, web_search: bool = False) -> dict:
        self.phase = method
        self.send(method, params, request_id)
        while True:
            message = self.receive()
            if "method" in message:
                if file_mode and method == "turn/start" and "id" in message and message["method"] == "item/tool/call":
                    self.turn_events.append(message)
                    continue
                name, _ = self.notification(message, file_mode=file_mode, web_search=web_search)
                if name in TURN_NOTIFICATIONS or name == "serverRequest/resolved":
                    if method != "turn/start":
                        raise WorkerError("protocol")
                    self.turn_events.append(message)
                continue
            if type(message.get("id")) is not int or message["id"] != request_id:
                raise WorkerError("protocol", phase=self.phase, check="request_id")
            if "error" in message:
                raise _provider_error(message["error"])
            return _object(message.get("result"))


def _web_event(item: dict) -> dict:
    if not isinstance(item, dict) or item.get("type") != "webSearch":
        raise ValueError("Invalid web search event.")
    if not isinstance(item.get("id"), str) or not item["id"] or not isinstance(item.get("query"), str):
        raise ValueError("Invalid web search event.")
    action = item.get("action")
    if action is not None:
        fields = {"search": {"type", "query", "queries"}, "openPage": {"type", "url"},
                  "findInPage": {"type", "url", "pattern"}, "other": {"type"}}
        if not isinstance(action, dict) or action.get("type") not in fields or set(action) - fields[action["type"]]:
            raise ValueError("Invalid web search action.")
        for name, value in action.items():
            if name == "queries":
                if value is not None and (not isinstance(value, list) or not all(isinstance(q, str) for q in value)):
                    raise ValueError("Invalid web search queries.")
            elif value is not None and not isinstance(value, str):
                raise ValueError("Invalid web search action value.")
    return {"tool": "web_search", "id": item["id"], "status": "completed",
            "query": item["query"], "action": action}


def _check_item(value, file_mode: bool = False, web_search: bool = False) -> dict:
    item = _object(value)
    kind = item.get("type")
    if kind == "contextCompaction":
        try:
            item_id = _identifier(item.get("id"))
        except WorkerError:
            raise WorkerError("protocol", item_type=kind, check="compaction_id") from None
        # This passive item can have new metadata. It grants no tool access.
        return {"id": item_id, "type": kind}
    if web_search and kind == "webSearch":
        try:
            _web_event(item)
        except ValueError:
            raise WorkerError("protocol") from None
        return item
    if (file_mode and kind == "dynamicToolCall" and item.get("tool") == READ_TOOL
            and item.get("namespace") is None and not item.get("questions")):
        return item
    if not isinstance(kind, str):
        raise WorkerError("protocol", check="item_type")
    if kind not in TEXT_ITEM_TYPES or item.get("questions"):
        forbidden = {"commandExecution", "fileChange", "mcpToolCall", "dynamicToolCall", "webSearch",
                     "imageGeneration", "collabAgentToolCall"}
        code = "policy" if kind in forbidden or item.get("questions") else "unsupported_event"
        raise WorkerError(code, item_type=kind, tool=item.get("tool"), check="item_type")
    return item


def _turn_items(turn: dict, file_mode: bool = False, web_search: bool = False) -> list[dict]:
    items = turn.get("items")
    if not isinstance(items, list):
        raise WorkerError("protocol", check="turn_items")
    return [_check_item(item, file_mode, web_search) for item in items]


def _review_schema() -> dict:
    def structure(properties: dict) -> dict:
        return {"type": "object", "properties": properties, "required": list(properties),
                "additionalProperties": False}

    string = {"type": "string"}
    labels = {"type": "array", "items": string}
    return structure({
        "ranked_critiques": {"type": "array", "items": structure({"label": string, "assessment": string})},
        "disagreements": {"type": "array", "items": structure({
            "labels": labels, "issue": string, "evidence_needed": string,
        })},
    })


def _collect(rpc: _Rpc, thread_id: str, turn_id: str,
             source_files: dict[str, str] | None, web_search: bool = False) -> tuple[str, list[dict], list[dict]]:
    final = None
    file_mode = source_files is not None
    calls: dict[str, dict] = {}
    responses: dict[str, bool] = {}
    completed_calls: set[str] = set()
    requests: set[int | str] = set()
    reads: list[dict] = []
    web_events: dict[str, dict] = {}
    compactions: set[tuple[str, str, str]] = set()
    pending_compactions: set[str] = set()
    completed_compactions: set[str] = set()
    legacy_compaction = False
    rpc.phase = "collect"
    while True:
        message = rpc.turn_events.popleft() if rpc.turn_events else rpc.receive()
        if file_mode and message.get("method") == "item/tool/call" and "id" in message:
            params = _object(message.get("params"))
            request_id = message["id"]
            call_id = _identifier(params.get("callId"))
            if (params.get("threadId") != thread_id or params.get("turnId") != turn_id
                    or params.get("tool") != READ_TOOL or params.get("namespace") is not None
                    or call_id not in calls or call_id in responses
                    or params.get("arguments") != calls[call_id]["arguments"]
                    or not (type(request_id) is int or isinstance(request_id, str) and request_id)
                    or request_id in requests):
                raise WorkerError("policy", phase="collect", method="item/tool/call",
                                  tool=params.get("tool"), check="active_read_request")
            content, read, success = _read_source(params["arguments"], source_files)
            if read:
                reads.append(read)
                rpc.record("read", read)
            rpc.tool_result(request_id, content, success)
            requests.add(request_id)
            responses[call_id] = success
            continue
        method, params = rpc.notification(message, file_mode=file_mode, web_search=web_search)
        if method in STATUS_NOTIFICATIONS:
            continue
        if params.get("threadId") != thread_id:
            raise WorkerError("protocol", phase="collect", method=method, check="thread_id")
        if method == "thread/compacted":
            if params.get("turnId") != turn_id:
                raise WorkerError("protocol", phase="collect", method=method, check="turn_id")
            if not legacy_compaction:
                rpc.record("compaction", {"status": "completed", "method": method})
                legacy_compaction = True
            pending_compactions.clear()
            continue
        if method == "serverRequest/resolved":
            request_id = params.get("requestId")
            if type(request_id) not in (int, str) or request_id not in requests:
                raise WorkerError("policy")
            continue
        if method in {"turn/completed", "turn/started"}:
            turn = _object(params.get("turn"))
            if turn.get("id") != turn_id:
                raise WorkerError("protocol")
            items = _turn_items(turn, file_mode, web_search)
            if method == "turn/started":
                continue
            if turn.get("status") != "completed" or turn.get("error") is not None:
                raise _provider_error(turn.get("error"))
            if final is None or set(calls) != completed_calls:
                raise WorkerError("protocol")
            final_id, text = final
            for item in items:
                if item["type"] == "contextCompaction":
                    if item["id"] not in completed_compactions:
                        rpc.record("compaction", {"id": item["id"], "status": "completed", "method": method})
                        completed_compactions.add(item["id"])
                    pending_compactions.discard(item["id"])
                if item["type"] == "webSearch":
                    observed = _web_event(item)
                    if web_events.get(observed["id"]) != observed:
                        raise WorkerError("protocol")
                if item["type"] == "dynamicToolCall" and item.get("id") not in completed_calls:
                    raise WorkerError("policy")
                if (item["type"] == "agentMessage" and item.get("phase") in (None, "final_answer")
                        and (item.get("id"), item.get("text")) != (final_id, text)):
                    raise WorkerError("protocol")
            for item_id in sorted(pending_compactions):
                rpc.record("compaction", {"id": item_id, "status": "incomplete", "method": method})
            return text.strip(), reads, list(web_events.values())
        if params.get("turnId") != turn_id:
            raise WorkerError("protocol", phase="collect", method=method, check="turn_id")
        if method in {"item/started", "item/completed"}:
            item = _check_item(params["item"], file_mode, web_search)
            if item["type"] == "contextCompaction":
                status = "started" if method == "item/started" else "completed"
                observation = (item["id"], status, method)
                if observation not in compactions:
                    rpc.record("compaction", {"id": item["id"], "method": method, "status": status})
                    compactions.add(observation)
                if status == "completed":
                    completed_compactions.add(item["id"])
                    pending_compactions.discard(item["id"])
                elif item["id"] not in completed_compactions:
                    pending_compactions.add(item["id"])
                continue
            if item["type"] == "dynamicToolCall":
                call_id = _identifier(item.get("id"))
                if method == "item/started":
                    if call_id in calls or item.get("status") != "inProgress" or "arguments" not in item:
                        raise WorkerError("policy")
                    calls[call_id] = item
                else:
                    if (call_id not in responses or call_id in completed_calls
                            or item.get("arguments") != calls[call_id]["arguments"]
                            or item.get("status") not in ("completed", "failed")
                            or item.get("success") not in (None, responses[call_id])):
                        raise WorkerError("policy")
                    completed_calls.add(call_id)
                continue
        if method != "item/completed":
            continue
        if item["type"] == "webSearch":
            observed = _web_event(item)
            if observed["id"] in web_events:
                raise WorkerError("protocol")
            web_events[observed["id"]] = observed
            rpc.record("web", observed)
            continue
        if item["type"] != "agentMessage" or item.get("phase") in ("commentary", "partial_answer"):
            continue
        if item.get("phase") not in (None, "final_answer"):
            raise WorkerError("protocol")
        item_id = _identifier(item.get("id"))
        text = item.get("text")
        if final is not None or not isinstance(text, str) or not text.strip():
            raise WorkerError("protocol")
        final = (item_id, text)


def _collect_turn(rpc: _Rpc, prompt: str, model: str, effort: str, stage: int,
            source_files: dict[str, str] | None = None, web_search: bool = False, *,
            _model_provider: str = "openai") -> dict:
    rpc.request(1, "initialize", {
        "clientInfo": {"name": "council", "version": "1"},
        "capabilities": {"experimentalApi": True},
    })
    rpc.send("initialized")
    thread_response = rpc.request(2, "thread/start", {
        "model": model, "modelProvider": _model_provider, "environments": [],
        "sandbox": "read-only", "approvalPolicy": "never", "ephemeral": True,
        "allowProviderModelFallback": False,
        "dynamicTools": [_read_tool()] if source_files is not None else [],
        "cwd": str(Path.cwd()),
    })
    if (thread_response.get("model") != model or thread_response.get("modelProvider") != _model_provider
            or thread_response.get("reasoningEffort") != effort):
        raise WorkerError("unavailable")
    sandbox = _object(thread_response.get("sandbox"))
    if (sandbox.get("type") != "readOnly" or sandbox.get("networkAccess", False) is not False
            or thread_response.get("approvalPolicy") != "never"
            or thread_response.get("instructionSources") != []
            or thread_response.get("cwd") not in (str(Path.cwd()), str(Path.cwd().resolve()))):
        raise WorkerError("policy", phase="thread/start", check="sandbox_config")
    thread_id = _identifier(_object(thread_response.get("thread")).get("id"))
    rpc.expected_settings = {"threadId": thread_id, "model": model, "modelProvider": _model_provider,
                             "effort": effort, "cwd": thread_response["cwd"]}
    params = {
        "threadId": thread_id, "model": model, "effort": effort, "environments": [],
        "collaborationMode": {"mode": "default", "settings": {"model": model, "reasoning_effort": effort,
                                                               "developer_instructions": None}},
        "input": [{"type": "text", "text": prompt, "text_elements": []}],
    }
    if stage == 2:
        params["outputSchema"] = _review_schema()
    file_mode = source_files is not None
    turn = _object(rpc.request(3, "turn/start", params, file_mode=file_mode, web_search=web_search).get("turn"))
    turn_id = _identifier(turn.get("id"))
    _turn_items(turn, file_mode, web_search)
    text, reads, web_events = _collect(rpc, thread_id, turn_id, source_files, web_search)
    result = {"model": model, "reasoning_effort": effort, "text": text}
    if file_mode:
        result["source_reads"] = reads
    if web_search:
        result["web_events"] = web_events
    return result


def collect(rpc: _Rpc, prompt: str, model: str, effort: str, stage: int,
            source_files: dict[str, str] | None = None, web_search: bool = False, *,
            _model_provider: str = "openai") -> dict:
    try:
        return _collect_turn(rpc, prompt, model, effort, stage, source_files, web_search,
                             _model_provider=_model_provider)
    except WorkerError as exc:
        params = rpc.last_message.get("params")
        item = params.get("item") if isinstance(params, dict) else None
        details = safe_details({"phase": rpc.phase, "method": rpc.last_message.get("method"),
                                "item_type": item.get("type") if isinstance(item, dict) else None,
                                "tool": item.get("tool") if isinstance(item, dict) else None})
        exc.error_details = {"check": "response_shape", **details, **exc.error_details}
        raise


def server_command(binary: str, web_search: bool, effort: str = "high") -> list[str]:
    if not _valid_effort(effort):
        raise WorkerError("policy")
    argv = [
        binary, "app-server", "--stdio", "--strict-config",
        "-c", 'forced_login_method="chatgpt"', "-c", 'cli_auth_credentials_store="file"',
        "-c", 'web_search="live"' if web_search else 'web_search="disabled"',
        "-c", "model_reasoning_effort=" + json.dumps(effort),
    ]
    for feature in DISABLED_FEATURES:
        argv.extend(["--disable", feature])
    return argv


def run(binary: str, model: str, effort: str, stage: int, prompt: str,
        source_files: dict[str, str] | None = None, web_search: bool = False, *,
        journal: EventJournal | None = None) -> dict:
    argv = server_command(binary, web_search, effort)
    with subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL) as process:
        try:
            return collect(_Rpc(process.stdout, process.stdin, journal), prompt, model, effort, stage, source_files, web_search)
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()


def main() -> int:
    journal = None
    try:
        binary, model, effort, raw_stage, *source_manifest = sys.argv[1:]
        web_search = bool(source_manifest and source_manifest[0] == "--web-search")
        if web_search:
            source_manifest.pop(0)
        if (not Path(binary).is_absolute() or not _valid_model(model)
                or not _valid_effort(effort) or raw_stage not in ("1", "2") or len(source_manifest) > 1):
            raise WorkerError("policy")
        event_path = os.environ.get("COUNCIL_CODEX_EVENT_LOG")
        if event_path:
            journal = EventJournal(Path(event_path), int(os.environ["COUNCIL_CODEX_EVENT_LIMIT"]),
                                   os.environ["COUNCIL_CODEX_PARTICIPANT_ID"], int(raw_stage))
        source_files = None
        if source_manifest:
            manifest = Path(source_manifest[0])
            if not manifest.is_absolute() or manifest.is_symlink() or manifest.stat().st_size > MAX_LINE:
                raise WorkerError("policy")
            source_files = _object(json.loads(manifest.read_text(encoding="utf-8"), object_pairs_hook=_unique))
            if not source_files or any(not isinstance(path, str) for path in source_files.values()):
                raise WorkerError("policy")
        prompt = sys.stdin.buffer.read(MAX_LINE + 1)
        if len(prompt) > MAX_LINE or not prompt.strip():
            raise WorkerError("protocol")
        result = run(binary, model, effort, int(raw_stage), prompt.decode("utf-8"), source_files, web_search,
                     journal=journal)
        print(json.dumps(result, ensure_ascii=True))
    except WorkerError as exc:
        return _failure(exc, journal)
    except JournalError as exc:
        print(json.dumps({"error_code": exc.code, "error_details": safe_details(exc.details)}), file=sys.stderr)
        return 1
    except (OSError, ValueError, RecursionError, KeyError):
        return _failure(WorkerError("protocol", check="worker_input"), journal)
    return 0


def _failure(exc: WorkerError, journal: EventJournal | None) -> int:
    diagnostic = {"error_code": exc.error_code, "error_details": exc.error_details}
    if journal is not None:
        try:
            journal.append("failure", diagnostic)
        except JournalError as error:
            diagnostic = {"error_code": error.code, "error_details": safe_details(error.details)}
    print(json.dumps(diagnostic), file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())

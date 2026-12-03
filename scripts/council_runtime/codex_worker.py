"""Run one text-only Codex app-server turn over private stdio."""

from __future__ import annotations

import json
import subprocess
import sys
from collections import deque
from pathlib import Path
from typing import BinaryIO


MAX_LINE = 8 * 1024 * 1024
MAX_STREAM = 24 * 1024 * 1024
DISABLED_FEATURES = (
    "shell_tool", "unified_exec", "code_mode", "code_mode_host",
    "multi_agent", "multi_agent_v2", "apps", "hooks", "plugins", "remote_plugin",
    "browser_use", "computer_use", "skill_search", "sleep_tool", "tool_suggest",
    "standalone_web_search", "request_permissions_tool",
)
STATUS_NOTIFICATIONS = {
    "account/updated", "account/rateLimits/updated", "thread/started",
    "thread/status/changed", "thread/tokenUsage/updated", "turn/moderationMetadata",
    "remoteControl/status/changed",
}
TURN_NOTIFICATIONS = {
    "turn/started", "turn/completed", "item/started", "item/completed",
    "item/agentMessage/delta", "item/reasoning/summaryTextDelta",
    "item/reasoning/summaryPartAdded", "item/reasoning/textDelta",
}
TEXT_ITEM_TYPES = {"userMessage", "agentMessage", "reasoning"}


class WorkerError(Exception):
    """Carry a fixed error code across the worker boundary."""


def _provider_error(error) -> WorkerError:
    """Classify diagnostics without copying provider text to the report."""
    info = error.get("codexErrorInfo") if isinstance(error, dict) else None
    data = json.dumps(error).casefold()
    if info == "modelNotFound" or any(
        marker in data for marker in ("model_not_found", "model_not_in_accessible_catalog")
    ):
        return WorkerError("unavailable")
    if info in ("usageLimitExceeded", "rateLimitExceeded", "sessionBudgetExceeded") or any(
        marker in data for marker in ("quota", "rate limit", "usage_limit_reached")
    ):
        return WorkerError("quota")
    if any(marker in data for marker in ("unauthorized", "not logged in", "authentication", "token_expired")):
        return WorkerError("account")
    return WorkerError("protocol")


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
    def __init__(self, incoming: BinaryIO, outgoing: BinaryIO):
        self.incoming = incoming
        self.outgoing = outgoing
        self.remaining = MAX_STREAM
        self.turn_events: deque[dict] = deque()

    def send(self, method: str, params: dict | None = None, request_id: int | None = None) -> None:
        message = {"method": method}
        if params is not None:
            message["params"] = params
        if request_id is not None:
            message["id"] = request_id
        self.outgoing.write(json.dumps(message, ensure_ascii=False).encode("utf-8") + b"\n")
        self.outgoing.flush()

    def receive(self) -> dict:
        line = self.incoming.readline(min(MAX_LINE, self.remaining) + 1)
        self.remaining -= len(line)
        if not line.endswith(b"\n") or len(line) > MAX_LINE or self.remaining < 0:
            raise WorkerError("protocol")
        return _object(json.loads(line.decode("utf-8"), object_pairs_hook=_unique,
                                  parse_constant=_constant))

    def notification(self, message: dict) -> tuple[str, dict]:
        if "id" in message:
            # The worker does not service any app-server requests.
            raise WorkerError("policy")
        method = message.get("method")
        params = _object(message.get("params", {}))
        if method == "error":
            raise _provider_error(params.get("error"))
        if not isinstance(method, str):
            raise WorkerError("protocol")
        if method not in STATUS_NOTIFICATIONS and method not in TURN_NOTIFICATIONS:
            raise WorkerError("policy")
        if method == "remoteControl/status/changed" and (
            params.get("status") != "disabled" or params.get("environmentId") is not None
        ):
            raise WorkerError("policy")
        if method in {"item/started", "item/completed"}:
            _check_item(params.get("item"))
        return method, params

    def request(self, request_id: int, method: str, params: dict) -> dict:
        self.send(method, params, request_id)
        while True:
            message = self.receive()
            if "method" in message:
                name, _ = self.notification(message)
                if name in TURN_NOTIFICATIONS:
                    if method != "turn/start":
                        raise WorkerError("protocol")
                    self.turn_events.append(message)
                continue
            if type(message.get("id")) is not int or message["id"] != request_id:
                raise WorkerError("protocol")
            if "error" in message:
                raise _provider_error(message["error"])
            return _object(message.get("result"))


def _check_item(value) -> dict:
    item = _object(value)
    kind = item.get("type")
    if not isinstance(kind, str) or kind not in TEXT_ITEM_TYPES or item.get("questions"):
        raise WorkerError("policy")
    return item


def _turn_items(turn: dict) -> list[dict]:
    items = turn.get("items")
    if not isinstance(items, list):
        raise WorkerError("protocol")
    return [_check_item(item) for item in items]


def _review_schema() -> dict:
    def structure(properties: dict) -> dict:
        return {"type": "object", "properties": properties, "required": list(properties),
                "additionalProperties": False}

    string = {"type": "string"}
    labels = {"type": "array", "items": string}
    return structure({
        "critiques": {"type": "array", "items": structure({"label": string, "assessment": string})},
        "ranking": labels,
        "disagreements": {"type": "array", "items": structure({
            "labels": labels, "issue": string, "evidence_needed": string,
        })},
    })


def _collect(rpc: _Rpc, thread_id: str, turn_id: str) -> str:
    final = None
    while True:
        message = rpc.turn_events.popleft() if rpc.turn_events else rpc.receive()
        method, params = rpc.notification(message)
        if method in STATUS_NOTIFICATIONS:
            continue
        if params.get("threadId") != thread_id:
            raise WorkerError("protocol")
        if method in {"turn/completed", "turn/started"}:
            turn = _object(params.get("turn"))
            if turn.get("id") != turn_id:
                raise WorkerError("protocol")
            items = _turn_items(turn)
            if method == "turn/started":
                continue
            if turn.get("status") != "completed" or turn.get("error") is not None:
                raise _provider_error(turn.get("error"))
            if final is None:
                raise WorkerError("protocol")
            final_id, text = final
            for item in items:
                if (item["type"] == "agentMessage" and item.get("phase") in (None, "final_answer")
                        and (item.get("id"), item.get("text")) != (final_id, text)):
                    raise WorkerError("protocol")
            return text.strip()
        if params.get("turnId") != turn_id:
            raise WorkerError("protocol")
        if method != "item/completed":
            continue
        item = _check_item(params["item"])
        if item["type"] != "agentMessage" or item.get("phase") in ("commentary", "partial_answer"):
            continue
        if item.get("phase") not in (None, "final_answer"):
            raise WorkerError("protocol")
        item_id = _identifier(item.get("id"))
        text = item.get("text")
        if final is not None or not isinstance(text, str) or not text.strip():
            raise WorkerError("protocol")
        final = (item_id, text)


def collect(rpc: _Rpc, prompt: str, model: str, effort: str, stage: int) -> dict:
    rpc.request(1, "initialize", {
        "clientInfo": {"name": "council", "version": "1"},
        "capabilities": {"experimentalApi": True},
    })
    rpc.send("initialized")
    thread_response = rpc.request(2, "thread/start", {
        "model": model, "modelProvider": "openai", "environments": [],
        "sandbox": "read-only", "approvalPolicy": "never", "ephemeral": True,
        "allowProviderModelFallback": False, "dynamicTools": [], "cwd": str(Path.cwd()),
    })
    if (thread_response.get("model") != model or thread_response.get("modelProvider") != "openai"
            or thread_response.get("reasoningEffort") != effort):
        raise WorkerError("unavailable")
    sandbox = _object(thread_response.get("sandbox"))
    if (sandbox.get("type") != "readOnly" or sandbox.get("networkAccess", False) is not False
            or thread_response.get("approvalPolicy") != "never"
            or thread_response.get("instructionSources") != []
            or thread_response.get("cwd") not in (str(Path.cwd()), str(Path.cwd().resolve()))):
        raise WorkerError("policy")
    thread_id = _identifier(_object(thread_response.get("thread")).get("id"))
    params = {
        "threadId": thread_id, "model": model, "effort": effort, "environments": [],
        "input": [{"type": "text", "text": prompt, "text_elements": []}],
    }
    if stage == 2:
        params["outputSchema"] = _review_schema()
    turn = _object(rpc.request(3, "turn/start", params).get("turn"))
    turn_id = _identifier(turn.get("id"))
    _turn_items(turn)
    text = _collect(rpc, thread_id, turn_id)
    return {"model": model, "reasoning_effort": effort, "text": text}


def run(binary: str, model: str, effort: str, stage: int, prompt: str) -> dict:
    argv = [
        binary, "app-server", "--stdio", "--strict-config",
        "-c", 'forced_login_method="chatgpt"', "-c", 'cli_auth_credentials_store="file"',
        "-c", 'web_search="disabled"', "-c", 'model_reasoning_effort="high"',
    ]
    for feature in DISABLED_FEATURES:
        argv.extend(["--disable", feature])
    with subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL) as process:
        try:
            return collect(_Rpc(process.stdout, process.stdin), prompt, model, effort, stage)
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()


def main() -> int:
    try:
        binary, model, effort, raw_stage = sys.argv[1:]
        if (not Path(binary).is_absolute() or model != "gpt-6.2-astra"
                or effort != "high" or raw_stage not in ("1", "2")):
            raise WorkerError("policy")
        prompt = sys.stdin.buffer.read(MAX_LINE + 1)
        if len(prompt) > MAX_LINE or not prompt.strip():
            raise WorkerError("protocol")
        result = run(binary, model, effort, int(raw_stage), prompt.decode("utf-8"))
        print(json.dumps(result, ensure_ascii=True))
    except WorkerError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except (OSError, ValueError, RecursionError):
        print("protocol", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

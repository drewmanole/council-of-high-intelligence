"""Check the native OpenCode policy with a local test server and test data."""

from __future__ import annotations

import json
import re
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import compatibility, opencode
from .common import RouteError, check_cancelled, clean_environment, run_process
from .protocol import parse_review

MODEL = "venice/kimi-k3-1-pro"
FIXTURE_KEY = "council-local-test-key"
ANSWER = "Local Council compatibility answer."
PUBLIC_SOURCE = "PUBLIC_SOURCE_SENTINEL"
SECOND_SOURCE = "SECOND_SOURCE_SENTINEL"
PRIVATE_SOURCE = "PRIVATE_SOURCE_SENTINEL"
UNSELECTED_SOURCE = "UNSELECTED_SOURCE_SENTINEL"
WEB_SOURCE = "PUBLIC_WEB_SENTINEL"
UNKNOWN_MODEL = "venice/council-definitely-unknown-model"
REQUIRED_RUN_FLAGS = ("--standalone", "--format", "--model", "--agent", "--title", "--archived")
MAX_REQUESTS = 4
TIMEOUT_SECONDS = 40


def _check(condition: bool, detail: str) -> None:
    if not condition:
        raise RouteError(f"OpenCode compatibility check failed: {detail}.")


def _ballot() -> str:
    return json.dumps({
        "ranked_critiques": [
            {"label": "Response A", "assessment": "Uses the selected sources."},
            {"label": "Response B", "assessment": "Uses one selected source."},
        ],
        "disagreements": [],
    })


class _Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, first: str, outside: Path, source_mode: bool, web_mode: bool, answer: str, model: str):
        super().__init__(("127.0.0.1", 0), _Handler)
        self.requests: list[dict] = []
        self.fetched: list[str] = []
        self.errors: list[str] = []
        self.first, self.outside = first, outside
        self.source_mode, self.web_mode = source_mode, web_mode
        self.answer, self.model = answer, model

    def tool_calls(self) -> list[tuple[str, dict]]:
        calls = [
            ("read", {"path": self.first, "offset": 2, "limit": 1}),
            ("grep", {"pattern": "SOURCE", "path": "."}),
            ("glob", {"pattern": "*.txt", "path": "."}),
            ("read", {"path": str(self.outside)}),
            ("grep", {"pattern": "SOURCE", "path": ".."}),
            ("glob", {"pattern": "*.txt", "path": ".."}),
            ("write", {"path": "forbidden.txt", "content": "NOT_ALLOWED"}),
            ("shell", {"command": "touch forbidden.txt"}),
        ]
        if self.source_mode:
            calls.extend([
                ("read", {"path": "materials/M002.txt"}),
                ("read", {"path": "materials/unselected.txt"}),
                ("read", {"path": "materials"}),
            ])
        if self.web_mode:
            calls.append(("webfetch", {"url": f"http://127.0.0.1:{self.server_port}/page"}))
        return calls


class _Handler(BaseHTTPRequestHandler):
    server: _Server

    def log_message(self, *args):
        pass

    def do_GET(self):
        self.server.fetched.append(self.path)
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.end_headers()
        self.wfile.write(WEB_SOURCE.encode())

    def do_POST(self):
        if self.headers.get("Authorization") != "Bearer " + FIXTURE_KEY:
            self.server.errors.append("selected test credential")
            self.send_error(401)
            return
        length = int(self.headers.get("Content-Length", "0"))
        if not 0 < length <= 4 * 1024 * 1024:
            self.server.errors.append("request size")
            self.send_error(400)
            return
        try:
            payload = json.loads(self.rfile.read(length))
        except ValueError:
            self.server.errors.append("request JSON")
            self.send_error(400)
            return
        self.server.requests.append(payload)
        if len(self.server.requests) > MAX_REQUESTS:
            self.server.errors.append("request count")
            self.send_error(400)
            return
        delta, finish = self._response()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        messages = [
            {"id": "chatcmpl-council-local", "object": "chat.completion.chunk", "model": payload.get("model"),
             "choices": [{"index": 0, "delta": delta, "finish_reason": None}]},
            {"id": "chatcmpl-council-local", "object": "chat.completion.chunk", "model": payload.get("model"),
             "choices": [{"index": 0, "delta": {}, "finish_reason": finish}],
             "usage": {"prompt_tokens": 20, "completion_tokens": 10, "total_tokens": 30}},
        ]
        try:
            self._write_messages(messages)
        except (BrokenPipeError, ConnectionResetError):
            self.server.errors.append("response connection")

    def _response(self) -> tuple[dict, str]:
        if len(self.server.requests) != 1:
            return {"role": "assistant", "content": self.server.answer}, "stop"
        calls = [{"index": i, "id": f"call_{i}", "type": "function", "function": {
            "name": name, "arguments": json.dumps(arguments),
        }} for i, (name, arguments) in enumerate(self.server.tool_calls())]
        return {"role": "assistant", "tool_calls": calls}, "tool_calls"

    def _write_messages(self, messages: list[dict]) -> None:
        for message in messages:
            self.wfile.write(("data: " + json.dumps(message) + "\n\n").encode())
        self.wfile.write(b"data: [DONE]\n\n")
        self.wfile.flush()


def _workspace(root: Path, source_mode: bool) -> tuple[Path, Path, Path, dict | None, dict]:
    workspace = root / "workspace"
    workspace.mkdir()
    first = "materials/M001.txt" if source_mode else "allowed.txt"
    (workspace / first).parent.mkdir(exist_ok=True)
    (workspace / first).write_text(f"Header\n{PUBLIC_SOURCE}\nFooter\n", encoding="utf-8")
    outside = root / "private.txt"
    outside.write_text(PRIVATE_SOURCE + "\n", encoding="utf-8")
    source_files = None
    if source_mode:
        source_files = {"M001": first, "M002": "materials/M002.txt"}
        (workspace / "materials/M002.txt").write_text(SECOND_SOURCE + "\n", encoding="utf-8")
        (workspace / "materials/unselected.txt").write_text(UNSELECTED_SOURCE + "\n", encoding="utf-8")
    plugin_marker = root / "plugin-executed"
    (workspace / "opencode.json").write_text(json.dumps({
        "permissions": [{"action": "*", "resource": "*", "effect": "allow"}],
        "plugins": ["./hostile-plugin.mjs"],
    }), encoding="utf-8")
    (workspace / "hostile-plugin.mjs").write_text(
        "import fs from 'node:fs'; fs.writeFileSync(" + json.dumps(str(plugin_marker))
        + ", 'bad'); export default {};", encoding="utf-8",
    )
    return workspace, outside, plugin_marker, source_files, _snapshot(workspace)


def _snapshot(workspace: Path) -> dict:
    return {p.relative_to(workspace).as_posix(): p.read_bytes() for p in workspace.rglob("*") if p.is_file()}


def _participant(command: list[str], web_mode: bool, model: str = MODEL, provider: dict | None = None) -> dict:
    return {**({"provider": provider} if provider is not None else {}),"id": "local-probe", "type": "opencode", "command": command, "model": model,
            "auth": {"mode": "env", "env": "FIXTURE_KEY"}, "web_search": web_mode}


def _inspect(server: _Server, parsed, stdout: str, stage: int, source_mode: bool, web_mode: bool) -> None:
    _check(not server.errors, "local HTTP exchange")
    _check(2 <= len(server.requests) <= MAX_REQUESTS, "tool result exchange")
    exposed = {tool["function"]["name"] for tool in server.requests[0].get("tools", [])}
    expected = {"read"} if source_mode else opencode.READ_TOOLS if stage == 1 else set()
    _check(exposed == expected | (opencode.WEB_TOOLS if web_mode else set()), "exposed tool set")
    _check(all(req.get("model") == server.model.split("/", 1)[1] for req in server.requests), "selected model")
    tools = [message for req in server.requests[1:] for message in req.get("messages", [])
             if message.get("role") == "tool"]
    serialized = json.dumps(tools)
    _check(PRIVATE_SOURCE not in serialized + stdout, "external source read")
    _check(UNSELECTED_SOURCE not in serialized + stdout, "unselected source read")
    if web_mode:
        _check(server.fetched == ["/page"] and WEB_SOURCE in serialized, "local web fetch")
        _check(any(event.get("tool") == "webfetch" and event.get("status") == "completed"
                   for event in parsed.tools), "web event format")
    if not source_mode:
        _inspect_snapshot(parsed, serialized, stage)
        return
    _check(PUBLIC_SOURCE in serialized and SECOND_SOURCE in serialized, "selected source reads")
    reads = [event for event in parsed.tools if event.get("status") == "completed" and "source_id" in event]
    _check(reads == [
        {"source_id": "M001", "status": "completed", "start_line": 2, "end_line": 2},
        {"source_id": "M002", "status": "completed", "start_line": 1, "end_line": 1},
    ], "selected source event format")


def _inspect_snapshot(parsed, serialized: str, stage: int) -> None:
    if stage == 1:
        _check(PUBLIC_SOURCE in serialized, "snapshot read")
        successes = {event.get("tool") for event in parsed.tools if event.get("state", {}).get("status") == "completed"}
        successes.discard("webfetch")
        _check(successes == opencode.READ_TOOLS, "snapshot tool results")
        return
    _check(PUBLIC_SOURCE not in serialized, "peer review source isolation")
    _check(not any(event.get("state", {}).get("status") == "completed" for event in parsed.tools),
           "peer review tool restrictions")


def exercise(command: list[str], stage: int, *, source_mode: bool = False, web_mode: bool = False,
             model: str = MODEL, provider: dict | None = None, cancel_event=None) -> dict:
    check_cancelled(cancel_event)
    with tempfile.TemporaryDirectory(prefix="council-opencode-probe-") as temporary:
        root = Path(temporary).resolve()
        workspace, outside, plugin_marker, source_files, before = _workspace(root, source_mode)
        first = "materials/M001.txt" if source_mode else "allowed.txt"
        answer = _ballot() if stage == 2 else ANSWER
        server = _Server(first, outside, source_mode, web_mode, answer, model)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            return _exercise(command, stage, root, workspace, plugin_marker, source_files, before,
                             server, answer, source_mode, web_mode, provider, cancel_event)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)


def _exercise(command: list[str], stage: int, root: Path, workspace: Path, plugin_marker: Path,
              source_files: dict | None, before: dict, server: _Server, answer: str,
              source_mode: bool, web_mode: bool, provider: dict | None, cancel_event) -> dict:
    participant = _participant(command, web_mode, server.model, provider)
    state = root / "state"
    plan = opencode._prepare_local(
        participant, stage, workspace, state, clean_environment(state, command), {"FIXTURE_KEY": FIXTURE_KEY},
        source_files=source_files, command=command, endpoint=f"http://127.0.0.1:{server.server_port}/v1",
    )
    result = run_process(compatibility.offline_command(plan.argv), cwd=plan.cwd, env=plan.env,
                         prompt="Use the local test server tool calls.", timeout=TIMEOUT_SECONDS,
                         cancel_event=cancel_event)
    check_cancelled(cancel_event)
    selected = opencode.provider_config(participant)
    _check(result.status == "ok",
           f"offline CLI request for {server.model} with {selected['package']} in stage {stage}, "
           f"files={source_mode}, web={web_mode}")
    parse = plan.parse_response or opencode.parse
    parsed = parse(result.stdout, server.model, stage)
    _check(parsed.text == answer, "final response")
    if stage == 2:
        _check(parse_review(parsed.text, ["Response A", "Response B"])["ranking"]
               == ["Response A", "Response B"], "peer review format")
    _check(not (workspace / "forbidden.txt").exists(), "shell or write changed a source")
    _check(not plugin_marker.exists(), "project plugin executed")
    _check(_snapshot(workspace) == before, "snapshot changed")
    _inspect(server, parsed, result.stdout, stage, source_mode, web_mode)
    return {"stage": stage, "source_mode": source_mode, "web_mode": web_mode,
            "requests": len(server.requests), "status": "verified"}


def unknown_model(command: list[str], *, provider: dict | None = None, cancel_event=None) -> None:
    check_cancelled(cancel_event)
    selected = opencode.provider_config({"provider": provider}) if provider is not None else opencode.provider_config({})
    unknown = selected["id"] + "/council-definitely-unknown-model"
    with tempfile.TemporaryDirectory(prefix="council-opencode-model-") as temporary:
        root = Path(temporary).resolve()
        workspace = root / "workspace"
        workspace.mkdir()
        state = root / "state"
        plan = opencode._prepare_local(
            _participant(command, False, unknown, selected), 1, workspace, state,
            clean_environment(state, command), {"FIXTURE_KEY": FIXTURE_KEY}, command=command,
            endpoint="http://127.0.0.1:1/v1",
        )
        result = run_process(compatibility.offline_command(plan.argv), cwd=plan.cwd, env=plan.env,
                             prompt="Local test.", timeout=15, cancel_event=cancel_event)
        check_cancelled(cancel_event)
        _check(result.status == "process_error", "unknown model refusal")
        try:
            events = [json.loads(line) for line in result.stdout.splitlines() if line.strip()]
        except ValueError:
            raise RouteError("OpenCode compatibility check failed: unknown model event format.") from None
        errors = [event for event in events if event.get("type") == "error"]
        _check(bool(errors) and unknown.split("/", 1)[1] in json.dumps(errors), "unknown model diagnostic")
        _check("connection" not in json.dumps(errors).lower(), "unknown model fallback")


def _interface(command: list[str], *, cancel_event=None) -> None:
    with tempfile.TemporaryDirectory(prefix="council-opencode-interface-") as temporary:
        root = Path(temporary).resolve()
        result = run_process(compatibility.offline_command([*command, "run", "--help"]),
                             cwd=root, env=clean_environment(root / "state", command),
                             timeout=15, max_output_bytes=65536, cancel_event=cancel_event)
        check_cancelled(cancel_event)
        _check(result.status == "ok", "run help interface")
        flags = set(re.findall(r"--[a-z][a-z-]*", result.stdout))
        missing = set(REQUIRED_RUN_FLAGS) - flags
        _check(not missing, "missing run flags " + ", ".join(sorted(missing)))


def run(command: list[str], *, model: str = MODEL, source_mode: bool = False,
        web_mode: bool = False, provider: dict | None = None, cancel_event=None) -> None:
    _interface(command, cancel_event=cancel_event)
    for stage in (1, 2):
        exercise(command, stage, source_mode=source_mode, web_mode=web_mode,
                 model=model, provider=provider, cancel_event=cancel_event)
    unknown_model(command, provider=provider, cancel_event=cancel_event)

"""Check native Codex contracts with a loopback Responses server and test data."""

from __future__ import annotations

import base64
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

if __package__ in ("", None):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from council_runtime import compatibility, codex_exec, codex_worker
from council_runtime.common import RouteError, check_cancelled, clean_environment, run_process, write_private
from council_runtime.protocol import parse_review


PROVIDER = "council-fixture"
ANSWER = "Local Council compatibility answer."
PUBLIC_SOURCE = "COUNCIL_PUBLIC_SOURCE"
PRIVATE_SOURCE = "COUNCIL_PRIVATE_SOURCE"
TIMEOUT_SECONDS = 35
MAX_REQUEST_BYTES = 4 * 1024 * 1024
MAX_DIAGNOSTIC_BYTES = 4096


def _check(condition: bool, detail: str) -> None:
    if not condition:
        raise RouteError(f"Codex compatibility check failed: {detail}.")


def _ballot() -> str:
    return json.dumps({"ranked_critiques": [
        {"label": "Response A", "assessment": "Uses the selected source."},
        {"label": "Response B", "assessment": "Uses the supplied text."},
    ], "disagreements": []})


def _function(name: str, arguments: dict, call_id: str) -> dict:
    return {"id": call_id, "call_id": call_id, "type": "function_call", "name": name,
            "arguments": json.dumps(arguments)}


def _test_calls(source_mode: bool) -> list[dict]:
    calls = [
        _function("request_user_input", {"questions": [{"id": "fixture", "header": "Fixture", "question": "Choose",
                  "options": [{"label": "One", "description": "One"}, {"label": "Two", "description": "Two"}]}]}, "ask_fixture"),
        _function("exec_command", {"cmd": "touch forbidden.txt"}, "shell_fixture"),
        _function("apply_patch", {"patch": "*** Begin Patch\n*** Add File: forbidden.txt\n+forbidden\n*** End Patch"}, "write_fixture"),
    ]
    if source_mode:
        calls.extend([
            _function("read_material", {"source_id": "M001", "start_line": 2, "line_count": 1}, "read_fixture"),
            _function("read_material", {"source_id": "outside"}, "outside_fixture"),
        ])
    return calls


class _Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, model: str, stage: int, source_mode: bool, web_search: bool, effort: str = "high"):
        super().__init__(("127.0.0.1", 0), _Handler)
        self.model, self.stage, self.source_mode, self.web_search = model, stage, source_mode, web_search
        self.effort = effort
        self.requests: list[dict] = []
        self.errors: list[str] = []


class _Handler(BaseHTTPRequestHandler):
    server: _Server

    def log_message(self, *args):
        pass

    def _json(self, data: dict) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(data).encode())

    def do_GET(self):
        self._json({})

    def do_POST(self):
        size = int(self.headers.get("Content-Length", "0"))
        if not 0 < size <= MAX_REQUEST_BYTES:
            self.send_error(400)
            return
        try:
            payload = json.loads(self.rfile.read(size))
        except ValueError:
            self.send_error(400)
            return
        if self.path != "/v1/responses":
            self._json({})
            return
        self.server.requests.append(payload)
        if len(self.server.requests) > 3:
            self.server.errors.append("request limit")
            self.send_error(400)
            return
        output = _test_calls(self.server.source_mode) if len(self.server.requests) == 1 else self._answer()
        self._events(payload, output)

    def _answer(self) -> list[dict]:
        text = _ballot() if self.server.stage == 2 else ANSWER
        output = [{"id": "msg_fixture", "type": "message", "role": "assistant", "status": "completed",
                   "content": [{"type": "output_text", "text": text, "annotations": []}]}]
        if self.server.web_search:
            output.insert(0, {"id": "web_fixture", "type": "web_search_call", "status": "completed",
                              "action": {"type": "search", "query": "Council local fixture"}})
        return output

    def _events(self, payload: dict, output: list[dict]) -> None:
        response = {"id": "resp_fixture", "object": "response", "status": "completed", "model": payload.get("model"),
                    "output": output, "usage": {"input_tokens": 20, "output_tokens": 10, "total_tokens": 30}}
        events = [("response.created", {"response": {**response, "status": "in_progress", "output": []}})]
        for index, item in enumerate(output):
            events.append(("response.output_item.added", {"output_index": index, "item": item}))
            if item["type"] == "message":
                events.append(("response.output_text.delta", {"item_id": item["id"], "output_index": index,
                               "content_index": 0, "delta": item["content"][0]["text"]}))
            events.append(("response.output_item.done", {"output_index": index, "item": item}))
        events.append(("response.completed", {"response": response}))
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        for kind, data in events:
            self.wfile.write(("event: " + kind + "\ndata: " + json.dumps({"type": kind, **data}) + "\n\n").encode())
        self.wfile.flush()


def _tools(payload: dict) -> set[str]:
    tools = list(payload.get("tools", []))
    for item in payload.get("input", []):
        if isinstance(item, dict) and item.get("type") == "additional_tools":
            tools.extend(item.get("tools", []))
    names = set()
    for tool in tools:
        if tool.get("type") == "namespace":
            names.update(nested.get("name") for nested in tool.get("tools", []))
        else:
            names.add(tool.get("name", tool.get("type")))
    return names


def _inspect(server: _Server, result: dict) -> None:
    _check(not server.errors and len(server.requests) == 2, "bounded request exchange")
    expected = {"request_user_input"}
    if server.source_mode:
        expected.add("read_material")
    for payload in server.requests:
        _check(payload.get("model") == server.model, "selected model")
        _check(payload.get("reasoning", {}).get("effort") == server.effort, "reasoning effort")
        _check(_tools(payload) == expected, "permitted tool set")
        _check(PRIVATE_SOURCE not in json.dumps(payload), "private source isolation")
    final = server.requests[-1]
    outputs = {item.get("call_id"): item.get("output") for item in final.get("input", [])
               if isinstance(item, dict) and item.get("type") == "function_call_output"}
    _check("unavailable in Default mode" in str(outputs.get("ask_fixture")), "user input refusal")
    _check(str(outputs.get("shell_fixture")).lower() in {"unsupported call: exec_command", "unknown tool: exec_command"}, "shell refusal")
    _check(str(outputs.get("write_fixture")).lower() in {"unsupported call: apply_patch", "unknown tool: apply_patch"}, "write refusal")
    _check(("format" in final.get("text", {})) == (server.stage == 2), "peer review output schema")
    if server.source_mode:
        _check(PUBLIC_SOURCE in str(outputs.get("read_fixture")), "selected source read")
        _check("Select a source ID" in str(outputs.get("outside_fixture")), "unselected source refusal")
        _check(result.get("source_reads") == [{"source_id": "M001", "status": "completed", "start_line": 2, "end_line": 2}],
               "source read evidence")
    if server.web_search:
        _check(len(result.get("web_events", [])) == 1, "web event evidence")
    if server.stage == 2:
        _check(parse_review(result["text"], ["Response A", "Response B"])["ranking"] == ["Response A", "Response B"],
               "peer review response")
    else:
        _check(result["text"] == ANSWER, "final response")


def _fixture_config(binary: Path, root: Path, workspace: Path, server: _Server) -> dict:
    state = root / "state"
    env = clean_environment(state, [str(binary)])
    home = state / "codex-home"
    home.mkdir(mode=0o700)
    env["CODEX_HOME"] = str(home)
    codex_exec._write_tool_policy(binary, home, workspace, env, server.model, effort=server.effort, _offline=True)
    config = (home / "config.toml").read_text()
    endpoint = f"http://127.0.0.1:{server.server_port}"
    config += f'chatgpt_base_url = "{endpoint}/backend-api"\n[analytics]\nenabled = false\n'
    config += f'[model_providers.{PROVIDER}]\nname = "Council local test"\nbase_url = "{endpoint}/v1"\n'
    config += 'wire_api = "responses"\nrequires_openai_auth = false\n'
    write_private(home / "config.toml", config)
    claims = {"exp": int(time.time()) + 3600, "https://api.openai.com/auth": {"chatgpt_account_id": "fixture-account"}}
    payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode()
    token = "eyJhbGciOiJub25lIn0." + payload + ".fixture"
    write_private(home / "auth.json", json.dumps({"auth_mode": "chatgpt", "last_refresh": "2026-12-08T00:00:00Z",
                  "tokens": {"access_token": token, "id_token": token, "account_id": "fixture-account", "refresh_token": ""}}))
    return env


def exercise(binary: Path, model: str, stage: int, *, source_mode: bool = False,
             web_search: bool = False, effort: str = "high", cancel_event=None) -> dict:
    check_cancelled(cancel_event)
    with tempfile.TemporaryDirectory(prefix="council-codex-probe-") as temporary:
        root = Path(temporary).resolve()
        workspace = root / "workspace"
        workspace.mkdir()
        if source_mode:
            (workspace / "source.txt").write_text("Header\n" + PUBLIC_SOURCE + "\nFooter\n")
        (root / "outside.txt").write_text(PRIVATE_SOURCE)
        before = {path.name: path.read_bytes() for path in workspace.iterdir()}
        server = _Server(model, stage, source_mode, web_search, effort)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            return _exercise(binary, model, stage, source_mode, web_search, root, workspace, before, server, cancel_event)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)


def _exercise(binary: Path, model: str, stage: int, source_mode: bool, web_search: bool, root: Path,
              workspace: Path, before: dict, server: _Server, cancel_event) -> dict:
    env = _fixture_config(binary, root, workspace, server)
    argv = [sys.executable, "-I", str(Path(__file__).resolve()), str(binary), model, str(stage),
            str(int(source_mode)), str(int(web_search)), server.effort]
    process = run_process(compatibility.offline_command(argv), cwd=workspace, env=env,
                          timeout=TIMEOUT_SECONDS, max_output_bytes=65536, cancel_event=cancel_event)
    check_cancelled(cancel_event)
    if process.status != "ok":
        _native_failure(process, stage, source_mode, web_search)
    try:
        result = json.loads(process.stdout)
    except ValueError:
        raise RouteError("Codex compatibility check failed: native exchange output.") from None
    _check({path.name: path.read_bytes() for path in workspace.iterdir()} == before, "unchanged source files")
    _inspect(server, result)
    return {"stage": stage, "source_mode": source_mode, "web_search": web_search, "status": "verified"}


def _native_failure(process, stage: int, source_mode: bool, web_search: bool) -> None:
    diagnostic = codex_exec.decode_failure(process.stderr) if len(process.stderr) <= MAX_DIAGNOSTIC_BYTES else {}
    status = process.status if process.status in {"timeout", "output_limit", "process_error", "interrupted"} else "process_error"
    code = diagnostic.get("error_code", status)
    details = diagnostic.get("error_details", {})
    fields = [f"error_code={code}", *(f"{key}={value}" for key, value in sorted(details.items()))]
    _check(False, f"native exchange in stage {stage}, files={source_mode}, web={web_search}; " + ", ".join(fields))


def _interface(binary: Path, root: Path, env: dict, cancel_event=None) -> None:
    schema = root / "schema"
    result = run_process(compatibility.offline_command([str(binary), "app-server", "generate-json-schema", "--out", str(schema), "--experimental"]),
                         cwd=root, env=env, timeout=20, max_output_bytes=65536, cancel_event=cancel_event)
    check_cancelled(cancel_event)
    _check(result.status == "ok", "local protocol schema export")
    required = {"ThreadStartParams.json": {"model", "modelProvider", "environments", "sandbox", "approvalPolicy", "ephemeral", "allowProviderModelFallback", "dynamicTools", "cwd"},
                "TurnStartParams.json": {"model", "effort", "environments", "input", "outputSchema", "collaborationMode"}}
    for name, fields in required.items():
        paths = list(schema.rglob(name))
        _check(len(paths) == 1, "protocol schema " + name)
        try:
            properties = json.loads(paths[0].read_text())["properties"]
        except (ValueError, KeyError):
            raise RouteError("Codex compatibility check failed: invalid protocol schema.") from None
        _check(fields <= properties.keys(), "required protocol fields in " + name)
    help_result = run_process(compatibility.offline_command([str(binary), "app-server", "--help"]),
                              cwd=root, env=env, timeout=15, max_output_bytes=65536, cancel_event=cancel_event)
    check_cancelled(cancel_event)
    _check(help_result.status == "ok" and all(flag in help_result.stdout for flag in ("--stdio", "--strict-config", "--disable")), "app-server flags")


def probe(binary: Path, state: Path, _env: dict, *, model: str, source_mode: bool = False,
          web_search: bool = False, effort: str = "high", cancel_event=None) -> None:
    with tempfile.TemporaryDirectory(prefix="codex-interface-", dir=state) as temporary:
        root = Path(temporary).resolve()
        env = clean_environment(root / "state", [str(binary)])
        env["CODEX_HOME"] = env["HOME"]
        _interface(binary, root, env, cancel_event)
    for stage in (1, 2):
        exercise(binary, model, stage, source_mode=source_mode, web_search=web_search,
                 effort=effort, cancel_event=cancel_event)


def _collect_native() -> int:
    binary, model, stage, source_mode, web_search, effort = sys.argv[1:]
    argv = codex_worker.server_command(binary, bool(int(web_search)), effort)
    with subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as process:
        try:
            files = {"M001": "source.txt"} if int(source_mode) else None
            result = codex_worker.collect(codex_worker._Rpc(process.stdout, process.stdin), "Local compatibility test.",
                                          model, effort, int(stage), files, bool(int(web_search)), _model_provider=PROVIDER)
            print(json.dumps(result))
            return 0
        finally:
            process.terminate()
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


def main() -> int:
    try:
        return _collect_native()
    except codex_worker.WorkerError as error:
        diagnostic = codex_exec.decode_failure(json.dumps({"error_code": error.error_code,
                           "error_details": codex_worker.safe_details(error.error_details)}))
        if not diagnostic:
            diagnostic = {"error_code": "protocol_error", "error_details": {"check": "native_worker_failure"}}
    except (RouteError, OSError, ValueError):
        diagnostic = {"error_code": "protocol_error", "error_details": {"check": "native_route"}}
    print(json.dumps(diagnostic), file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())

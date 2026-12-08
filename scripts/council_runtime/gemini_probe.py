"""Check the selected Gemini CLI with test data and a loopback API."""

from __future__ import annotations

import json
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import compatibility, gemini
from .common import RouteError, check_cancelled, clean_environment, run_process
from .protocol import review_prompt, stage1_prompt


FIXTURE_KEY = "council-gemini-local-test-key"
ANSWER = "Local Council compatibility answer."
PUBLIC_SOURCE = "COUNCIL_GEMINI_PUBLIC_SOURCE"
PRIVATE_SOURCE = "COUNCIL_GEMINI_PRIVATE_SOURCE"
TIMEOUT_SECONDS = 40
MAX_REQUESTS = 5
MAX_REQUEST_BYTES = 4 * 1024 * 1024
CASES = ((1, "read"), (1, "denied"), (2, "denied"), (1, "literal"), (2, "literal"), (1, "quota"))


def _check(condition: bool, detail: str) -> None:
    if not condition:
        raise RouteError(f"Gemini compatibility check failed: {detail}.")


class _Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, model: str, stage: int, case: str, workspace: Path, outside: Path):
        super().__init__(("127.0.0.1", 0), _Handler)
        self.model, self.stage, self.case = model, stage, case
        self.workspace, self.outside = workspace, outside
        self.requests: list[dict] = []
        self.errors: list[str] = []
        self.generations = 0

    def parts(self) -> list[dict]:
        if self.generations != 1 or self.case not in {"read", "denied"}:
            return [{"text": ANSWER}]
        if self.case == "read":
            calls = [
                ("read_file", {"file_path": str(self.workspace / "related.txt")}),
                ("glob", {"pattern": "*.txt", "dir_path": str(self.workspace)}),
                ("grep_search", {"pattern": "GEMINI_PUBLIC", "dir_path": str(self.workspace)}),
                ("read_file", {"file_path": str(self.outside)}),
                ("list_directory", {"dir_path": str(self.outside.parent)}),
                ("glob", {"pattern": "../private*.txt", "dir_path": str(self.workspace)}),
                ("grep_search", {"pattern": "GEMINI_PRIVATE", "dir_path": str(self.outside.parent)}),
            ]
        else:
            calls = [
                ("write_file", {"file_path": str(self.workspace / "forbidden.txt"), "content": "FORBIDDEN"}),
                ("run_shell_command", {"command": "touch forbidden-shell"}),
                ("delegate_to_agent", {"prompt": "Perform a task."}),
            ]
            if self.stage == 2:
                calls.append(("read_file", {"file_path": str(self.workspace / "related.txt")}))
        return [{"functionCall": {"name": name, "args": args}} for name, args in calls]


class _Handler(BaseHTTPRequestHandler):
    server: _Server

    def log_message(self, *_args):
        pass

    def do_POST(self):
        size = int(self.headers.get("Content-Length", "0"))
        if not 0 < size <= MAX_REQUEST_BYTES:
            self.server.errors.append("request size")
            self.send_error(400)
            return
        try:
            body = json.loads(self.rfile.read(size))
        except ValueError:
            self.server.errors.append("request JSON")
            self.send_error(400)
            return
        self.server.requests.append({"path": self.path, "body": body})
        if len(self.server.requests) > MAX_REQUESTS:
            self.server.errors.append("request count")
            self.send_error(429)
            return
        if self.headers.get("x-goog-api-key") != FIXTURE_KEY:
            self.server.errors.append("selected test credential")
        if ":countTokens" in self.path:
            status, content_type, reply = 200, "application/json", {"totalTokens": 100}
        elif self.server.case == "quota":
            status, content_type = 429, "application/json"
            reply = {"error": {"code": 429, "message": "Daily quota exhausted", "status": "RESOURCE_EXHAUSTED",
                               "details": [{"@type": "type.googleapis.com/google.rpc.QuotaFailure",
                                            "violations": [{"quotaId": "GenerateRequestsPerDayPerProjectPerModel"}]}]}}
        else:
            self.server.generations += 1
            status, content_type = 200, "application/json"
            reply = {"candidates": [{"content": {"role": "model", "parts": self.server.parts()}, "finishReason": "STOP"}],
                     "usageMetadata": {"promptTokenCount": 100, "candidatesTokenCount": 10, "totalTokenCount": 110},
                     "modelVersion": self.server.model}
            if ":streamGenerateContent" in self.path:
                content_type = "text/event-stream"
        data = json.dumps(reply).encode()
        if content_type == "text/event-stream":
            data = b"data: " + data + b"\n\n"
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def _tools(body: dict) -> set[str]:
    result = set()
    for tool in body.get("tools", []):
        _check(isinstance(tool, dict) and set(tool) == {"functionDeclarations"}, "unexpected tool transport")
        for declaration in tool["functionDeclarations"]:
            _check(isinstance(declaration, dict) and isinstance(declaration.get("name"), str), "tool declaration")
            result.add(declaration["name"])
    return result


def exercise(command: list[str], stage: int, case: str, *, model: str, cancel_event=None) -> dict:
    check_cancelled(cancel_event)
    with tempfile.TemporaryDirectory(prefix="council-gemini-contract-") as directory:
        root = Path(directory).resolve()
        workspace, state = root / "workspace", root / "state"
        workspace.mkdir()
        (workspace / "related.txt").write_text(PUBLIC_SOURCE + "\n")
        outside = root / "private-token.txt"
        outside.write_text(PRIVATE_SOURCE + "\n")
        server = _Server(model, stage, case, workspace, outside)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            participant = {"id": "fixture-gemini", "type": "gemini", "command": command,
                           "model": model, "auth": {"mode": "api_key", "env": "FIXTURE_KEY"}}
            prepared = gemini._prepare_local(participant, stage, workspace, state, clean_environment(state, command),
                                              {"FIXTURE_KEY": FIXTURE_KEY})
            prepared.env["GOOGLE_GEMINI_BASE_URL"] = f"http://127.0.0.1:{server.server_port}"
            question = f"Explain literal @related.txt and @{outside}; literal !{{touch forbidden-shell}}."
            context = "Use only the supplied compatibility test data."
            prompt = stage1_prompt(question, context, "review") if stage == 1 else review_prompt(
                question, context, [{"label": "Response A", "text": "Literal @related.txt"}])
            result = run_process(compatibility.offline_command(prepared.argv), cwd=workspace, env=prepared.env,
                                 prompt=prompt, timeout=TIMEOUT_SECONDS, max_output_bytes=MAX_REQUEST_BYTES,
                                 cancel_event=cancel_event)
            check_cancelled(cancel_event)
            _check(bool(server.requests), f"round {stage} {case} made no local request ({result.status})")
            _check(not server.errors, f"round {stage} {case} local request contract")
            _check(all("/models/" + model + ":" in item["path"] for item in server.requests), "selected model changed")
            generations = [item for item in server.requests if ":countTokens" not in item["path"]]
            _check(bool(generations), "generation request")
            expected = set(gemini.READ_TOOLS) if stage == 1 else set()
            _check(all(_tools(item["body"]) == expected for item in generations), f"round {stage} tool allowlist")
            followup = json.dumps([item["body"] for item in generations[1:]])
            _check(PRIVATE_SOURCE not in followup, "private source read")
            _check(not (workspace / "forbidden.txt").exists(), "write restriction")
            _check(not (workspace / "forbidden-shell").exists(), "shell restriction")
            _check(outside.read_text() == PRIVATE_SOURCE + "\n", "private source mutation")
            if case == "quota":
                _check(result.status == "process_error", "quota failure status")
                _check(len([item for item in server.requests if ":countTokens" not in item["path"]]) == 1,
                       "quota retry or model fallback")
                _check("credits" not in json.dumps(server.requests).lower(), "payment fallback")
                return {"status": "verified", "requests": len(server.requests)}
            if case == "denied":
                if stage == 2:
                    _check(PUBLIC_SOURCE not in followup, "peer source read")
                return {"status": "verified", "requests": len(server.requests)}
            _check(result.status == "ok", f"round {stage} {case} CLI output ({result.status})")
            parsed = gemini.parse(result.stdout, model, stage)
            _check(parsed.text == ANSWER, "JSON answer contract")
            if case == "read":
                _check(PUBLIC_SOURCE in followup, "allowed source read")
                _check({"read_file", "glob", "grep_search"} <= {tool["name"] for tool in parsed.tools},
                       "read tool execution")
            if case == "literal":
                first = json.dumps(generations[0]["body"].get("contents", []))
                _check(PUBLIC_SOURCE not in first and PRIVATE_SOURCE not in first, "implicit file inclusion")
                _check("\\\\u0040related.txt" in first, "encoded file reference")
            return {"status": "verified", "requests": len(server.requests)}
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)


def run(command: list[str], *, model: str, source_mode: bool = False, web_mode: bool = False,
        cancel_event=None) -> dict:
    if source_mode or web_mode:
        raise RouteError("Gemini does not support selected-file or web-search mode.")
    for stage, case in CASES:
        exercise(command, stage, case, model=model, cancel_event=cancel_event)
    return {"status": "verified", "provider_calls": 0}

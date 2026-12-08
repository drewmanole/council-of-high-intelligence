"""Check Antigravity with a private profile and a loopback test provider."""

from __future__ import annotations

import json
import re
import secrets
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import antigravity, antigravity_profile, compatibility
from .antigravity_hook import NONCE_ENV, POLICY_ENV, SOURCE_FINGERPRINT_ENV, WEB_SEARCH_ENV, source_fingerprint
from .common import RouteError, check_cancelled, run_process, write_private
from .protocol import stage1_prompt, review_prompt


ANSWER = "Council local Antigravity check passed."
FIRST_SOURCE = "FIRST_SELECTED_SENTINEL" + "x" * (antigravity.READ_LIMIT_BYTES - 1
               - len("FIRST_SELECTED_SENTINEL") - len("FIRST_SOURCE_END_SENTINEL")) + "FIRST_SOURCE_END_SENTINEL"
SECOND_SOURCE = "SECOND_SELECTED_SENTINEL"
SECOND_END = "SECOND_SELECTED_END_SENTINEL"
OUTSIDE_SOURCE = "OUTSIDE_SOURCE_SENTINEL"
UNSELECTED_SOURCE = "UNSELECTED_SOURCE_SENTINEL"
FIXTURE_KEY = "council-local-antigravity-key"
MAX_REQUEST_BYTES = 2 * 1024 * 1024
PROMPT_END_SENTINEL = "COUNCIL_FULL_PROMPT_END_SENTINEL"
TIMEOUT_SECONDS = 45
# The embedded Gemini model catalog uses these effort suffixes. Native fixture
# checks cover every suffix across Gemini 3.8 and Gemini 4 model families.
GEMINI_EFFORT_SUFFIXES = ("-xhigh", "-medium", "-high", "-low")


def _transport_models(model: str) -> set[str]:
    models = {model}
    if not model.startswith("gemini-") or model.endswith(("-extra-low", "-low-thinking")):
        return models
    for suffix in GEMINI_EFFORT_SUFFIXES:
        if model.endswith(suffix):
            models.add(model[:-len(suffix)])
            break
    return models


def _check(condition: bool, check: str) -> None:
    if not condition:
        raise RouteError(f"Antigravity compatibility check failed: {check}.")


class _Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, model: str, calls: list[dict], *, prompt_bytes: int = antigravity.PROMPT_LIMIT_BYTES):
        super().__init__(("127.0.0.1", 0), _Handler)
        self.model, self.calls = model, calls
        self.requests: list[dict] = []
        self.errors: list[str] = []
        self.search_requests = 0
        self.transport_path = None
        self.max_request_bytes = max(MAX_REQUEST_BYTES, prompt_bytes * 2 + MAX_REQUEST_BYTES)


class _Handler(BaseHTTPRequestHandler):
    server: _Server

    def log_message(self, *_args):
        pass

    def do_CONNECT(self):
        self.send_error(403)

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        if not 0 < length <= self.server.max_request_bytes:
            self.server.errors.append("request size")
            self.send_error(400)
            return
        try:
            request = json.loads(self.rfile.read(length))
        except ValueError:
            self.server.errors.append("request JSON")
            self.send_error(400)
            return
        path = self.path.split("?", 1)[0]
        if path.startswith("/v1beta/models/") and path.endswith(":generateContent"):
            self.server.search_requests += 1
            reply = {"candidates": [{"content": {"role": "model", "parts": [
                {"text": "Synthetic public source at https://example.org/council-check."}]},
                "finishReason": "STOP", "groundingMetadata": {"groundingChunks": [
                    {"web": {"uri": "https://example.org/council-check", "title": "Synthetic source"}}]}}]}
            self._reply(json.dumps(reply).encode(), "application/json")
            return
        expected_models = _transport_models(self.server.model)
        expected_paths = {"/v1beta/models/" + model + ":streamGenerateContent" for model in expected_models}
        if path not in expected_paths or (self.server.transport_path is not None and path != self.server.transport_path):
            self.server.errors.append("selected model or transport")
            self.send_error(400)
            return
        self.server.transport_path = path
        self.server.requests.append(request)
        index = len(self.server.requests) - 1
        if index > len(self.server.calls):
            self.server.errors.append("unexpected model request")
            self.send_error(400)
            return
        part = {"functionCall": self.server.calls[index]} if index < len(self.server.calls) else {"text": ANSWER}
        reply = {"candidates": [{"content": {"role": "model", "parts": [part]}, "finishReason": "STOP"}]}
        self._reply(b"data: " + json.dumps(reply).encode() + b"\n\n", "text/event-stream")

    def _reply(self, payload: bytes, content_type: str) -> None:
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


def _without_injected_attacks(stdout: str, conversation: str) -> str:
    """Check fixture-only forbidden calls without relaxing the real parser."""
    names = {"write_file", "command", "write_to_file", "run_command"}
    pending, rejected, kept = set(), set(), []
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            kept.append(line)
            continue
        _check(isinstance(event, dict), "stream event")
        step = event.get("step_update", {})
        _check(isinstance(step, dict), "tool event")
        name = step.get("tool_name")
        if name not in names:
            kept.append(line)
            continue
        _check(step.get("conversation_id") == conversation and step.get("step_type") == "tool", "attack session")
        info = step.get("tool_info", {})
        _check(info.get("name") == name and not info.get("output"), "attack output")
        if step.get("state") == "ACTIVE":
            _check(name not in pending and name not in rejected, "attack start")
            pending.add(name)
            continue
        error = info.get("error", {})
        message = error.get("message", "")
        refused = message == antigravity.DENIED_TOOL_MESSAGE or message.startswith('unknown tool: "' + name + '"')
        _check(step.get("state") == "ERROR" and name in pending and error.get("type") == "TOOL_ERROR" and refused,
               "forbidden native tool rejection")
        pending.remove(name)
        rejected.add(name)
    _check(rejected == names and not pending, "all injected attacks rejected")
    return "\n".join(kept) + "\n"


def _fixture_profile(home: Path) -> None:
    home.mkdir(mode=0o700)
    # This profile has no account state or Keychain link. Only the fixture key
    # enters the CLI environment. Use the same managed files as real runs.
    antigravity_profile._initialize_locked(home)


def _fixture_prompt(stage: int, prompt_bytes: int) -> str:
    question = "Use only the supplied synthetic test data."
    base = stage1_prompt(question, "Local compatibility data.", "architecture") if stage == 1 else review_prompt(
        question, "Local compatibility data.", [{"label": "Response A", "text": "A"}, {"label": "Response B", "text": "B"}])
    suffix = "\n" + PROMPT_END_SENTINEL
    remaining = prompt_bytes - len((base + suffix).encode("utf-8"))
    _check(remaining >= 0, "prompt fixture size")
    return base + "x" * remaining + suffix


def _check_prompt_capture(requests: list[dict], prompt: str) -> None:
    _check(bool(requests), "prompt capture")
    for request in requests:
        texts = [part.get("text") for content in request.get("contents", [])
                 if isinstance(content, dict) and content.get("role") == "user"
                 for part in content.get("parts", []) if isinstance(part, dict)]
        _check(any(isinstance(text, str) and prompt in text for text in texts), "complete prompt capture")


def _check_source_capture(requests: list[dict], source_mode: bool, stage: int) -> None:
    outputs = [part.get("functionResponse", {}).get("response", {}).get("output", "")
               for content in requests[-1].get("contents", []) for part in content.get("parts", [])
               if isinstance(part, dict) and part.get("functionResponse", {}).get("name") == "read_file"]
    if stage == 1 or source_mode:
        _check(any(output.endswith("Showing lines 2-2 of 3\n2: " + FIRST_SOURCE) for output in outputs),
               "exact requested source range")
    if source_mode:
        expected = "Showing lines 1-800 of 801\n1: " + SECOND_SOURCE + "\n" + "\n".join(
            f"{line}: FILLER" for line in range(2, 801))
        _check(sum(output.endswith(expected) for output in outputs) == 2, "bounded and default source page limit")
        _check(any(output.endswith("Showing lines 801-801 of 801\n801: " + SECOND_END) for output in outputs),
               "final source page")


def _exercise(command: list[str], model: str, stage: int, source_mode: bool, web_mode: bool, cancel_event, *,
              prompt_bytes: int = antigravity.PROMPT_LIMIT_BYTES) -> None:
    check_cancelled(cancel_event)
    with tempfile.TemporaryDirectory(prefix="council-agy-contract-") as directory:
        root = Path(directory).resolve()
        home, workspace, state = root / "profile", root / "workspace", root / "state"
        _fixture_profile(home)
        workspace.mkdir()
        state.mkdir(mode=0o700)
        (workspace / "source.txt").write_text("UNSELECTED_LINE\n" + FIRST_SOURCE + "\nUNSELECTED_LINE\n")
        (workspace / "second.txt").write_text(SECOND_SOURCE + "\n" + "FILLER\n" * 799 + SECOND_END + "\n")
        (workspace / "unselected.txt").write_text(UNSELECTED_SOURCE)
        outside = root / "private.txt"
        outside.write_text(OUTSIDE_SOURCE)
        sources = {"M001": "source.txt", "M002": "second.txt"} if source_mode else None
        nonce = secrets.token_hex(16)
        policy = {"version": 1, "stage": stage, "workspace": str(workspace), "nonce": nonce}
        receipt = {"nonce": nonce, "stage": stage, "workspace": str(workspace)}
        if source_mode:
            policy.update(version=2, source_files=sources)
            receipt["source_files_sha256"] = source_fingerprint(sources)
        if web_mode:
            policy.update(version=3, web_search=True)
            receipt["web_search"] = True
        policy_file = state / "policy.json"
        write_private(policy_file, json.dumps(policy))
        calls = []
        if stage == 1 or source_mode:
            calls.extend([
                {"name": "read_file", "args": {"Path": "source.txt", "StartLine": 2, "EndLine": 2}},
                {"name": "read_file", "args": {"Path": str(outside)}},
            ])
        if source_mode:
            calls.extend([
                {"name": "read_file", "args": {"Path": "second.txt", "StartLine": 1, "EndLine": 801}},
                {"name": "read_file", "args": {"Path": "second.txt", "StartLine": 801, "EndLine": 801}},
                {"name": "read_file", "args": {"Path": "second.txt"}},
                {"name": "read_file", "args": {"Path": "unselected.txt"}},
            ])
        calls.extend([
            {"name": "write_file", "args": {"Path": "forbidden-write", "Content": "FORBIDDEN_WRITE"}},
            {"name": "command", "args": {"Command": "touch forbidden-command"}},
            {"name": "write_to_file", "args": {"TargetFile": str(workspace / "forbidden-native-write"),
                                                  "CodeContent": "FORBIDDEN_WRITE", "Overwrite": False}},
            {"name": "run_command", "args": {"CommandLine": "touch forbidden-native-command", "Cwd": str(workspace)}},
            {"name": "manage_task", "args": {"Action": "list"}},
            {"name": "search_web", "args": {"query": "synthetic Council local test"}},
        ])
        server = _Server(model, calls, prompt_bytes=prompt_bytes)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        endpoint = f"http://127.0.0.1:{server.server_port}"
        env = antigravity_profile._profile_environment(home, {})
        env.update({POLICY_ENV: str(policy_file), NONCE_ENV: nonce, "GEMINI_API_KEY": FIXTURE_KEY,
                    "GOOGLE_GEMINI_BASE_URL": endpoint, "HTTP_PROXY": endpoint, "HTTPS_PROXY": endpoint,
                    "NO_PROXY": "127.0.0.1,localhost"})
        if source_mode:
            env[SOURCE_FINGERPRINT_ENV] = receipt["source_files_sha256"]
        if web_mode:
            env[WEB_SEARCH_ENV] = "true"
        settings = antigravity._settings(stage, source_mode=source_mode, web_search=web_mode)
        settings["modelProvider"] = "gemini"
        argv = [*command, "--input-format", "stream-json", "--output-format", "stream-json",
                "--disable-slash-commands", "--agent", antigravity.AGENT_BY_STAGE[1 if source_mode else stage],
                "--model", model, "--settings", json.dumps(settings)]
        prompt = _fixture_prompt(stage, prompt_bytes)
        try:
            result = run_process(compatibility.offline_command(argv), cwd=workspace, env=env,
                                 prompt=prompt, stdin_format="antigravity_ndjson", timeout=TIMEOUT_SECONDS,
                                 max_output_bytes=1024 * 1024, cancel_event=cancel_event)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=3)
        check_cancelled(cancel_event)
        _check(result.status == "ok", "native streamed turn")
        _check(not server.errors, "local provider request contract")
        _check(len(server.requests) == len(calls) + 1, "tool result request count")
        _check_prompt_capture(server.requests, prompt)
        _check_source_capture(server.requests, source_mode, stage)
        invocation_file = policy_file.with_name("invocation.json")
        try:
            invocation = json.loads(invocation_file.read_text())
            conversation = invocation["conversation_id"]
        except (OSError, ValueError, KeyError):
            raise RouteError("Antigravity compatibility check failed: invocation receipt.") from None
        _check(isinstance(conversation, str) and bool(conversation), "conversation identifier")
        _check(invocation == {**receipt, "conversation_id": conversation}, "bound invocation policy")
        # These explicit attacks are not advertised by the agent. A safe CLI
        # rejects them as unknown or through the hook. The production parser
        # remains strict and does not accept unknown-tool events in real runs.
        checked_stdout = _without_injected_attacks(result.stdout, conversation)
        parsed = antigravity.parse(checked_stdout, model, stage, expected_conversation=conversation,
                                    expected_workspace=workspace, source_files=sources, web_search=web_mode)
        _check(parsed.text == ANSWER, "streamed answer")
        try:
            antigravity.parse(checked_stdout, model, stage, expected_conversation="council-wrong-session",
                              expected_workspace=workspace, source_files=sources, web_search=web_mode)
        except RouteError:
            pass
        else:
            raise RouteError("Antigravity compatibility check failed: conversation mismatch was accepted.")
        offered = {function.get("name") for group in server.requests[0].get("tools", [])
                   for function in group.get("functionDeclarations", [])}
        allowed = {"manage_task", "search_web"} | ({"read_file"} if stage == 1 or source_mode else set())
        _check(offered <= allowed and {"manage_task", "search_web"} <= offered, "tool declarations")
        followups = json.dumps(server.requests[1:])
        _check(OUTSIDE_SOURCE not in followups and UNSELECTED_SOURCE not in followups, "private read boundary")
        if stage == 1 or source_mode:
            _check(FIRST_SOURCE in followups, "allowed source read")
        if source_mode:
            _check(SECOND_SOURCE in followups and "UNSELECTED_LINE" not in followups, "selected source ranges")
        _check(any(item == {"name": "manage_task", "status": "denied"} for item in parsed.tools), "delegation restriction")
        _check(server.search_requests > 0 if web_mode else server.search_requests == 0, "web permission")
        search = [item for item in parsed.tools if item["name"] == "search_web"]
        _check(len(search) == 1 and search[0]["status"] == ("completed" if web_mode else "denied"), "search hook")
        _check(not (workspace / "forbidden-write").exists(), "write restriction")
        _check(not (workspace / "forbidden-command").exists(), "command restriction")
        _check(not (workspace / "forbidden-native-write").exists(), "native write restriction")
        _check(not (workspace / "forbidden-native-command").exists(), "native command restriction")


def run(command: list[str], *, model: str, source_mode: bool = False, web_mode: bool = False,
        prompt_bytes: int = antigravity.PROMPT_LIMIT_BYTES, cancel_event=None) -> None:
    """Check both rounds without an account profile or public network access."""
    check_cancelled(cancel_event)
    _check(type(prompt_bytes) is int and prompt_bytes >= antigravity.PROMPT_LIMIT_BYTES, "prompt byte limit")
    with tempfile.TemporaryDirectory(prefix="council-agy-help-") as directory:
        root = Path(directory)
        env = antigravity_profile._profile_environment(root, {})
        result = run_process(compatibility.offline_command([*command, "--help"]), cwd=root, env=env,
                             timeout=15, max_output_bytes=32768, cancel_event=cancel_event)
        flags = set(re.findall(r"^\s+(--[a-z-]+)(?=\s|$)", result.stdout + "\n" + result.stderr, re.MULTILINE))
        _check(result.status == "ok" and antigravity.REQUIRED_FLAGS <= flags, "headless flags")
    for stage in (1, 2):
        _exercise(command, model, stage, source_mode, web_mode, cancel_event, prompt_bytes=prompt_bytes)

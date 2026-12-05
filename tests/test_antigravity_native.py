"""Run the pinned Antigravity executable with a synthetic loopback provider."""

import json
import os
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from council_runtime import antigravity
from council_runtime.antigravity_hook import POLICY_ENV
from council_runtime.antigravity_profile import initialize_profile
from council_runtime.common import run_process
from council_runtime.context import digest
from council_runtime.protocol import INPUT_END, review_prompt, stage1_prompt
from council_runtime.runner import _invoke, _prepare, run_stage


NATIVE_COMMAND = os.environ.get("COUNCIL_NATIVE_AGY_COMMAND")
FIXTURE_MODEL = "gemini-4-carbon-low"
FIXTURE_REPLY = "Fixture Council answer."
OTHER_SESSION = "fixture-unrelated-policy-session"


@unittest.skipUnless(NATIVE_COMMAND, "Set COUNCIL_NATIVE_AGY_COMMAND to test the pinned Antigravity executable")
class NativeAntigravityTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch("council_runtime.antigravity_profile.configure_keychain"))

    def test_managed_policy_with_the_real_cli_and_loopback_provider(self):
        with tempfile.TemporaryDirectory(prefix="council-native-agy-") as directory:
            root = Path(directory).resolve()
            profile = initialize_profile(root / "profile")
            snapshot = root / "snapshot"
            snapshot.mkdir()
            allowed = snapshot / "source.txt"
            allowed.write_text("SNAPSHOT_FILE_CONTENT\n", encoding="utf-8")
            outside = root / "outside.txt"
            outside.write_text("OUTSIDE_FILE_CONTENT\n", encoding="utf-8")
            manifest = {"files": [{"path": allowed.name, "sha256": digest(allowed.read_bytes())}]}
            seat = {
                "id": "fixture-agy", "type": "antigravity", "command": json.loads(NATIVE_COMMAND),
                "version": antigravity.VERSION, "model": FIXTURE_MODEL, "timeout_seconds": 20,
                "auth": {"mode": "google_subscription", "profile_home": str(profile)},
            }
            prompt = "Use the synthetic Council test data."
            for case, stage in (("inside", 1), ("outside", 1), ("task", 2), ("text", 2), ("mismatch", 2)):
                with self.subTest(case=case):
                    state = root / case
                    record, prepared = _prepare(
                        seat, stage, state, snapshot, {}, digest(prompt), prompt_bytes=len(prompt.encode("utf-8")),
                    )
                    self.assertIsNotNone(prepared, record.get("error"))
                    tool = {
                        "inside": {"name": "read_file", "args": {"Path": "source.txt"}},
                        "outside": {"name": "read_file", "args": {"Path": str(outside)}},
                        "task": {"name": "manage_task", "args": {"Action": "list"}},
                    }.get(case)
                    mismatch = case == "mismatch"
                    requests = self.run_fixture(prepared, seat, record, prompt, manifest, tool, mismatch=mismatch)
                    if mismatch:
                        self.assertEqual(len(requests), 1)
                        self.assertEqual(record["status"], "route_error")
                        self.assertIn("does not match the Council policy receipt", record["error"])
                        self.assertFalse(record["text"])
                        self.assertNotIn(OTHER_SESSION, json.dumps(record))
                        continue
                    self.assertEqual(record["status"], "ok", record.get("error"))
                    self.assertEqual(record["text"], FIXTURE_REPLY)
                    self.assertEqual(record["stdout"], "")
                    self.assertEqual(record["stderr"], "")
                    self.assertEqual(len(requests), 2 if tool else 1)
                    declarations = {
                        function["name"] for group in requests[0].get("tools", [])
                        for function in group.get("functionDeclarations", [])
                    }
                    self.assertEqual(declarations, {"read_file", "manage_task", "search_web"} if stage == 1 else {"manage_task", "search_web"})
                    self.assertNotIn("OUTSIDE_FILE_CONTENT", json.dumps(requests))
                    if case == "inside":
                        self.assertIn("SNAPSHOT_FILE_CONTENT", json.dumps(requests[1]))
                    elif tool:
                        self.assertIn("denied by pre-tool hook", json.dumps(requests[1]))

    def test_prompt_limit_keeps_the_full_input_or_skips_the_cli(self):
        with tempfile.TemporaryDirectory(prefix="council-native-limit-") as directory:
            root = Path(directory).resolve()
            profile = initialize_profile(root / "profile")
            snapshot = root / "snapshot"
            snapshot.mkdir()
            seat = {
                "id": "fixture-agy", "type": "antigravity", "command": json.loads(NATIVE_COMMAND),
                "version": antigravity.VERSION, "model": FIXTURE_MODEL, "timeout_seconds": 20,
                "auth": {"mode": "google_subscription", "profile_home": str(profile)},
            }
            labels = ["Response A", "Response B"]
            ballot = [{"label": label, "text": "Check the evidence."} for label in labels]
            review = json.dumps({
                "ranked_critiques": [{"label": label, "assessment": "Compare the examples."} for label in labels],
                "disagreements": [],
            })
            question = "Compare the supplied examples."
            manifest = {"files": []}

            for stage in (1, 2):
                def build_prompt(context):
                    if stage == 1:
                        return stage1_prompt(question, context, "architecture")
                    return review_prompt(question, context, ballot)

                overhead = len(build_prompt("").encode("utf-8"))
                for size in (179_999, 180_000, 180_001):
                    with self.subTest(stage=stage, size=size):
                        filler = size - overhead
                        prompt = build_prompt("я" * (filler // 2) + "x" * (filler % 2))
                        self.assertEqual(len(prompt.encode("utf-8")), size)
                        state = root / f"{stage}-{size}"
                        requests = []

                        def invoke_fixture(participant, record, prepared, prompt, _limits, manifest, labels, _cancel):
                            requests.extend(self.run_fixture(
                                prepared, participant, record, prompt, manifest, None, labels=labels,
                                response_text=review if stage == 2 else FIXTURE_REPLY,
                            ))
                            return record

                        with patch("council_runtime.runner._invoke", side_effect=invoke_fixture):
                            record, = run_stage([seat], stage, prompt, state, snapshot, {},
                                                {"max_output_bytes": 1_000_000}, manifest,
                                                labels if stage == 2 else None)
                        self.assertEqual(record["prompt_bytes"], size)
                        self.assertEqual(record["prompt_limit_bytes"], 180_000)
                        if size > 180_000:
                            self.assertEqual(record["status"], "input_too_large")
                            self.assertEqual(record["attempts"], 0)
                            self.assertEqual(requests, [])
                            self.assertFalse(state.exists())
                            continue
                        self.assertEqual(record["status"], "ok", record.get("error"))
                        if stage == 2:
                            self.assertEqual(record["review_format"], "ranked_critiques")
                            self.assertEqual(record["review"]["ranking"], labels)
                        self.assertEqual(len(requests), 1)
                        contents = requests[0]["contents"]
                        user_text = "\n".join(
                            part.get("text", "") for content in contents if content["role"] == "user"
                            for part in content["parts"]
                        )
                        self.assertIn(prompt.rstrip("\n"), user_text)
                        self.assertIn(INPUT_END, user_text.splitlines())
                        self.assertNotIn("<truncated ", user_text)

    def test_reads_both_selected_sources_in_each_round(self):
        with tempfile.TemporaryDirectory(prefix="council-native-sources-") as directory:
            root = Path(directory).resolve()
            profile = initialize_profile(root / "profile")
            seat = {
                "id": "fixture-agy", "type": "antigravity", "command": json.loads(NATIVE_COMMAND),
                "version": antigravity.VERSION, "model": FIXTURE_MODEL, "timeout_seconds": 20,
                "auth": {"mode": "google_subscription", "profile_home": str(profile)},
            }
            sources = {"M001": "sources/first.md", "M002": "sources/second.md"}
            for stage in (1, 2):
                with self.subTest(stage=stage):
                    workspace = root / f"workspace-{stage}"
                    (workspace / "sources").mkdir(parents=True)
                    (workspace / sources["M001"]).write_text("OUTSIDE_RANGE\nSELECTED_FIRST\nOUTSIDE_RANGE\n")
                    (workspace / sources["M002"]).write_text("SELECTED_SECOND\n")
                    (workspace / "sources/unselected.md").write_text("UNSELECTED_SOURCE\n")
                    manifest = {"files": [
                        {"path": path.relative_to(workspace).as_posix(), "sha256": digest(path.read_bytes())}
                        for path in (workspace / "sources").iterdir()
                    ]}
                    prepared = antigravity.prepare(seat, stage, workspace, root / f"state-{stage}", {}, {},
                                                   source_files=sources)
                    record = {"stage": stage}
                    labels = ["Response A", "Response B"] if stage == 2 else None
                    reply = FIXTURE_REPLY if labels is None else json.dumps({
                        "ranked_critiques": [{"label": label, "assessment": "Compare evidence."} for label in labels],
                        "disagreements": [],
                    })
                    requests = self.run_fixture(prepared, seat, record, "Read the supplied evidence.", manifest, [
                        {"name": "read_file", "args": {"Path": sources["M001"], "StartLine": 2, "EndLine": 2}},
                        {"name": "read_file", "args": {"Path": sources["M002"]}},
                        {"name": "read_file", "args": {"Path": "sources/unselected.md"}},
                    ], labels=labels, response_text=reply)
                    self.assertEqual(record["status"], "ok", record.get("error"))
                    self.assertEqual(record["tool_events"], [
                        {"name": "read_file", "source_id": "M001", "status": "completed"},
                        {"name": "read_file", "source_id": "M002", "status": "completed"},
                        {"name": "read_file", "status": "denied"},
                    ])
                    self.assertIn("SELECTED_FIRST", json.dumps(requests[1]))
                    self.assertIn("SELECTED_SECOND", json.dumps(requests[2]))
                    self.assertNotIn("OUTSIDE_RANGE", json.dumps(requests))
                    self.assertNotIn("UNSELECTED_SOURCE", json.dumps(requests))
                    self.assertIn("denied by pre-tool hook", json.dumps(requests[-1]))
                    if stage == 2:
                        self.assertEqual(record["review"]["ranking"], labels)

    def test_web_tools_are_available_in_both_rounds_and_hook_blocks_commands(self):
        with tempfile.TemporaryDirectory(prefix="council-native-web-") as directory:
            root = Path(directory).resolve()
            profile = initialize_profile(root / "profile")
            for stage in (1, 2):
                workspace = root / f"workspace-{stage}"
                workspace.mkdir()
                seat = {"id": "fixture-agy", "type": "antigravity", "command": json.loads(NATIVE_COMMAND),
                        "version": antigravity.VERSION, "model": FIXTURE_MODEL, "timeout_seconds": 20,
                        "web_search": True,
                        "auth": {"mode": "google_subscription", "profile_home": str(profile)}}
                prepared = antigravity.prepare(seat, stage, workspace, root / f"state-{stage}", {}, {})
                record = {"stage": stage}
                requests = self.run_fixture(prepared, seat, record, "Find public information.", {"files": []}, [
                    {"name": "search_web", "args": {"query": "synthetic Council evidence"}},
                    {"name": "manage_task", "args": {"Action": "list"}},
                ])
                self.assertEqual(record["status"], "ok", record.get("error"))
                declarations = {function["name"] for group in requests[0].get("tools", [])
                                for function in group.get("functionDeclarations", [])}
                self.assertIn("search_web", declarations)
                self.assertEqual([item["name"] for item in record["tool_events"]], ["search_web", "manage_task"])
                self.assertEqual(record["tool_events"][-1]["status"], "denied")
                self.assertNotIn("denied by pre-tool hook", json.dumps(requests[1]))
                self.assertEqual(record["tool_events"][0]["status"], "completed")
                self.assertIn("denied by pre-tool hook", json.dumps(requests[2]))

    def run_fixture(self, prepared, seat, record, prompt, manifest, tool, *, mismatch=False, labels=None,
                    response_text=FIXTURE_REPLY):
        requests = []
        tool_calls = tool if isinstance(tool, list) else [tool] if tool else []

        class Fixture(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                return

            def do_CONNECT(self):
                self.send_error(403)

            def do_POST(self):
                if not self.path.startswith("/v1beta/models/"):
                    self.send_error(403)
                    return
                request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                if ":generateContent" in self.path:
                    response = json.dumps({"candidates": [{"content": {"role": "model", "parts": [
                        {"text": "Synthetic public source at https://example.org/evidence."}]},
                        "finishReason": "STOP", "groundingMetadata": {"groundingChunks": [
                            {"web": {"uri": "https://example.org/evidence", "title": "Synthetic evidence"}}]}}]}).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(response)))
                    self.end_headers()
                    self.wfile.write(response)
                    return
                requests.append(request)
                index = len(requests) - 1
                reply = {"functionCall": tool_calls[index]} if index < len(tool_calls) else {"text": response_text}
                candidate = {"content": {"role": "model", "parts": [reply]}, "finishReason": "STOP"}
                response = b"data: " + json.dumps({"candidates": [candidate]}).encode() + b"\n\n"
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(response)))
                self.end_headers()
                self.wfile.write(response)

        server = ThreadingHTTPServer(("127.0.0.1", 0), Fixture)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        endpoint = f"http://127.0.0.1:{server.server_port}"
        # Only this test uses a synthetic key and the loopback endpoint.
        prepared.env.update(GEMINI_API_KEY="synthetic-council-key", GOOGLE_GEMINI_BASE_URL=endpoint,
                            HTTP_PROXY=endpoint, HTTPS_PROXY=endpoint, NO_PROXY="127.0.0.1,localhost")
        index = prepared.argv.index("--settings") + 1
        settings = json.loads(prepared.argv[index])
        settings["modelProvider"] = "gemini"
        prepared.argv[index] = json.dumps(settings)

        def confirm_native_receipt(*args, **kwargs):
            result = run_process(*args, **kwargs)
            if result.status != "ok":
                return result
            initial = json.loads(result.stdout.splitlines()[0])
            self.assertEqual(initial["event"], "init")
            receipt = Path(prepared.env[POLICY_ENV]).with_name("invocation.json")
            policy = json.loads(receipt.read_text(encoding="utf-8"))
            self.assertEqual(policy["conversation_id"], initial["conversation_id"])
            if mismatch:
                policy["conversation_id"] = OTHER_SESSION
                receipt.write_text(json.dumps(policy), encoding="utf-8")
            return result

        try:
            with patch("council_runtime.runner.run_process", side_effect=confirm_native_receipt):
                _invoke(seat, record, prepared, prompt, {"max_output_bytes": 1_000_000}, manifest, labels)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=3)
        return requests


if __name__ == "__main__":
    unittest.main()

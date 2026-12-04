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
from council_runtime.runner import _invoke, _prepare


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
                    record, prepared = _prepare(seat, stage, state, snapshot, {}, digest(prompt))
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
                    self.assertEqual(declarations, {"read_file", "manage_task"} if stage == 1 else {"manage_task"})
                    self.assertNotIn("OUTSIDE_FILE_CONTENT", json.dumps(requests))
                    if case == "inside":
                        self.assertIn("SNAPSHOT_FILE_CONTENT", json.dumps(requests[1]))
                    elif tool:
                        self.assertIn("denied by pre-tool hook", json.dumps(requests[1]))

    def run_fixture(self, prepared, seat, record, prompt, manifest, tool, *, mismatch=False):
        requests = []

        class Fixture(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                return

            def do_CONNECT(self):
                self.send_error(403)

            def do_POST(self):
                if not self.path.startswith("/v1beta/models/"):
                    self.send_error(403)
                    return
                requests.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
                first_request = len(requests) == 1
                reply = {"functionCall": tool} if tool and first_request else {"text": FIXTURE_REPLY}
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
                _invoke(seat, record, prepared, prompt, {"max_output_bytes": 1_000_000}, manifest, None)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=3)
        return requests


if __name__ == "__main__":
    unittest.main()

"""Test the Codex CLI route without a provider request."""

from __future__ import annotations

import base64
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from council_runtime import codex_exec, runner
from council_runtime.common import RouteError, write_private


class CodexExecTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.root = Path(root.name)
        self.auth = self.root / "original.json"
        self.participant = {
            "id": "seat-codex",
            "type": "codex_exec",
            "model": codex_exec.MODEL,
            "reasoning_effort": codex_exec.EFFORT,
            "version": codex_exec.VERSION,
            "command": ["/fixture/codex"],
            "auth": {"mode": "chatgpt_file", "path": str(self.auth)},
            "timeout_seconds": 60,
        }

    def login(self, seconds=600):
        payload = base64.urlsafe_b64encode(json.dumps({"exp": int(time.time()) + seconds}).encode()).decode()
        return {
            "auth_mode": "chatgpt", "last_refresh": "2026-12-03T00:00:00Z",
            "tokens": {"access_token": f"header.{payload}.signature",
                       "id_token": "fixture-identity", "account_id": "fixture-account",
                       "refresh_token": "fixture-refresh"},
        }

    def test_login_must_be_private_current_and_chatgpt_only(self):
        write_private(self.auth, json.dumps(self.login(seconds=1)))
        with self.assertRaisesRegex(RouteError, "near expiry"):
            codex_exec._read_login(self.auth, 120)
        source = self.login()
        write_private(self.auth, json.dumps(source))
        self.auth.chmod(0o644)
        with self.assertRaisesRegex(RouteError, "private ChatGPT login"):
            codex_exec._read_login(self.auth, 120)
        source["OPENAI_API_KEY"] = "fixture-key"
        write_private(self.auth, json.dumps(source))
        with self.assertRaisesRegex(RouteError, "private ChatGPT login"):
            codex_exec._read_login(self.auth, 120)

    def test_both_stages_use_an_empty_workspace_and_transient_login(self):
        original = json.dumps(self.login())
        write_private(self.auth, original)
        snapshot = self.root / "snapshot"
        snapshot.mkdir()
        (snapshot / "snapshot.txt").write_text("fixture")
        model = {"slug": codex_exec.MODEL, "supported_reasoning_levels": [{"effort": codex_exec.EFFORT}],
                 "tool_mode":"code_mode_only", "shell_type":"unified_exec", "supports_search_tool": True}
        local_outputs = [
            SimpleNamespace(status="ok", stdout=f"codex-cli {codex_exec.VERSION}"),
            SimpleNamespace(status="ok", stdout=json.dumps({"models": [model]})),
        ] * 2
        with (patch.object(runner, "resolve_command", return_value=["/fixture/codex"]),
              patch.object(codex_exec, "_copy_binary", return_value=Path("/fixture/codex")),
              patch.object(codex_exec, "run_process", side_effect=local_outputs)):
            for stage in (1, 2):
                _, prepared = runner._prepare(self.participant, stage, self.root, snapshot, {}, "fixture",
                                              prompt_bytes=0)
                self.assertIsNotNone(prepared)
                self.assertEqual(list(prepared.cwd.iterdir()), [])
                isolated = Path(prepared.env["CODEX_HOME"])
                auth_json = isolated / "auth.json"
                self.assertFalse(auth_json.exists())
                with self.assertRaisesRegex(RuntimeError, "fixture"):
                    with prepared.execution_guard():
                        self.assertEqual(os.stat(auth_json).st_mode & 0o777, 0o600)
                        self.assertEqual(json.loads(auth_json.read_text())["tokens"]["refresh_token"], "")
                        raise RuntimeError("fixture")
                self.assertFalse(auth_json.exists())
                selected, = json.loads((isolated / "council-models.json").read_text())["models"]
                self.assertEqual(selected["tool_mode"], "direct")
                self.assertEqual(selected["shell_type"], "disabled")
                self.assertFalse(selected["supports_search_tool"])
        self.assertEqual(self.auth.read_text(), original)

    def test_response_requires_the_exact_model_and_effort(self):
        result = {"model": codex_exec.MODEL, "reasoning_effort": codex_exec.EFFORT, "text": "Fixture answer."}
        self.assertEqual(codex_exec.parse(json.dumps(result), codex_exec.MODEL, 1).text, "Fixture answer.")
        with self.assertRaisesRegex(RouteError, "different model"):
            codex_exec.parse(json.dumps({**result, "reasoning_effort": "medium"}), codex_exec.MODEL, 2)

"""Check launch option delivery without provider requests."""

import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import council


class TimeoutCLITests(unittest.TestCase):
    def test_invalid_extension_options_fail_before_launch(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            question = root / "question.txt"
            question.write_text("Compare the supplied options.", encoding="utf-8")
            config_path = root / "config.json"
            base = {"schema_version": 1, "participants": [
                {"id": name, "type": "openai-compatible", "model": f"fixture/{name}",
                 "base_url": "https://example.invalid/v1", "auth": {"mode": "env", "env": "FIXTURE_KEY"}}
                for name in ("one", "two")
            ]}
            cases = (
                ({}, ["--max-extensions", "-1"], "nonnegative integer"),
                ({}, ["--timeout-seconds", "600", "--max-extensions", "2"], "not both"),
                ({"auto_timeout": {"grace_seconds": 300}}, [], "Use auto_timeout.max_extensions"),
                ({"auto_timeout": {"max_seconds": 1200}}, [], "Use auto_timeout.max_extensions"),
            )
            for command in ("preflight", "run", "start"):
                for changes, options, message in cases:
                    with self.subTest(command=command, options=options, changes=changes):
                        config_path.write_text(json.dumps({**base, **changes}), encoding="utf-8")
                        output = root / "run"
                        args = ["council.py", command, "--config", str(config_path), *options]
                        if command != "preflight":
                            args += ["--mode", "architecture", "--question-file", str(question),
                                     "--output", str(output)]
                        stderr = io.StringIO()
                        with (patch.object(sys, "argv", args),
                              patch("council_runtime.common.subprocess.Popen",
                                    side_effect=AssertionError("No process expected")),
                              contextlib.redirect_stderr(stderr)):
                            self.assertEqual(council.main(), 1)
                        self.assertIn(message, stderr.getvalue())
                        self.assertFalse(output.exists())

    def test_extension_override_reaches_each_launch_operation(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            question = root / "question.txt"
            question.write_text("Compare the supplied options.", encoding="utf-8")
            for command, operation, result in (
                ("preflight", "preflight", {"status": "ready"}),
                ("start", "start_job", {"start_exit_code": 0}),
                ("run", "run_council", {"status": "complete", "pipeline_status": "awaiting_chairman",
                                        "chairman": {"status": "awaiting_codex"}, "counts": {}}),
            ):
                with self.subTest(command=command):
                    args = ["council.py", command, "--config", str(root / "config.json"),
                            "--max-extensions", "0", "--no-auto-timeout"]
                    if command != "preflight":
                        args += ["--mode", "architecture", "--question-file", str(question),
                                 "--output", str(root / "run")]
                    with (patch.object(sys, "argv", args),
                          patch.object(council, "load_config", return_value={"participants": []}),
                          patch.object(council, operation, return_value=result) as invoke,
                          patch.object(council, "collection_exit_code", return_value=0),
                          contextlib.redirect_stdout(io.StringIO())):
                        self.assertEqual(council.main(), 0)
                    self.assertEqual(invoke.call_args.kwargs["max_extensions_override"], 0)
                    self.assertIs(invoke.call_args.kwargs["auto_override"], False)


if __name__ == "__main__":
    unittest.main()

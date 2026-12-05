"""Check web research orchestration without a provider request."""

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from council_runtime.common import RouteError
from council_runtime.context import ContextError
from council_runtime.protocol import review_prompt, stage1_prompt
from council_runtime.runner import _report, run_stage


class WebSearchTests(unittest.TestCase):
    def test_web_research_is_allowed_in_both_prompts_and_keeps_ballot_schema(self):
        ballot = [{"label": "Response A", "text": "A public source."}]
        for files in (False, True):
            first = stage1_prompt("Find a teacher", "Sources", "architecture", file_mode=files, web_search=True)
            second = review_prompt("Find a teacher", "Sources", ballot, file_mode=files, web_search=True)
            for prompt in (first, second):
                self.assertIn("Cite source URLs", prompt)
                self.assertIn("private personal data", prompt)
                self.assertNotIn("fetch external content", prompt)
            self.assertIn("ranked_critiques", second)
        self.assertIn("fetch external content", stage1_prompt("Q", "C", "architecture"))

    def test_web_route_preparation_failure_prevents_every_model_request(self):
        participants = [{"id": "ready", "web_search": True}, {"id": "missing", "web_search": True}]
        def prepare(participant, *args, **kwargs):
            record = {"participant_id": participant["id"], "error": "Search is unavailable."}
            return record, object() if participant["id"] == "ready" else None
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with (patch("council_runtime.runner._prepare", side_effect=prepare),
                  patch("council_runtime.runner._invoke") as invoke,
                  patch("council_runtime.runner.utc_now", return_value="now")):
                with self.assertRaises(ContextError):
                    run_stage(participants, 1, "Q", root, root, {}, {}, {})
                invoke.assert_not_called()

    def test_report_retains_observed_search_events(self):
        event = {"tool": "web_search", "status": "completed", "query": "public teacher profiles"}
        record = {"participant_id": "seat-one", "model": "model", "route": {"type": "codex_exec"},
                  "status": "ok", "tool_events": [event], "text": "A source URL."}
        state = {"status": "partial", "chairman": {"status": "pending"},
                 "counts": {"valid_reviews": 0}, "stage1": [record], "stage2": [], "label_map": {}, "ranking": [], "disagreements": []}
        self.assertIn("public teacher profiles", _report(state))
        record["tool_events"] = [{"name": "search_web", "status": "completed"}]
        self.assertIn("search_web", _report(state))

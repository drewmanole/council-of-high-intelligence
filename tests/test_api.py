"""Direct API parser and credential isolation checks; no network calls."""

import copy
import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from council_runtime import api  # noqa: E402
from council_runtime.common import RouteError, clean_environment  # noqa: E402


def valid_response():
    return {"model": "chosen-model", "choices": [{"finish_reason": "stop", "message": {"content": "Evidence-based answer."}}]}


class ApiTests(unittest.TestCase):
    def test_only_exact_model_and_normal_completion_are_accepted(self):
        parsed = api.parse(json.dumps(valid_response()), "chosen-model", 1)
        self.assertEqual(parsed.text, "Evidence-based answer.")
        self.assertEqual(parsed.observed_models, ["chosen-model"])
        self.assertEqual(parsed.tools, [])
        for model in [None, "fallback-model", "chosen-model-preview", ["chosen-model"]]:
            response = valid_response()
            response["model"] = model
            with self.subTest(model=model), self.assertRaises(RouteError):
                api.parse(json.dumps(response), "chosen-model", 1)
        for finish in [None, "length", "tool_calls", "content_filter", "error"]:
            response = valid_response()
            response["choices"][0]["finish_reason"] = finish
            with self.subTest(finish=finish), self.assertRaises(RouteError):
                api.parse(json.dumps(response), "chosen-model", 1)

    def test_malformed_root_choice_message_and_content_are_per_seat_errors(self):
        for response in [None, [], True, 1, "answer", {}, {"error": {"message": "provider rejected"}}]:
            with self.subTest(response=response), self.assertRaises(RouteError):
                api.parse(json.dumps(response), "chosen-model", 1)
        for choices in [None, {}, "choice", [], [None], [[]], ["answer"], [1], [True],
                        valid_response()["choices"] * 2]:
            response = valid_response()
            response["choices"] = choices
            with self.subTest(choices=choices), self.assertRaises(RouteError):
                api.parse(json.dumps(response), "chosen-model", 1)
        for message in [None, [], "answer", 1, True, {}, {"content": None}, {"content": []}, {"content": " "}]:
            response = valid_response()
            response["choices"][0]["message"] = message
            with self.subTest(message=message), self.assertRaises(RouteError):
                api.parse(json.dumps(response), "chosen-model", 1)

    def test_no_tools_even_if_provider_returns_a_normal_finish_reason(self):
        for field in ["tool_calls", "function_call"]:
            response = valid_response()
            response["choices"][0]["message"][field] = [{"name": "read_file", "arguments": {"path": "/private"}}]
            with self.subTest(field=field), self.assertRaises(RouteError):
                api.parse(json.dumps(response), "chosen-model", 1)

    def test_invalid_or_deeply_nested_json_is_a_route_error(self):
        for text in ["", "not JSON", "{} trailing", "[" * 2000 + "0" + "]" * 2000]:
            with self.subTest(length=len(text)), self.assertRaises(RouteError):
                api.parse(text, "chosen-model", 1)

    def test_selected_secret_is_only_in_child_environment_and_redaction_list(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state, workspace = root / "private", root / "workspace"
            state.mkdir()
            workspace.mkdir()
            config = {"id": "api-seat", "type": "openai-compatible", "model": "chosen-model",
                      "base_url": "https://api.example.invalid/v1/",
                      "auth": {"mode": "env", "env": "SELECTED_KEY"}}
            selected_secret = "fixture-selected-key-never-a-real-secret"
            other_secret = "fixture-unselected-key-never-a-real-secret"
            env = clean_environment(state, [sys.executable])
            original_env = copy.deepcopy(env)
            prepared = api.prepare(config, 1, workspace, state, env, {
                "SELECTED_KEY": selected_secret, "OPENAI_API_KEY": other_secret,
                "HTTP_PROXY": "http://unselected.invalid", "NODE_OPTIONS": "--preload unrelated.js",
            })
            self.assertEqual(env, original_env)
            self.assertEqual(prepared.env["COUNCIL_API_KEY"], selected_secret)
            self.assertNotIn("OPENAI_API_KEY", prepared.env)
            self.assertNotIn("HTTP_PROXY", prepared.env)
            self.assertNotIn("NODE_OPTIONS", prepared.env)
            self.assertEqual(prepared.secrets, [selected_secret])
            self.assertNotIn(selected_secret, json.dumps(prepared.argv))
            self.assertNotIn(selected_secret, json.dumps(prepared.metadata))
            self.assertNotIn(selected_secret, (state / "api-request.json").read_text())
            self.assertNotIn(other_secret, json.dumps(prepared.env))
            request = json.loads((state / "api-request.json").read_text())
            self.assertEqual(request["url"], "https://api.example.invalid/v1/chat/completions")
            self.assertEqual(request["model"], "chosen-model")
            self.assertIn("-I", prepared.argv)
            self.assertEqual(prepared.metadata["context_scope"], "supplied_materials_only")
            self.assertEqual(prepared.metadata["tools"], [])
            self.assertEqual(prepared.metadata["retries"], 0)
            self.assertEqual(prepared.metadata["fallback"], "disabled")

    def test_missing_selected_auth_cannot_use_other_provider_credentials(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = {"id": "api-seat", "type": "openai-compatible", "model": "chosen-model",
                      "base_url": "https://api.example.invalid/v1", "auth": {"mode": "env", "env": "SELECTED_KEY"}}
            with self.assertRaisesRegex(RouteError, "Missing API credential"):
                api.prepare(config, 2, root, root, {}, {"OPENAI_API_KEY": "fixture-unselected-key"})
            invalid_key = "fixture-invalid\nkey"
            with self.assertRaisesRegex(RouteError, "forbidden character") as error:
                api.prepare(config, 2, root, root, {}, {"SELECTED_KEY": invalid_key})
            self.assertNotIn(invalid_key, str(error.exception))


if __name__ == "__main__":
    unittest.main()

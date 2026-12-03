from __future__ import annotations

import io
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from council_runtime import codex_worker as worker


MODEL = "gpt-6.2-astra"
THREAD = "thread-1"
TURN = "turn-1"
ANSWER = {"id": "answer-1", "type": "agentMessage", "phase": "final_answer", "text": "Answer."}


def reply(request_id: int, result: dict) -> dict:
    return {"id": request_id, "result": result}


def event(method: str, **params) -> dict:
    return {"method": method, "params": {"threadId": THREAD, **params}}


def stream(*messages: dict) -> io.BytesIO:
    return io.BytesIO(b"".join(json.dumps(message).encode("utf-8") + b"\n" for message in messages))


def thread_result(**replacement) -> dict:
    return {
        "thread": {"id": THREAD}, "model": MODEL, "modelProvider": "openai",
        "reasoningEffort": "high", "sandbox": {"type": "readOnly", "networkAccess": False},
        "cwd": str(Path.cwd()), "approvalPolicy": "never", "instructionSources": [],
        **replacement,
    }


def turn_result(status: str, items: list | None = None) -> dict:
    return {"id": TURN, "status": status, "items": items if items is not None else []}


class CodexWorkerTests(unittest.TestCase):
    def exchange(self, *events: dict, stage: int = 1, thread: dict | None = None):
        outgoing = io.BytesIO()
        rpc = worker._Rpc(stream(reply(1, {}), reply(2, thread or thread_result()), *events), outgoing)
        result = worker.collect(rpc, "Synthetic prompt.", MODEL, "high", stage)
        return result, [json.loads(line) for line in outgoing.getvalue().splitlines()]

    def test_accepts_only_disabled_remote_control(self):
        rpc = worker._Rpc(io.BytesIO(), io.BytesIO())
        method, _ = rpc.notification(event("remoteControl/status/changed", status="disabled"))
        self.assertEqual(method, "remoteControl/status/changed")
        with self.assertRaisesRegex(worker.WorkerError, "policy"):
            rpc.notification(event("remoteControl/status/changed", status="connected", environmentId="fixture"))

    def test_uses_one_text_only_turn_and_checks_early_notifications(self):
        result, requests = self.exchange(
            event("turn/started", turn=turn_result("inProgress")),
            event("item/started", turnId=TURN, item=ANSWER),
            reply(3, {"turn": turn_result("inProgress")}),
            event("item/completed", turnId=TURN, item=ANSWER),
            event("turn/completed", turn=turn_result("completed", [ANSWER])),
        )
        self.assertEqual(result, {"model": MODEL, "reasoning_effort": "high", "text": "Answer."})
        self.assertEqual([request["method"] for request in requests],
                         ["initialize", "initialized", "thread/start", "turn/start"])
        initial, turn = (request["params"] for request in requests[2:])
        self.assertEqual(initial["environments"], [])
        self.assertEqual(turn["environments"], [])
        self.assertEqual(initial["dynamicTools"], [])
        self.assertIs(initial["allowProviderModelFallback"], False)
        self.assertIs(initial["ephemeral"], True)
        self.assertEqual(turn["effort"], "high")
        self.assertNotIn("outputSchema", turn)

    def test_requests_the_peer_review_schema(self):
        _, requests = self.exchange(
            reply(3, {"turn": turn_result("inProgress")}),
            event("item/completed", turnId=TURN, item=ANSWER),
            event("turn/completed", turn=turn_result("completed")),
            stage=2,
        )
        schema = requests[-1]["params"]["outputSchema"]
        self.assertCountEqual(schema["required"], ("critiques", "ranking", "disagreements"))
        self.assertFalse(schema["additionalProperties"])

    def test_rejects_model_and_access_mismatches_before_sending_prompt(self):
        for changed, code in (
            ({"model": "gpt-6.2-sol"}, "unavailable"),
            ({"reasoningEffort": "medium"}, "unavailable"),
            ({"modelProvider": "custom"}, "unavailable"),
            ({"sandbox": {"type": "readOnly", "networkAccess": True}}, "policy"),
            ({"instructionSources": ["/unexpected/instructions"]}, "policy"),
        ):
            with self.subTest(changed=changed):
                output = io.BytesIO()
                rpc = worker._Rpc(stream(reply(1, {}), reply(2, thread_result(**changed))), output)
                with self.assertRaisesRegex(worker.WorkerError, f"^{code}$"):
                    worker.collect(rpc, "Private prompt.", MODEL, "high", 1)
                self.assertNotIn(b"Private prompt", output.getvalue())

    def test_rejects_tools_and_unexpected_server_requests(self):
        tool = {"id": "tool-1", "type": "commandExecution"}
        for notification in (
            event("item/started", turnId=TURN, item=tool),
            {"method": "item/tool/call", "params": {}, "id": 5},
            event("turn/completed", turn=turn_result("completed", [tool])),
        ):
            with self.subTest(notification=notification):
                with self.assertRaisesRegex(worker.WorkerError, "^policy$"):
                    self.exchange(reply(3, {"turn": turn_result("inProgress")}), notification)

    def test_rejects_invalid_and_ambiguous_completion(self):
        answer = event("item/completed", turnId=TURN, item=ANSWER)
        for events in (
            (answer,),
            (answer, answer, event("turn/completed", turn=turn_result("completed"))),
            (answer, event("turn/completed", turn=turn_result("failed"))),
            (answer, event("turn/completed", turn={**turn_result("completed"), "id": "other"})),
        ):
            with self.subTest(events=events):
                with self.assertRaisesRegex(worker.WorkerError, "^protocol$"):
                    self.exchange(reply(3, {"turn": turn_result("inProgress")}), *events)

    def test_limits_lines_and_replaces_provider_errors_with_fixed_codes(self):
        rpc = worker._Rpc(io.BytesIO(b"long line\n"), io.BytesIO())
        with patch.object(worker, "MAX_LINE", 3), self.assertRaisesRegex(worker.WorkerError, "^protocol$"):
            rpc.receive()
        with self.assertRaisesRegex(worker.WorkerError, "^quota$"):
            self.exchange(
                reply(3, {"turn": turn_result("inProgress")}),
                event("error", error={"codexErrorInfo": "usageLimitExceeded", "message": "Private detail."}),
            )

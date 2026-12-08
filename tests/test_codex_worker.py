from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from council_runtime import codex_worker as worker
from council_runtime.event_journal import EventJournal


MODEL = "fixture-codex-model"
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
    def exchange(self, *events: dict, stage: int = 1, thread: dict | None = None, source_files=None,
                 web_search=False, journal=None, effort="high"):
        outgoing = io.BytesIO()
        rpc = worker._Rpc(stream(reply(1, {}), reply(2, thread or thread_result(reasoningEffort=effort)), *events), outgoing, journal)
        result = worker.collect(rpc, "Synthetic prompt.", MODEL, effort, stage, source_files, web_search)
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
        self.assertEqual(turn["collaborationMode"]["mode"], "default")

    def test_settings_notification_must_preserve_the_checked_session_policy(self):
        expected = {"threadId": THREAD, "model": MODEL, "modelProvider": "openai", "effort": "high", "cwd": "/fixture"}
        settings = {key: expected[key] for key in ("model", "modelProvider", "effort", "cwd")}
        settings.update(environments=[], approvalPolicy="never", disabledPluginIds=[],
                        sandboxPolicy={"type": "readOnly", "networkAccess": False},
                        collaborationMode={"mode": "default", "settings": {"model": MODEL, "reasoning_effort": "high"}})
        rpc = worker._Rpc(io.BytesIO(), io.BytesIO())
        rpc.expected_settings = expected
        rpc.notification(event("thread/settings/updated", threadSettings=settings))
        invalid = [{"model": "other"}, {"modelProvider": "other"}, {"effort": "low"}, {"cwd": "/outside"},
                   {"environments": [{}]}, {"approvalPolicy": "on-request"}, {"disabledPluginIds": ["other"]},
                   {"sandboxPolicy": {"type": "workspaceWrite", "networkAccess": False}},
                   {"collaborationMode": {"mode": "plan", "settings": {"model": MODEL, "reasoning_effort": "high"}}}]
        for changed in invalid:
            with self.subTest(changed=changed), self.assertRaises(worker.WorkerError) as caught:
                rpc.notification(event("thread/settings/updated", threadSettings={**settings, **changed}))
            self.assertEqual(caught.exception.error_code, "policy_violation")
        with self.assertRaises(worker.WorkerError):
            rpc.notification(event("thread/settings/updated", threadId="other", threadSettings=settings))

    def test_requests_the_peer_review_schema(self):
        _, requests = self.exchange(
            reply(3, {"turn": turn_result("inProgress")}),
            event("item/completed", turnId=TURN, item=ANSWER),
            event("turn/completed", turn=turn_result("completed")),
            stage=2,
        )
        schema = requests[-1]["params"]["outputSchema"]
        self.assertCountEqual(schema["required"], ("ranked_critiques", "disagreements"))
        items = schema["properties"]["ranked_critiques"]["items"]
        self.assertCountEqual(items["required"], ("label", "assessment"))
        self.assertFalse(items["additionalProperties"])
        self.assertFalse(schema["additionalProperties"])

    def test_compaction_preserves_search_and_read_evidence_in_both_rounds(self):
        search = {"id": "search-1", "type": "webSearch", "query": "fixture", "action": None}
        compact = {"id": "compact-1", "type": "contextCompaction"}
        arguments = {"source_id": "M001"}
        read = {"id": "read-1", "type": "dynamicToolCall", "tool": "read_material",
                "arguments": arguments, "status": "inProgress"}
        with tempfile.TemporaryDirectory() as directory, patch.object(Path, "cwd", return_value=Path(directory)):
            (Path(directory) / "one.md").write_text("Fixture source.\n", encoding="utf-8")
            for stage in (1, 2):
                with self.subTest(stage=stage):
                    path = Path(directory) / f"events-{stage}.jsonl"
                    journal = EventJournal(path.resolve(), 65536, "seat-codex", stage)
                    result, requests = self.exchange(
                        event("item/started", turnId=TURN, item=compact),
                        reply(3, {"turn": turn_result("inProgress")}),
                        event("item/completed", turnId=TURN, item=search),
                        event("item/started", turnId=TURN, item=read),
                        {**event("item/tool/call", turnId=TURN, callId="read-1", tool="read_material",
                                 arguments=arguments), "id": 7},
                        event("item/completed", turnId=TURN, item={**read, "status": "completed"}),
                        event("item/completed", turnId=TURN, item=compact),
                        event("thread/compacted", turnId=TURN),
                        event("item/completed", turnId=TURN, item=ANSWER),
                        event("turn/completed", turn=turn_result("completed", [search, compact, ANSWER])),
                        stage=stage, source_files={"M001": "one.md"}, web_search=True, journal=journal,
                    )
                    self.assertEqual(result["text"], "Answer.")
                    self.assertEqual(len(result["source_reads"]), 1)
                    self.assertEqual(len(result["web_events"]), 1)
                    records = [json.loads(line) for line in path.read_text().splitlines()]
                    self.assertEqual([record["kind"] for record in records],
                                     ["compaction", "web", "read", "compaction", "compaction"])
                    self.assertEqual([record["data"]["status"] for record in records if record["kind"] == "compaction"],
                                     ["started", "completed", "completed"])
                    self.assertEqual("outputSchema" in requests[3]["params"], stage == 2)

    def test_compaction_rejects_other_threads_and_turns(self):
        compact = {"id": "compact-1", "type": "contextCompaction"}
        for stage in (1, 2):
            for method in ("item/started", "item/completed", "thread/compacted"):
                for change in ({"threadId": "other"}, {"turnId": "other"}, {"turnId": None}):
                    with self.subTest(stage=stage, method=method, change=change):
                        params = {"turnId": TURN, **({"item": compact} if method != "thread/compacted" else {}),
                                  **change}
                        with self.assertRaises(worker.WorkerError) as caught:
                            self.exchange(reply(3, {"turn": turn_result("inProgress")}), event(method, **params), stage=stage)
                        self.assertEqual(caught.exception.error_code, "protocol_error")
                        self.assertIn(caught.exception.error_details["check"], {"thread_id", "turn_id"})

    def test_completed_evidence_survives_a_later_policy_error(self):
        search = {"id": "search-1", "type": "webSearch", "query": "fixture", "action": None}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "events.jsonl"
            journal = EventJournal(path.resolve(), 65536, "seat-codex", 1)
            with self.assertRaises(worker.WorkerError) as caught:
                self.exchange(reply(3, {"turn": turn_result("inProgress")}),
                              event("item/completed", turnId=TURN, item=search),
                              event("item/started", turnId=TURN,
                                    item={"id": "exec-1", "type": "commandExecution", "command": "private text"}),
                              web_search=True, journal=journal)
            with patch.object(sys, "stderr", io.StringIO()) as stderr:
                self.assertEqual(worker._failure(caught.exception, journal), 1)
                diagnostic = json.loads(stderr.getvalue())
            records = [json.loads(line) for line in path.read_text().splitlines()]
            self.assertEqual([record["kind"] for record in records], ["web", "failure"])
            self.assertEqual(diagnostic["error_code"], "policy_violation")
            self.assertEqual(diagnostic["error_details"]["item_type"], "commandExecution")
            self.assertNotIn("private text", path.read_text() + json.dumps(diagnostic))

    def test_journal_accepts_all_supported_web_action_shapes(self):
        actions = [None, {"type": "other"}, {"type": "search", "query": None, "queries": None},
                   {"type": "openPage", "url": "https://example.org/page"},
                   {"type": "findInPage", "url": None, "pattern": None}]
        for action in actions:
            with self.subTest(action=action), tempfile.TemporaryDirectory() as directory:
                path = Path(directory).resolve() / "events.jsonl"
                journal = EventJournal(path, 65536, "seat-codex", 1)
                search = {"id": "search-1", "type": "webSearch", "query": "fixture", "action": action}
                result, _ = self.exchange(reply(3, {"turn": turn_result("inProgress")}),
                                          event("item/completed", turnId=TURN, item=search),
                                          event("item/completed", turnId=TURN, item=ANSWER),
                                          event("turn/completed", turn=turn_result("completed", [search, ANSWER])),
                                          web_search=True, journal=journal)
                self.assertEqual(result["web_events"][0]["action"], action)
                self.assertEqual(json.loads(path.read_text())["kind"], "web")

    def test_read_evidence_is_saved_before_the_tool_reply(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(Path, "cwd", return_value=Path(directory)):
            (Path(directory) / "one.md").write_text("Fixture\n", encoding="utf-8")
            path = Path(directory).resolve() / "events.jsonl"
            journal = EventJournal(path, 65536, "seat-codex", 1)
            arguments = {"source_id": "M001"}
            item = {"id": "read-1", "type": "dynamicToolCall", "tool": "read_material",
                    "arguments": arguments, "status": "inProgress"}
            original = worker._Rpc.tool_result

            def tool_result(rpc, request_id, content, success):
                self.assertEqual(json.loads(path.read_text())["kind"], "read")
                return original(rpc, request_id, content, success)

            with patch.object(worker._Rpc, "tool_result", tool_result):
                self.exchange(reply(3, {"turn": turn_result("inProgress")}),
                              event("item/started", turnId=TURN, item=item),
                              {**event("item/tool/call", turnId=TURN, callId="read-1", tool="read_material",
                                       arguments=arguments), "id": 7},
                              event("item/completed", turnId=TURN, item={**item, "status": "completed"}),
                              event("item/completed", turnId=TURN, item=ANSWER),
                              event("turn/completed", turn=turn_result("completed", [ANSWER])),
                              source_files={"M001": "one.md"}, journal=journal)

    def test_unknown_events_have_safe_specific_diagnostics(self):
        fixtures = [event("item/newNotification", token="secret"),
                    event("item/completed", turnId=TURN, item={"id": "new", "type": "futureItem", "text": "secret"})]
        for fixture in fixtures:
            with self.subTest(fixture=fixture), self.assertRaises(worker.WorkerError) as caught:
                self.exchange(reply(3, {"turn": turn_result("inProgress")}), fixture)
            self.assertEqual(caught.exception.error_code, "unsupported_event")
            details = caught.exception.error_details
            self.assertEqual(details["phase"], "collect")
            self.assertEqual(details["method"], fixture["method"])
            self.assertNotIn("secret", json.dumps(details))
        self.assertEqual(worker.safe_details({"method": "unsafe\nsecret", "command": "secret", "check": "safe"}),
                         {"check": "safe"})
        for credential in ("eyJhbGciOiJIUzI1NiJ9.payload.signature", "sk-proj-fixture-secret-123456",
                           "ghp_FixtureCredential123456789", "A" * 64):
            with self.subTest(credential=credential):
                self.assertEqual(worker.safe_details({key: credential for key in
                                                      ("phase", "method", "item_type", "check", "tool")}), {})

    def test_main_opens_the_journal_before_the_server(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "events.jsonl"
            environment = {"COUNCIL_CODEX_EVENT_LOG": str(path), "COUNCIL_CODEX_EVENT_LIMIT": "65536",
                           "COUNCIL_CODEX_PARTICIPANT_ID": "seat-codex"}
            environment["COUNCIL_CODEX_EVENT_LOG"] = str(path.resolve())
            with (patch.dict(os.environ, environment),
                  patch.object(sys, "argv", ["worker.py", "/fixture/codex", MODEL, "high", "2"]),
                  patch.object(sys, "stdin", io.TextIOWrapper(io.BytesIO(b"Prompt"))),
                  patch.object(sys, "stderr", io.StringIO()) as stderr,
                  patch.object(worker, "run", side_effect=worker.WorkerError("unsupported_event", method="new/event")) as run):
                self.assertEqual(worker.main(), 1)
                self.assertIsInstance(run.call_args.kwargs["journal"], EventJournal)
            diagnostic = json.loads(stderr.getvalue())
            records = [json.loads(line) for line in path.read_text().splitlines()]
            self.assertEqual(records[0]["stage"], 2)
            self.assertEqual(records[0]["data"], diagnostic)

    def test_compaction_summary_is_recorded_once_and_malformed_items_fail(self):
        compact = {"id": "compact-1", "type": "contextCompaction"}
        for stage in (1, 2):
            with self.subTest(stage=stage), tempfile.TemporaryDirectory() as directory:
                path = Path(directory).resolve() / "events.jsonl"
                journal = EventJournal(path, 65536, "seat-codex", stage)
                self.exchange(reply(3, {"turn": turn_result("inProgress")}),
                              event("item/completed", turnId=TURN, item=ANSWER),
                              event("turn/completed", turn=turn_result("completed", [compact, ANSWER])),
                              stage=stage, journal=journal)
                records = [json.loads(line) for line in path.read_text().splitlines()]
                self.assertEqual([record["data"] for record in records],
                                 [{"id": "compact-1", "status": "completed", "method": "turn/completed"}])
        for item in ({"type": "contextCompaction"}, {**compact, "id": ""}, {**compact, "id": 3}):
            with self.subTest(item=item), self.assertRaises(worker.WorkerError) as caught:
                self.exchange(reply(3, {"turn": turn_result("inProgress")}),
                              event("item/completed", turnId=TURN, item=item))
            self.assertEqual(caught.exception.error_code, "protocol_error")

    def test_passive_compaction_tolerates_extensions_and_repeated_notifications(self):
        compact = {"id": "compact-1", "type": "contextCompaction", "futureMetadata": {"command": "private"}}
        self.assertEqual(worker._check_item(compact), {"id": "compact-1", "type": "contextCompaction"})
        start = event("item/started", turnId=TURN, item=compact)
        end = event("item/completed", turnId=TURN, item=compact)
        for stage in (1, 2):
            for observations in ((start, start, end, end), (end, start),
                                 (start, event("thread/compacted", turnId=TURN)), (start,)):
                with self.subTest(stage=stage, observations=observations), tempfile.TemporaryDirectory() as directory:
                    path = Path(directory).resolve() / "events.jsonl"
                    journal = EventJournal(path, 65536, "seat-codex", stage)
                    result, _ = self.exchange(reply(3, {"turn": turn_result("inProgress")}), *observations,
                                              event("item/completed", turnId=TURN, item=ANSWER),
                                              event("turn/completed", turn=turn_result("completed", [ANSWER])),
                                              stage=stage, journal=journal)
                    self.assertEqual(result["text"], "Answer.")
                    records = [json.loads(line)["data"] for line in path.read_text().splitlines()]
                    self.assertEqual(len(records), len({json.dumps(record, sort_keys=True) for record in records}))
                    self.assertNotIn("private", path.read_text())
                    incomplete = [record for record in records if record["status"] == "incomplete"]
                    self.assertEqual(bool(incomplete), observations == (start,))

    def test_selected_sources_are_read_by_id_in_both_rounds(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(Path, "cwd", return_value=Path(directory)):
            (Path(directory) / "one.md").write_text("First\nSecond\nThird\n", encoding="utf-8")
            (Path(directory) / "two.md").write_text("Other\n", encoding="utf-8")
            files = {"M001": "one.md", "M002": "two.md"}
            for stage in (1, 2):
                with self.subTest(stage=stage):
                    calls = [
                        ("call-1", 7, {"source_id": "M001", "start_line": 2, "line_count": 1}),
                        ("call-2", "request-2", {"source_id": "M002"}),
                    ]
                    events = []
                    for call_id, request_id, arguments in calls:
                        item = {"id": call_id, "tool": "read_material", "type": "dynamicToolCall",
                                "arguments": arguments, "status": "inProgress"}
                        events.extend((
                            event("item/started", turnId=TURN, item=item),
                            {**event("item/tool/call", turnId=TURN, callId=call_id,
                                     tool="read_material", arguments=arguments), "id": request_id},
                            event("serverRequest/resolved", requestId=request_id),
                            event("item/completed", turnId=TURN, item={**item, "status": "completed", "success": True}),
                        ))
                    # The first tool request can arrive before the turn/start reply.
                    result, messages = self.exchange(
                        *events[:2], reply(3, {"turn": turn_result("inProgress")}), *events[2:],
                        event("item/completed", turnId=TURN, item=ANSWER),
                        event("turn/completed", turn=turn_result("completed", [ANSWER])),
                        stage=stage, source_files=files,
                    )
                    tool, = messages[2]["params"]["dynamicTools"]
                    self.assertEqual((tool["type"], tool["name"]), ("function", "read_material"))
                    self.assertEqual(messages[2]["params"]["environments"], [])
                    self.assertEqual("outputSchema" in messages[3]["params"], stage == 2)
                    self.assertEqual(result["source_reads"], [
                        {"source_id": "M001", "status": "completed", "start_line": 2, "end_line": 2},
                        {"source_id": "M002", "status": "completed", "start_line": 1, "end_line": 1},
                    ])
                    replies = [json.loads(message["result"]["contentItems"][0]["text"]) for message in messages[4:]]
                    self.assertEqual([response["text"] for response in replies], ["Second\n", "Other\n"])
                    self.assertEqual(replies[0]["next"]["start_line"], 3)
                    self.assertNotIn(directory, messages[4]["result"]["contentItems"][0]["text"])

    def test_live_search_is_audited_in_both_rounds_without_environment_tools(self):
        search = {"id": "search-1", "type": "webSearch", "query": "teacher fees",
                  "action": {"type": "search", "queries": ["teacher fees"]}}
        for stage in (1, 2):
            with self.subTest(stage=stage):
                result, requests = self.exchange(
                    event("item/started", turnId=TURN, item=search),
                    reply(3, {"turn": turn_result("inProgress")}),
                    event("item/completed", turnId=TURN, item=search),
                    event("item/completed", turnId=TURN, item=ANSWER),
                    event("turn/completed", turn=turn_result("completed", [search, ANSWER])),
                    stage=stage, web_search=True, source_files={"M001": "one.md"},
                )
                self.assertEqual(result["web_events"], [{"tool": "web_search", "id": "search-1",
                    "status": "completed", "query": "teacher fees", "action": search["action"]}])
                self.assertEqual(result["source_reads"], [])
                self.assertEqual(requests[2]["params"]["environments"], [])
                self.assertEqual(requests[2]["params"]["sandbox"], "read-only")
                self.assertEqual(requests[2]["params"]["dynamicTools"][0]["name"], "read_material")
                self.assertEqual("outputSchema" in requests[3]["params"], stage == 2)
        with self.assertRaisesRegex(worker.WorkerError, "policy"):
            self.exchange(reply(3, {"turn": turn_result("inProgress")}),
                          event("item/completed", turnId=TURN, item=search))
        for kind in ("commandExecution", "fileChange", "mcpToolCall"):
            with self.subTest(kind=kind), self.assertRaisesRegex(worker.WorkerError, "policy"):
                self.exchange(reply(3, {"turn": turn_result("inProgress")}),
                              event("item/started", turnId=TURN, item={"id": "bad", "type": kind}),
                              web_search=True)
        with self.assertRaisesRegex(worker.WorkerError, "protocol"):
            self.exchange(reply(3, {"turn": turn_result("inProgress")}),
                          {"method": "item/completed", "params": {"threadId": "other", "turnId": TURN,
                                                                  "item": search}}, web_search=True)

    def test_worker_accepts_configured_model_ids(self):
        for model in ("fixture-model-alpha", "different-model-beta"):
            argv = ["worker.py", "/fixture/codex", model, "high", "1", "--web-search"]
            with (self.subTest(model=model), patch.object(sys, "argv", argv),
                  patch.object(sys, "stdin", io.TextIOWrapper(io.BytesIO(b"Prompt"), encoding="utf-8")),
                  patch.object(sys, "stdout", io.StringIO()), patch.object(worker, "run", return_value={}) as run):
                self.assertEqual(worker.main(), 0)
                self.assertEqual(run.call_args.args[1], model)
                self.assertTrue(run.call_args.args[-1])

    def test_selected_effort_reaches_worker_server_and_turn(self):
        for effort in ("medium", "xhigh"):
            with self.subTest(effort=effort):
                result, requests = self.exchange(
                    reply(3, {"turn": turn_result("inProgress")}),
                    event("item/completed", turnId=TURN, item=ANSWER),
                    event("turn/completed", turn=turn_result("completed", [ANSWER])), effort=effort)
                self.assertEqual(result["reasoning_effort"], effort)
                turn = requests[-1]["params"]
                self.assertEqual(turn["effort"], effort)
                self.assertEqual(turn["collaborationMode"]["settings"]["reasoning_effort"], effort)
                argv = ["worker.py", "/fixture/codex", MODEL, effort, "1"]
                with (patch.object(sys, "argv", argv),
                      patch.object(sys, "stdin", io.TextIOWrapper(io.BytesIO(b"Prompt"), encoding="utf-8")),
                      patch.object(sys, "stdout", io.StringIO()), patch.object(worker, "run", return_value={}) as run):
                    self.assertEqual(worker.main(), 0)
                    self.assertEqual(run.call_args.args[2], effort)
                with (patch.object(worker.subprocess, "Popen") as popen,
                      patch.object(worker, "collect", return_value={})):
                    worker.run("/fixture/codex", MODEL, effort, 1, "Prompt")
                self.assertIn('model_reasoning_effort="' + effort + '"', popen.call_args.args[0])
                with self.assertRaises(worker.WorkerError):
                    self.exchange(thread=thread_result(reasoningEffort="high"), effort=effort)

    def test_server_command_rejects_invalid_effort_before_launch(self):
        for effort in ("", "bad effort", "high\n", None):
            with self.subTest(effort=effort), self.assertRaises(worker.WorkerError):
                worker.server_command("/fixture/codex", False, effort)

    def test_worker_rejects_invalid_model_ids_before_starting_server(self):
        for model in ("", "bad model", "bad\nmodel", "x" * 201, "\ud800"):
            argv = ["worker.py", "/fixture/codex", model, "high", "1"]
            with (self.subTest(model=repr(model)), patch.object(sys, "argv", argv),
                  patch.object(sys, "stderr", io.StringIO()), patch.object(worker, "run") as run):
                self.assertEqual(worker.main(), 1)
                run.assert_not_called()

    def test_only_live_search_flag_changes_the_native_server_command(self):
        for enabled in (False, True):
            with self.subTest(enabled=enabled), patch.object(worker.subprocess, "Popen") as popen:
                with patch.object(worker, "collect", return_value={}) as collect:
                    worker.run("/fixture/codex", MODEL, "high", 1, "Prompt", web_search=enabled)
                argv = popen.call_args.args[0]
                self.assertIn('web_search="live"' if enabled else 'web_search="disabled"', argv)
                for feature in ("shell_tool", "unified_exec", "apps", "plugins", "standalone_web_search", "goals", "view_image", "image_generation"):
                    position = argv.index(feature)
                    self.assertEqual(argv[position - 1], "--disable")
                self.assertEqual(collect.call_args.args[-1], enabled)

    def test_tool_rejects_other_sessions_and_side_effects(self):
        arguments = {"source_id": "M001"}
        item = {"id": "call-1", "tool": "read_material", "type": "dynamicToolCall",
                "arguments": arguments, "status": "inProgress"}
        call = {"turnId": TURN, "callId": item["id"], "tool": "read_material", "arguments": arguments}
        for changed in ({"threadId": "other-thread"}, {"turnId": "other-turn"}, {"callId": "other-call"},
                        {"tool": "exec_command"}, {"namespace": "fs"}, {"arguments": {"path": "/outside"}}):
            with self.subTest(changed=changed), patch.object(worker, "_read_source") as read:
                with self.assertRaisesRegex(worker.WorkerError, "^policy$"):
                    self.exchange(
                        reply(3, {"turn": turn_result("inProgress")}),
                        event("item/started", turnId=TURN, item=item),
                        {**event("item/tool/call", **{**call, **changed}), "id": 7},
                        source_files={"M001": "one.md"},
                    )
                read.assert_not_called()
        for kind in ("commandExecution", "fileChange", "mcpToolCall"):
            with self.subTest(kind=kind), self.assertRaisesRegex(worker.WorkerError, "^policy$"):
                self.exchange(
                    reply(3, {"turn": turn_result("inProgress")}),
                    event("item/started", turnId=TURN, item={"id": "forbidden", "type": kind}),
                    source_files={"M001": "one.md"},
                )

    def test_unknown_source_is_denied_and_utf8_excerpt_can_continue(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(Path, "cwd", return_value=Path(directory)):
            path = Path(directory) / "one.md"
            path.write_text("Привет\nOther\n", encoding="utf-8")
            with patch.object(worker, "MAX_SOURCE_CHUNK", 7):
                args = {"source_id": "M001"}
                excerpts = []
                files = {"M001": path.name}
                while args is not None:
                    result, read, success = worker._read_source(args, files)
                    self.assertTrue(success)
                    excerpts.append(result["text"])
                    args = {"source_id": "M001", **result["next"]} if result["next"] else None
                    self.assertLessEqual(len(excerpts), 4)
                self.assertEqual("".join(excerpts), path.read_text(encoding="utf-8"))
                self.assertEqual(read["start_line"], 2)
                with patch.object(worker, "_read_beneath") as open_source:
                    _, audit, success = worker._read_source({"source_id": "one.md"}, files)
                    self.assertFalse(success)
                    self.assertIsNone(audit)
                    open_source.assert_not_called()
            destination = Path(directory) / "linked.md"
            destination.symlink_to(path)
            _, _, success = worker._read_source({"source_id": "M001"}, {"M001": destination.name})
            self.assertFalse(success)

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

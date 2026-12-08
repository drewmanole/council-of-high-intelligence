"""Exercise selected sources without sending requests to providers."""

import json
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from council_runtime import context
from council_runtime.common import CollectionCancelled, ParsedResponse, PreparedCommand, RouteError
from council_runtime.runner import run_council


class SourceFiles:
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.paths = [self.root / folder / "notes.md" for folder in ("one", "two")]
        for index, path in enumerate(self.paths, 1):
            path.parent.mkdir()
            path.write_text(f"Opening.\nSelected source {index}.\n", encoding="utf-8")

    def freeze(self, paths, name="snapshot", **options):
        return context.freeze_sources(paths, self.root / name, max_file_bytes=1_000,
                                      max_total_bytes=2_000, **options)


class SourceSnapshotTests(SourceFiles, unittest.TestCase):
    def test_selected_codex_attachment_can_be_copied(self):
        attachment = self.root / ".codex/attachments/example/notes.md"
        attachment.parent.mkdir(parents=True)
        attachment.write_text("Selected attachment.\n", encoding="utf-8")
        with patch.object(context.Path, "home", return_value=self.root):
            manifest, aliases = self.freeze([attachment])
        self.assertEqual(aliases[str(attachment)], "M001")
        self.assertEqual(manifest["files"][0]["name"], "notes.md")
        self.assertEqual((self.root / "snapshot/materials/M001.txt").read_bytes(), attachment.read_bytes())

    def test_nonregular_files_and_symbolic_links_fail(self):
        link = self.root / "linked.md"
        link.symlink_to(self.paths[0])
        directory_link = self.root / "linked-directory"
        directory_link.symlink_to(self.paths[0].parent, target_is_directory=True)
        fifo = self.root / "named-pipe"
        os.mkfifo(fifo)
        for index, path in enumerate((link, directory_link / "notes.md", fifo, self.root / "missing.md")):
            with self.subTest(path=path), self.assertRaisesRegex(context.ContextError, "Cannot copy source M001"):
                self.freeze([path], name=f"snapshot-{index}")

    def test_source_changed_during_preparation_fails(self):
        read = context._read_beneath

        def replace_after_read(*args, **kwargs):
            saved = read(*args, **kwargs)
            self.paths[0].write_text("Updated contents.\n", encoding="utf-8")
            return saved

        with (patch.object(context, "_read_beneath", side_effect=replace_after_read),
              self.assertRaisesRegex(context.ContextError, "The source changed")):
            self.freeze(self.paths)

    def test_limits_and_utf8_are_required(self):
        for index, limits in enumerate((
            {"max_total_bytes": 30, "max_file_bytes": 100},
            {"max_total_bytes": 100, "max_file_bytes": 10},
        )):
            with self.subTest(limits=limits), self.assertRaises(context.ContextError):
                context.freeze_sources(self.paths, self.root / f"limited-{index}", **limits)
        self.paths[0].write_bytes(b"\xff")
        with self.assertRaisesRegex(context.ContextError, "UTF-8"):
            self.freeze(self.paths)

    def test_cancellation_stops_a_source_read(self):
        event = threading.Event()
        read = os.read

        def cancel_after_chunk(*args):
            data = read(*args)
            event.set()
            return data

        with patch.object(context.os, "read", side_effect=cancel_after_chunk), self.assertRaises(CollectionCancelled):
            self.freeze(self.paths, cancel_event=event)
        self.assertEqual(list((self.root / "snapshot/materials").iterdir()), [])


class FileCouncilTests(SourceFiles, unittest.TestCase):
    def collect(self, *, types=("opencode", "antigravity", "codex_exec"), unavailable=None,
                long_answers=False, agy_prompt_limit=180_000, expect_failure=False,
                overflow_policy="continue_partial", incomplete_request_read=False):
        output = self.root / "run"
        expected = [path.read_text(encoding="utf-8") for path in self.paths]
        config = {
            "schema_version": 1,
            "overflow_policy": overflow_policy,
            "participants": [
                {"id": kind, "type": kind, "model": "fixture-" + kind, "auth": {"mode": "fixture"},
                 "command": [sys.executable]} for kind in types
            ],
            "limits": {"max_context_bytes": 20_000, "max_file_bytes": 1_024,
                       "max_snapshot_bytes": 2_000, "max_output_bytes": 100_000},
        }
        for participant in config["participants"]:
            kind = participant["type"]
            participant["auth"] = {"mode": "env", "env": "FIXTURE_KEY"}
            if kind == "opencode":
                participant["model"] = "venice/fixture-opencode"
            elif kind == "antigravity":
                participant["auth"] = {"mode": "google_subscription", "profile_home": "~/fixture-profile"}
                participant["limits"] = {"max_prompt_bytes": agy_prompt_limit}
            elif kind == "codex_exec":
                participant["auth"] = {"mode": "chatgpt_file", "path": "~/fixture-auth.json"}
                participant["reasoning_effort"] = "medium"
            elif kind == "openai-compatible":
                participant["base_url"] = "https://fixture.invalid/v1"
                participant.pop("command")
        calls = {}
        workspaces = {}
        lock = threading.Lock()
        program = (
            "import json,sys; from pathlib import Path; "
            "print(json.dumps([sys.stdin.read(), [Path(path).read_text() for path in sys.argv[1:]]]))"
        )

        def prepare(participant, stage, workspace, _state, env, _source_env, *, source_files, **_):
            seat = participant["id"]
            if unavailable == (seat, stage):
                raise RouteError("The selected route requires a profile refresh.")
            self.assertTrue({"M001", "M002"}.issubset(source_files))
            actual = sorted(p.relative_to(workspace).as_posix() for p in workspace.rglob("*") if p.is_file())
            self.assertEqual(actual, sorted(source_files.values()))
            workspaces[seat, stage] = workspace

            def parse(stdout, _model, response_stage):
                prompt, observed = json.loads(stdout)
                self.assertEqual(response_stage, stage)
                self.assertEqual(observed[:2], expected)
                request_files = [(identifier, content) for identifier, content in zip(source_files, observed)
                                 if identifier not in {"M001", "M002"}]
                canonical = request_files[0][1] if request_files else prompt
                if request_files and source_files[request_files[0][0]].endswith(".json"):
                    canonical = "".join(json.loads(canonical))
                self.assertTrue(json.loads((output / "run.json").read_bytes())["context_ready_at"])
                self.assertNotIn(str(self.paths[0]), prompt)
                self.assertIn("Compare M001 and M002.", canonical)
                self.assertNotIn(expected[0], canonical)
                self.assertNotIn("label_map", canonical)
                with lock:
                    if not calls:
                        self.paths[0].write_text("Changed after the snapshot.\n", encoding="utf-8")
                    calls[seat, stage] = canonical
                if stage == 1:
                    text = "Use the selected evidence." + (" A detailed answer." * 260 if long_answers else "")
                else:
                    answers, _ = json.JSONDecoder().raw_decode(canonical.split("Anonymous answers (JSON data):\n")[1])
                    text = json.dumps({
                        "ranked_critiques": [{"label": row["label"], "assessment": "Check the source."}
                                              for row in answers],
                        "disagreements": [],
                    })
                tools = [
                    {"source_id": "M001", "status": "completed", "start_line": 1, "end_line": 2},
                    {"source_id": "M002", "status": "completed", "start_line": 2, "end_line": 2},
                ]
                if not incomplete_request_read:
                    tools.extend({"source_id": identifier, "status": "completed", "start_line": 1,
                                  "end_line": content.count("\n") + (not content.endswith("\n"))}
                                 for identifier, content in request_files)
                return ParsedResponse(text, tools=tools)

            return PreparedCommand([sys.executable, "-c", program, *source_files.values()], env, workspace,
                                   parse_response=parse, keep_raw_output=False)

        def run():
            return run_council(
                config, question=f"Compare {self.paths[0]} and {self.paths[1]}.", mode="architecture",
                repo=None, materials=[], diff_ref=None, include=[], output=output, source_paths=self.paths,
            )

        with patch("council_runtime.runner.adapter_for", return_value=SimpleNamespace(prepare=prepare)):
            if expect_failure:
                with self.assertRaises(RouteError):
                    run()
                state = json.loads((output / "run.json").read_bytes())
            else:
                state = run()
        return state, calls, workspaces, output

    def test_same_sources_both_rounds_and_three_valid_ballots(self):
        state, calls, workspaces, output = self.collect()
        self.assertEqual(state["counts"], {"configured": 3, "answers": 3, "valid_reviews": 3})
        for stage in (1, 2):
            self.assertEqual(len({prompt for (_, round_number), prompt in calls.items() if round_number == stage}), 1)
            for row in state[f"stage{stage}"]:
                self.assertEqual([item["source_id"] for item in row["source_reads"]], ["M001", "M002"])
        self.assertEqual([row["name"] for row in state["source_files"]], ["notes.md", "notes.md"])
        self.assertEqual(len(set(workspaces.values())), 6)
        self.assertTrue(all(not folder.exists() for folder in workspaces.values()))
        report = (output / "report.md").read_text()
        self.assertIn("M001. Full line coverage.", report)
        self.assertIn("M002. Partial line coverage.", report)

    def test_unavailable_route_stops_stage_one_for_everyone(self):
        state, calls, _, _ = self.collect(unavailable=("antigravity", 1), expect_failure=True,
                                        overflow_policy="require_all")
        self.assertEqual(calls, {})
        self.assertNotIn("context_ready_at", state)
        self.assertEqual(state["status"], "failed")
        self.assertIn("antigravity", state["collection_error"])
        self.assertTrue(all(row["attempts"] == 0 for row in state["stage1"]))

    def test_unavailable_route_stops_stage_two_for_everyone(self):
        state, calls, _, _ = self.collect(unavailable=("antigravity", 2), overflow_policy="require_all")
        self.assertEqual(len(calls), 3)
        self.assertTrue(all(stage == 1 for _, stage in calls))
        self.assertEqual(state["counts"]["answers"], 3)
        self.assertIn("antigravity", state["stage2_skip_reason"])

    def test_unsupported_route_stops_everyone_before_model_calls(self):
        state, calls, _, _ = self.collect(types=("opencode", "openai-compatible"), expect_failure=True,
                                        overflow_policy="require_all")
        self.assertEqual(calls, {})
        self.assertEqual(state["status"], "failed")
        self.assertIn("openai-compatible", state["collection_error"])
        self.assertNotIn("context_ready_at", state)

    def test_long_anonymous_answers_use_complete_file_delivery(self):
        state, calls, _, output = self.collect(long_answers=True, agy_prompt_limit=3_000)
        self.assertEqual(len(calls), 6)
        self.assertEqual(state["counts"]["answers"], 3)
        self.assertEqual(state["counts"]["valid_reviews"], 3)
        record = next(row for row in state["stage2"] if row["participant_id"] == "antigravity")
        self.assertEqual(record["delivery"]["method"], "files")
        full_request = output / record["delivery"]["artifact_path"] / "full-request.txt"
        self.assertEqual(full_request.read_text(), (output / "stage2-prompt.txt").read_text())
        self.assertEqual(calls["antigravity", 2], full_request.read_text())
        if record["delivery"]["packet_encoding"] == "json_string_chunks":
            packet = full_request.with_suffix(".json").read_text()
            self.assertEqual("".join(json.loads(packet)), full_request.read_text())
            source = next(item for item in record["delivery"]["source_manifest"]
                          if item["id"] in record["delivery"]["required_source_ids"])
            self.assertEqual(source["lines"], packet.count("\n") + int(not packet.endswith("\n")))
        self.assertIn("A detailed answer.", calls["antigravity", 2])

    def test_default_policy_keeps_ready_routes_with_selected_sources(self):
        state, calls, _, _ = self.collect(unavailable=("antigravity", 1))
        self.assertEqual(state["counts"], {"configured": 3, "answers": 2, "valid_reviews": 2})
        self.assertEqual(len(calls), 4)
        unavailable = next(row for row in state["stage1"] if row["participant_id"] == "antigravity")
        self.assertEqual(unavailable["status"], "unavailable")
        self.assertEqual(unavailable["attempts"], 0)

    def test_file_delivery_requires_confirmed_complete_request_reads(self):
        state, _, _, _ = self.collect(long_answers=True, agy_prompt_limit=3_000, incomplete_request_read=True)
        record = next(row for row in state["stage2"] if row["participant_id"] == "antigravity")
        self.assertEqual(record["status"], "input_incomplete")
        self.assertIn("complete request was not read", record["error"])
        self.assertEqual(state["counts"]["valid_reviews"], 2)

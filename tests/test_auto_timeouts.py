"""Automatic request budgets with controlled clocks and local execution fixtures."""

from contextlib import contextmanager
import concurrent.futures
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from council_runtime.common import ParsedResponse, PreparedCommand, ProcessResult, RouteError
from council_runtime.config import validate_config
from council_runtime.preflight import preflight
from council_runtime.runner import _invoke, _report, run_stage
from council_runtime.timeouts import TimeoutController, auto_settings, extend_timeout, timeout_status


ROOT = Path(__file__).resolve().parents[1]


def configuration(count=3, **changes):
    return dict({"schema_version": 1, "timeout_seconds": 600, "participants": [
        {"id": f"seat-{index}", "type": "openai-compatible", "model": f"fixture-{index}",
         "base_url": "https://example.invalid/v1", "auth": {"mode": "env", "env": "FIXTURE_KEY"}}
        for index in range(count)]}, **changes)


class Clock:
    def __init__(self):
        self.elapsed = 0

    def monotonic(self):
        return 1000 + self.elapsed

    def time(self):
        return 1_700_000_000 + self.elapsed


class History:
    def __init__(self, estimates=None, error=None):
        self.estimates = estimates or {}
        self.error = error
        self.observations = []
        self.lookups = []
        self.record_attempts = 0

    def estimate(self, participant, *, mode, stage, kind="initial"):
        self.lookups.append((participant["id"], mode, stage, kind))
        if self.error:
            raise self.error
        value = self.estimates.get((participant["id"], stage))
        return {"estimate_seconds": value, "samples": 30 if value is not None else 0,
                "reason": "ready" if value is not None else "insufficient_history"}

    def record(self, participant, **observation):
        self.record_attempts += 1
        if self.error:
            raise self.error
        self.observations.append((participant["id"], observation))


class AutomaticTimeoutTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.output = Path(self.temp.name) / "run"
        self.output.mkdir()
        self.clock = Clock()
        self.history = History()
        self.live = {}
        self.config = configuration()
        self.participants = self.config["participants"]

    def tearDown(self):
        self.temp.cleanup()

    @contextmanager
    def controller(self, config=None, **options):
        with patch("council_runtime.timeouts.time", self.clock), \
                TimeoutController(self.output, config or self.config, history=self.history, **options) as controller:
            try:
                yield controller
            finally:
                for context, _, _, _ in list(self.live.values()):
                    context.__exit__(None, None, None)
                self.live.clear()

    def start(self, controller, index, stage=1, kind="initial", credential_expires_at=None):
        participant = self.participants[index]
        context = controller.request(participant["id"], stage, credential_expires_at, kind=kind)
        budget = context.__enter__()
        self.live[budget.key] = context, participant, stage, self.clock.elapsed
        return budget

    def finish(self, controller, budget, status="ok", process_status="ok"):
        context, participant, stage, started = self.live.pop(budget.key)
        budget.record_process(ProcessResult("answer", "", 0, process_status, self.clock.elapsed - started))
        context.__exit__(None, None, None)
        controller.complete(participant, stage, budget, status)

    def state(self):
        return json.loads((self.output / "timeouts.json").read_text())

    def plan(self, stage=1):
        return self.state()["stages"][str(stage)]

    def late_quorum(self, controller):
        controller.begin_stage(self.participants, 1)
        first, second, third = [self.start(controller, index) for index in range(3)]
        self.clock.elapsed = 120
        self.finish(controller, first)
        self.clock.elapsed = 540
        self.finish(controller, second)
        return third

    def test_default_automation_and_explicit_fixed_launch(self):
        self.assertTrue(auto_settings(self.config)["enabled"])
        settings = auto_settings(self.config, override=900)
        self.assertFalse(settings["enabled"])
        self.assertEqual(settings["reason"], "launch_fixed")
        with self.controller(override=900) as controller:
            controller.begin_stage(self.participants, 1)
            self.assertEqual(controller.selected(self.participants[0], 1)["timeout_seconds"], 900)

    def test_unconfigured_base_uses_ten_minutes_and_two_half_base_extensions(self):
        self.config.pop("timeout_seconds")
        with self.controller() as controller:
            third = self.late_quorum(controller)
            plan = self.plan()
            self.assertEqual((plan["configured_seconds"], plan["base_seconds"],
                              plan["step_seconds"], plan["max_seconds"]), (600, 600, 300, 1200))
            self.assertEqual(self.state()["participants"]["seat-2"]["source"], "default")
            self.clock.elapsed = 600
            self.assertEqual(third.remaining(), 300)
            self.clock.elapsed = 900
            self.assertEqual(third.remaining(), 300)
            self.clock.elapsed = 1200
            self.assertLessEqual(third.remaining(), 0)
            self.assertEqual(self.plan()["extensions_used"], 2)

    def test_launch_conflict_is_rejected(self):
        with self.assertRaisesRegex(RouteError, "not both"):
            auto_settings(self.config, override=900, auto_override=True)

    def test_disabled_and_different_personal_limits_keep_their_values(self):
        self.config["participants"][0]["timeout_seconds"] = 900
        with self.controller() as controller:
            controller.begin_stage(self.participants, 1)
            self.assertEqual(controller.selected(self.participants[0], 1)["timeout_seconds"], 900)
            self.assertEqual(controller.selected(self.participants[1], 1)["timeout_seconds"], 600)
            self.assertEqual(self.state()["automatic"]["reason"], "different_participant_limits")

    def test_large_base_keeps_automation_and_uses_the_system_cap(self):
        self.config["timeout_seconds"] = 1800
        with self.controller() as controller:
            controller.begin_stage(self.participants, 1)
            self.assertEqual(controller.selected(self.participants[0], 1)["timeout_seconds"], 1800)
            self.assertTrue(self.state()["automatic"]["enabled"])
            self.assertEqual(self.plan()["step_seconds"], 900)
            self.assertEqual(self.plan()["max_seconds"], 3600)

    def test_early_quorum_waits_until_the_budget_boundary(self):
        with self.controller() as controller:
            controller.begin_stage(self.participants, 1)
            first, second, third = [self.start(controller, index) for index in range(3)]
            self.clock.elapsed = 60
            self.finish(controller, first)
            self.clock.elapsed = 180
            self.finish(controller, second)
            self.assertEqual(self.plan()["budget_seconds"], 600)
            self.assertEqual(self.plan()["extensions_used"], 0)
            self.assertEqual(third.remaining(), 420)
            self.clock.elapsed = 599
            self.assertEqual(third.remaining(), 1)
            self.clock.elapsed = 600
            self.assertEqual(third.remaining(), 300)
            self.assertEqual(self.plan()["budget_seconds"], 900)
            self.assertEqual(self.plan()["extensions_used"], 1)

    def test_repeated_extensions_stop_at_the_count_and_reset_next_round(self):
        with self.controller() as controller:
            third = self.late_quorum(controller)
            self.assertEqual(self.plan()["budget_seconds"], 600)
            self.clock.elapsed = 600
            self.assertEqual(third.remaining(), 300)
            self.clock.elapsed = 900
            self.assertEqual(third.remaining(), 300)
            self.assertEqual(self.plan()["budget_seconds"], 1200)
            self.assertEqual(self.plan()["extensions_used"], 2)
            self.clock.elapsed = 1200
            self.assertLessEqual(third.remaining(), 0)
            self.assertEqual(self.state()["requests"][third.key]["status"], "timeout")
            self.assertEqual([event["operation"] for event in self.state()["history"]],
                             ["auto_extension", "auto_extension"])
            first_key = next(iter(self.state()["requests"]))
            from council_runtime.timeouts import RequestBudget
            controller.complete(self.participants[0], 1, RequestBudget(self.output, first_key), "ok")
            self.assertEqual(self.state()["revision"], 2)
            controller.begin_stage(self.participants, 2)
            self.assertEqual(controller.selected(self.participants[2], 2)["timeout_seconds"], 600)
            self.assertEqual(self.plan(2)["successful_participants"], [])
            self.assertEqual(self.plan(2)["extensions_used"], 0)

    def test_staggered_requests_keep_equal_duration_budgets(self):
        with self.controller() as controller:
            controller.begin_stage(self.participants, 1)
            self.clock.elapsed = 200
            first = self.start(controller, 0)
            self.clock.elapsed = 230
            second = self.start(controller, 1)
            third = self.start(controller, 2)
            self.clock.elapsed = 300
            self.finish(controller, first)
            self.clock.elapsed = 740
            self.finish(controller, second)
            self.assertEqual(self.plan()["budget_seconds"], 600)
            self.assertEqual(third.remaining(), 90)
            self.clock.elapsed = 830
            self.assertEqual(third.remaining(), 300)
            self.assertEqual(self.plan()["budget_seconds"], 900)
            self.assertEqual(controller.selected(self.participants[0], 1)["timeout_seconds"], 900)

    def test_initial_request_delayed_until_after_extension_gets_the_shared_budget(self):
        self.config = configuration(6)
        self.participants = self.config["participants"]
        with self.controller() as controller:
            controller.begin_stage(self.participants, 1)
            prepared = [({"participant_id": participant["id"]},
                         PreparedCommand(["fixture"], {}, self.output)) for participant in self.participants]
            controller.ready_stage(1, prepared)
            requests = [self.start(controller, index) for index in range(5)]
            self.clock.elapsed = 100
            for request in requests[:4]:
                self.finish(controller, request)
            self.clock.elapsed = 600
            self.assertEqual(requests[4].remaining(), 300)
            self.clock.elapsed = 650
            delayed = self.start(controller, 5)
            self.assertEqual(delayed.remaining(), 900)
            self.assertEqual(self.state()["requests"][delayed.key]["timeout_seconds"], 900)
            self.clock.elapsed = 900
            self.assertEqual(requests[4].remaining(), 300)
            self.assertEqual(delayed.remaining(), 950)

    def test_errors_and_invalid_reviews_do_not_count(self):
        with self.controller() as controller:
            controller.begin_stage(self.participants, 2)
            first, second, third = [self.start(controller, index, 2) for index in range(3)]
            self.clock.elapsed = 200
            self.finish(controller, first, "invalid_review")
            self.finish(controller, second, "route_error", "error")
            self.clock.elapsed = 540
            self.finish(controller, third)
            self.assertEqual(self.plan(2)["successful_participants"], ["seat-2"])
            self.assertEqual(self.plan(2)["extensions_used"], 0)
            self.assertEqual(len(self.history.observations), 2)

    def test_validation_route_error_is_excluded_from_completed_process_history(self):
        with self.controller() as controller:
            controller.begin_stage(self.participants, 2)
            first, second = [self.start(controller, index, 2) for index in range(2)]
            self.clock.elapsed = 100
            self.finish(controller, first, "route_error", "ok")
            self.finish(controller, second, "invalid_review", "ok")
            self.assertEqual(len(self.history.observations), 1)
            self.assertEqual(self.history.observations[0][0], "seat-1")
            self.assertEqual(self.history.observations[0][1]["outcome"], "completed")
            self.assertEqual(self.plan(2)["successful_participants"], [])

    def test_successful_repair_counts_once_but_has_no_extension_budget(self):
        with self.controller() as controller:
            controller.begin_stage(self.participants, 2)
            first, second, third = [self.start(controller, index, 2) for index in range(3)]
            self.clock.elapsed = 100
            self.finish(controller, first, "invalid_review")
            self.finish(controller, second)
            self.clock.elapsed = 400
            repair = self.start(controller, 0, 2, "format_repair")
            self.clock.elapsed = 540
            self.finish(controller, repair)
            self.assertEqual(set(self.plan(2)["successful_participants"]), {"seat-0", "seat-1"})
            self.assertEqual(third.remaining(), 60)
            self.clock.elapsed = 600
            self.assertEqual(third.remaining(), 300)
            self.assertEqual(controller.selected(self.participants[0], 2, "format_repair")["timeout_seconds"], 600)
            observation = self.history.observations[-1][1]
            self.assertEqual(observation["kind"], "format_repair")
            self.assertEqual(observation["duration_seconds"], 140)

    def test_system_cap_clips_the_last_extension_and_does_not_count_another(self):
        self.config["timeout_seconds"] = 2000
        with self.controller() as controller:
            controller.begin_stage(self.participants, 1)
            first, second, third = [self.start(controller, index) for index in range(3)]
            self.clock.elapsed = 400
            self.finish(controller, first)
            self.clock.elapsed = 1900
            self.finish(controller, second)
            self.clock.elapsed = 2000
            self.assertEqual(third.remaining(), 1000)
            self.clock.elapsed = 3000
            self.assertEqual(third.remaining(), 600)
            self.assertEqual(self.plan()["budget_seconds"], 3600)
            self.assertEqual(self.plan()["extensions_used"], 2)
            self.clock.elapsed = 3600
            self.assertLessEqual(third.remaining(), 0)
            self.assertEqual(self.plan()["extensions_used"], 2)
            self.assertEqual(self.state()["revision"], 2)

    def test_expired_request_is_not_revived_by_quorum(self):
        with self.controller() as controller:
            controller.begin_stage(self.participants, 1)
            first, second, third = [self.start(controller, index) for index in range(3)]
            self.clock.elapsed = 100
            self.finish(controller, first)
            self.clock.elapsed = 601
            self.assertLessEqual(third.remaining(), 0)
            self.finish(controller, second)
            self.assertEqual(third.remaining(), 0)
            self.assertEqual(self.state()["requests"][third.key]["status"], "timeout")

    def test_expired_request_does_not_reenter_after_manual_increase(self):
        with self.controller() as controller:
            controller.begin_stage(self.participants, 1)
            request = self.start(controller, 2)
            self.clock.elapsed = 601
            self.assertLessEqual(request.remaining(), 0)
            extend_timeout(self.output, timeout_seconds=900)
            self.assertEqual(request.remaining(), 0)

    def test_credential_lifetime_blocks_the_common_extension_at_the_boundary(self):
        with self.controller() as controller:
            controller.begin_stage(self.participants, 1)
            first = self.start(controller, 0)
            second = self.start(controller, 1)
            third = self.start(controller, 2, credential_expires_at=self.clock.time() + 700)
            self.clock.elapsed = 100
            self.finish(controller, first)
            self.clock.elapsed = 540
            self.finish(controller, second)
            self.assertEqual(third.remaining(), 60)
            self.clock.elapsed = 600
            self.assertLessEqual(third.remaining(), 0)
            self.assertEqual(self.plan()["budget_seconds"], 600)
            self.assertEqual(self.plan()["reason"], "credential_lifetime")
            self.assertEqual(self.plan()["extensions_used"], 0)

    def test_finished_participants_credentials_do_not_block_other_requests_extension(self):
        with self.controller() as controller:
            controller.begin_stage(self.participants, 1)
            expiry = self.clock.time() + 700
            prepared = [({"participant_id": participant["id"]}, PreparedCommand(
                ["fixture"], {}, self.output, credential_expires_at=expiry if index == 0 else None))
                for index, participant in enumerate(self.participants)]
            controller.ready_stage(1, prepared)
            first = self.start(controller, 0, credential_expires_at=expiry)
            second, third = [self.start(controller, index) for index in (1, 2)]
            self.clock.elapsed = 100
            self.finish(controller, first)
            self.clock.elapsed = 540
            self.finish(controller, second)
            self.clock.elapsed = 600
            self.assertEqual(third.remaining(), 300)
            self.assertEqual(self.plan()["budget_seconds"], 900)
            self.assertEqual(self.plan()["reason"], "quorum_extension")

    def test_manual_add_uses_the_granted_budget_and_reaches_later_requests(self):
        with self.controller() as controller:
            third = self.late_quorum(controller)
            self.clock.elapsed = 600
            self.assertEqual(third.remaining(), 300)
            receipt = extend_timeout(self.output, add_seconds=60)
            self.assertEqual({row["timeout_seconds"] for row in receipt["participants"].values()}, {960})
            self.assertFalse(self.state()["automatic"]["enabled"])
            self.assertEqual(self.plan()["budget_seconds"], 960)
            self.assertEqual(self.plan()["reason"], "runtime_fixed")
            self.assertEqual(third.remaining(), 360)
            controller.begin_stage(self.participants, 2)
            self.assertEqual(controller.selected(self.participants[1], 2, "format_repair")["timeout_seconds"], 960)

    def test_manual_add_after_round_reset_does_not_restore_old_extension(self):
        with self.controller() as controller:
            third = self.late_quorum(controller)
            self.clock.elapsed = 600
            self.assertEqual(third.remaining(), 300)
            self.clock.elapsed = 650
            self.finish(controller, third)
            controller.begin_stage(self.participants, 2)
            self.assertEqual(self.plan(2)["budget_seconds"], 600)
            receipt = extend_timeout(self.output, add_seconds=60)
            self.assertEqual({row["timeout_seconds"] for row in receipt["participants"].values()}, {660})

    def test_manual_add_keeps_unequal_personal_limits(self):
        self.participants[0]["timeout_seconds"] = 900
        with self.controller() as controller:
            controller.begin_stage(self.participants, 1)
            receipt = extend_timeout(self.output, add_seconds=60)
            self.assertEqual(receipt["participants"]["seat-0"]["timeout_seconds"], 960)
            self.assertEqual(receipt["participants"]["seat-1"]["timeout_seconds"], 660)

    def test_explicit_disable_keeps_base_without_reading_history(self):
        self.history.error = AssertionError("History estimates must not be read.")
        with self.controller(auto_override=False) as controller:
            controller.begin_stage(self.participants, 1)
            self.assertEqual(self.plan()["base_seconds"], 600)
            self.assertEqual(self.plan()["reason"], "disabled")

    def test_failed_manual_reduction_does_not_disable_automation(self):
        with self.controller() as controller:
            third = self.late_quorum(controller)
            self.clock.elapsed = 600
            self.assertEqual(third.remaining(), 300)
            before = (self.output / "timeouts.json").read_bytes()
            with self.assertRaises(RouteError):
                extend_timeout(self.output, timeout_seconds=800)
            self.assertEqual((self.output / "timeouts.json").read_bytes(), before)

    def test_equal_manual_limit_still_fixes_the_run(self):
        with self.controller() as controller:
            controller.begin_stage(self.participants, 1)
            extend_timeout(self.output, timeout_seconds=600)
            self.assertEqual(self.state()["automatic"]["reason"], "runtime_fixed")
            self.assertEqual(self.state()["revision"], 1)

    def test_history_max_is_shared_and_clamped_and_never_lowers_the_base(self):
        self.history.estimates = {("seat-0", 1): 400, ("seat-1", 1): 930, ("seat-2", 2): 1400}
        with self.controller() as controller:
            controller.begin_stage(self.participants, 1)
            self.assertEqual({controller.selected(p, 1)["timeout_seconds"] for p in self.participants}, {930})
            controller.begin_stage(self.participants, 2)
            self.assertEqual({controller.selected(p, 2)["timeout_seconds"] for p in self.participants}, {1400})
            self.assertEqual(self.plan(2)["step_seconds"], 700)
            self.assertEqual(self.plan(2)["max_seconds"], 2800)

    def test_history_base_is_clamped_to_the_absolute_system_limit(self):
        self.history.estimates = {("seat-0", 1): 5000}
        with self.controller() as controller:
            controller.begin_stage(self.participants, 1)
            self.assertEqual(self.plan()["base_seconds"], 3600)
            self.assertEqual(self.plan()["step_seconds"], 1800)
            self.assertEqual(self.plan()["max_seconds"], 3600)

    def test_bad_history_preserves_the_configured_base_and_warns(self):
        self.history.error = sqlite3.DatabaseError("fixture failure")
        with self.controller() as controller:
            controller.begin_stage(self.participants, 1)
            self.assertEqual(self.plan()["base_seconds"], 600)
            self.assertTrue(self.state()["automatic"]["enabled"])
            self.assertFalse(self.state()["automatic"]["learn_from_history"])
            self.assertEqual(len(self.state()["warnings"]), 1)

    def test_learned_base_falls_back_when_checked_credentials_cannot_cover_it(self):
        self.history.estimates = {("seat-0", 1): 930}
        with self.controller() as controller:
            controller.begin_stage(self.participants, 1)
            self.assertEqual(self.plan()["base_seconds"], 930)
            prepared = [({"participant_id": participant["id"]}, PreparedCommand(
                ["fixture"], {}, self.output,
                credential_expires_at=self.clock.time() + 800 if index == 2 else None))
                for index, participant in enumerate(self.participants)]
            controller.ready_stage(1, prepared)
            self.assertEqual(self.plan()["base_seconds"], 600)
            self.assertEqual(self.plan()["reason"], "credential_lifetime")
            self.assertEqual(self.plan()["step_seconds"], 300)
            self.assertEqual(self.plan()["max_seconds"], 1200)
            self.assertEqual({controller.selected(p, 1)["timeout_seconds"] for p in self.participants}, {600})

    def test_history_write_failure_does_not_lose_a_successful_answer(self):
        with self.controller() as controller:
            controller.begin_stage(self.participants, 1)
            request = self.start(controller, 0)
            self.history.error = OSError("fixture write failure")
            self.clock.elapsed = 100
            self.finish(controller, request)
            self.assertEqual(self.plan()["successful_participants"], ["seat-0"])
            self.assertFalse(self.state()["automatic"]["learn_from_history"])
            self.assertEqual(len(self.state()["warnings"]), 1)

    def test_read_failure_disables_further_history_writes_for_the_run(self):
        self.history.error = OSError("fixture read failure")
        with self.controller() as controller:
            controller.begin_stage(self.participants, 1)
            first = self.start(controller, 0)
            self.clock.elapsed = 100
            self.finish(controller, first)
            self.assertEqual(self.history.record_attempts, 0)
            self.assertEqual(self.plan()["successful_participants"], ["seat-0"])

    def test_write_failure_is_not_repeated_on_later_answers(self):
        with self.controller() as controller:
            controller.begin_stage(self.participants, 1)
            first, second = [self.start(controller, index) for index in range(2)]
            self.history.error = OSError("fixture write failure")
            self.clock.elapsed = 100
            self.finish(controller, first)
            self.clock.elapsed = 200
            self.finish(controller, second)
            self.assertEqual(self.history.record_attempts, 1)
            self.assertEqual(len(self.state()["warnings"]), 1)
            self.assertEqual(self.plan()["successful_participants"], ["seat-0", "seat-1"])

    def test_timeout_is_a_censored_observation_and_errors_are_excluded(self):
        with self.controller() as controller:
            controller.begin_stage(self.participants, 1)
            request = self.start(controller, 0)
            self.clock.elapsed = 601
            request.remaining()
            self.finish(controller, request, "timeout", "timeout")
            self.assertEqual(self.history.observations[0][1]["outcome"], "timeout")
            self.assertEqual(self.history.observations[0][1]["duration_seconds"], 601)

    def test_cancellation_blocks_extensions_and_history_recording(self):
        cancelled = threading.Event()
        with self.controller(cancel_event=cancelled) as controller:
            controller.begin_stage(self.participants, 1)
            first, second, third = [self.start(controller, index) for index in range(3)]
            self.clock.elapsed = 100
            self.finish(controller, first)
            cancelled.set()
            self.clock.elapsed = 540
            self.finish(controller, second)
            self.assertEqual(self.plan()["budget_seconds"], 600)
            self.assertEqual(third.remaining(), 60)
            self.assertEqual(len(self.history.observations), 1)

    def test_saved_cancellation_blocks_extensions(self):
        with self.controller() as controller:
            controller.begin_stage(self.participants, 1)
            first, second, _ = [self.start(controller, index) for index in range(3)]
            self.clock.elapsed = 100
            self.finish(controller, first)
            (self.output / "cancel.json").write_text(json.dumps({"run_id": controller.run_id}))
            self.clock.elapsed = 540
            self.finish(controller, second)
            self.assertEqual(self.plan()["extensions_used"], 0)

    def test_manual_and_automatic_changes_have_one_serial_order(self):
        with self.controller() as controller:
            controller.begin_stage(self.participants, 1)
            first, second, third = [self.start(controller, index) for index in range(3)]
            self.clock.elapsed = 100
            self.finish(controller, first)
            self.clock.elapsed = 540
            barrier = threading.Barrier(2)

            def finish():
                barrier.wait()
                self.finish(controller, second)

            def extend():
                barrier.wait()
                extend_timeout(self.output, timeout_seconds=900)

            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                for future in (pool.submit(finish), pool.submit(extend)):
                    future.result(timeout=5)
            self.assertEqual(third.remaining(), 360)
            self.assertEqual(self.state()["automatic"]["reason"], "runtime_fixed")

    def test_expiry_and_manual_increase_do_not_revive_a_claimed_timeout(self):
        with self.controller() as controller:
            controller.begin_stage(self.participants, 1)
            request = self.start(controller, 0)
            self.clock.elapsed = 600
            barrier = threading.Barrier(2)

            def expire():
                barrier.wait()
                return request.remaining()

            def extend():
                barrier.wait()
                return extend_timeout(self.output, timeout_seconds=900)

            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                expired = pool.submit(expire)
                increased = pool.submit(extend)
                remaining = expired.result(timeout=5)
                increased.result(timeout=5)
            row = self.state()["requests"][request.key]
            if row["status"] == "timeout":
                self.assertLessEqual(remaining, 0)
                self.assertEqual(request.remaining(), 0)
            else:
                self.assertEqual(row["timeout_seconds"], 900)
                self.assertEqual(request.remaining(), 300)

    def test_threshold_scales_with_participants(self):
        for count, threshold in ((2, 2), (3, 2), (4, 3), (12, 8)):
            with self.subTest(count=count):
                config = configuration(count)
                from council_runtime.timeouts import resolved_participants, stage_plan
                plan = stage_plan(config, resolved_participants(config), 1, "architecture",
                                  auto_settings(config), self.history)
                self.assertEqual(plan["threshold"], threshold)

    def test_configuration_rejects_invalid_automatic_options(self):
        for value in (None, [], {"unknown": 1}, {"enabled": 1}, {"learn_from_history": "yes"},
                      {"grace_seconds": True}, {"grace_seconds": 0}, {"max_seconds": 3601},
                      {"max_extensions": True}, {"max_extensions": -1}, {"max_extensions": 1.5}):
            with self.subTest(value=value), self.assertRaises(RouteError):
                validate_config(configuration(auto_timeout=value))

    def test_old_saved_state_can_still_be_read(self):
        with self.controller() as controller:
            data = self.state()
            data["schema_version"] = 1
            for key in ("automatic", "stages", "warnings"):
                data.pop(key)
            (self.output / "timeouts.json").write_text(json.dumps(data))
            self.assertTrue(timeout_status(self.output)["owner_alive"])

    def test_damaged_version_two_state_returns_a_route_error(self):
        with self.controller() as controller:
            controller.begin_stage(self.participants, 1)
            path = self.output / "timeouts.json"
            original = path.read_text()
            cases = [("automatic", None), ("stages", None), ("stages", [])]
            try:
                for key, value in cases:
                    with self.subTest(key=key, value=value):
                        data = json.loads(original)
                        data[key] = value
                        path.write_text(json.dumps(data))
                        with self.assertRaisesRegex(RouteError, "Cannot read timeout state"):
                            timeout_status(self.output)
            finally:
                path.write_text(original)

    def test_zero_extensions_keeps_history_learning(self):
        self.config["auto_timeout"] = {"max_extensions": 0}
        self.history.estimates = {("seat-0", 1): 930}
        with self.controller() as controller:
            controller.begin_stage(self.participants, 1)
            requests = [self.start(controller, index) for index in range(3)]
            self.clock.elapsed = 100
            self.finish(controller, requests[0])
            self.finish(controller, requests[1])
            self.assertEqual(self.plan()["base_seconds"], 930)
            self.assertEqual(self.plan()["max_seconds"], 930)
            self.assertEqual(self.plan()["step_seconds"], 465)
            self.clock.elapsed = 930
            self.assertLessEqual(requests[2].remaining(), 0)
            self.assertEqual(self.plan()["extensions_used"], 0)
            self.assertTrue(self.history.lookups)

    def test_single_extension_limit_stops_before_the_second_window(self):
        self.config["auto_timeout"] = {"max_extensions": 1}
        with self.controller() as controller:
            third = self.late_quorum(controller)
            self.clock.elapsed = 600
            self.assertEqual(third.remaining(), 300)
            self.clock.elapsed = 900
            self.assertLessEqual(third.remaining(), 0)
            self.assertEqual(self.plan()["max_seconds"], 900)
            self.assertEqual(self.plan()["extensions_used"], 1)

    def test_base_at_system_cap_cannot_consume_an_extension(self):
        self.config["timeout_seconds"] = 3600
        with self.controller() as controller:
            third = self.late_quorum(controller)
            self.clock.elapsed = 3600
            self.assertLessEqual(third.remaining(), 0)
            self.assertEqual(self.plan()["extensions_used"], 0)
            self.assertEqual(self.state()["history"], [])

    def test_system_cap_stops_before_all_extension_slots_are_used(self):
        self.config.update(timeout_seconds=3000, auto_timeout={"max_extensions": 10})
        with self.controller() as controller:
            third = self.late_quorum(controller)
            self.clock.elapsed = 3000
            self.assertEqual(third.remaining(), 600)
            self.assertEqual(self.plan()["extensions_used"], 1)
            self.clock.elapsed = 3600
            self.assertLessEqual(third.remaining(), 0)
            self.assertEqual(self.plan()["extensions_used"], 1)
            self.assertEqual(len(self.state()["history"]), 1)

    def test_each_extension_checks_the_remaining_credential_lifetime(self):
        with self.controller() as controller:
            controller.begin_stage(self.participants, 1)
            first, second = [self.start(controller, index) for index in range(2)]
            third = self.start(controller, 2, credential_expires_at=self.clock.time() + 1100)
            self.clock.elapsed = 100
            self.finish(controller, first)
            self.finish(controller, second)
            self.clock.elapsed = 600
            self.assertEqual(third.remaining(), 300)
            self.clock.elapsed = 900
            self.assertLessEqual(third.remaining(), 0)
            self.assertEqual(self.plan()["extensions_used"], 1)
            self.assertEqual(self.plan()["reason"], "credential_lifetime")

    def test_successful_repair_cannot_count_the_same_participant_twice(self):
        with self.controller() as controller:
            controller.begin_stage(self.participants, 2)
            request = self.start(controller, 0, 2, "format_repair")
            self.clock.elapsed = 100
            self.finish(controller, request)
            controller.complete(self.participants[0], 2, request, "ok")
            self.assertEqual(self.plan(2)["successful_participants"], ["seat-0"])
            self.assertEqual(self.plan(2)["extensions_used"], 0)

    def test_delayed_poll_does_not_grant_an_expired_window(self):
        with self.controller() as controller:
            third = self.late_quorum(controller)
            self.clock.elapsed = 1000
            self.assertLessEqual(third.remaining(), 0)
            self.assertEqual(self.plan()["budget_seconds"], 600)
            self.assertEqual(self.plan()["extensions_used"], 0)
            self.assertEqual(self.state()["history"], [])

    def test_delayed_poll_grants_only_the_next_unexpired_window(self):
        with self.controller() as controller:
            third = self.late_quorum(controller)
            self.clock.elapsed = 800
            self.assertEqual(third.remaining(), 100)
            self.assertEqual(self.plan()["extensions_used"], 1)
            self.clock.elapsed = 1200
            self.assertLessEqual(third.remaining(), 0)
            self.assertEqual(self.plan()["extensions_used"], 1)
            self.assertEqual(self.plan()["budget_seconds"], 900)

    def test_simultaneous_boundary_checks_grant_each_shared_extension_once(self):
        self.config = configuration(6)
        self.participants = self.config["participants"]
        with self.controller() as controller:
            controller.begin_stage(self.participants, 1)
            requests = [self.start(controller, index) for index in range(6)]
            self.clock.elapsed = 100
            for request in requests[:4]:
                self.finish(controller, request)
            for elapsed in (600, 900):
                self.clock.elapsed = elapsed
                barrier = threading.Barrier(2)

                def remaining(budget):
                    barrier.wait(timeout=3)
                    return budget.remaining()

                with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                    futures = [pool.submit(remaining, budget) for budget in requests[4:]]
                    self.assertEqual([future.result(timeout=5) for future in futures], [300, 300])
            self.assertEqual(self.plan()["extensions_used"], 2)
            self.assertEqual(self.state()["revision"], 2)
            self.assertEqual(len(self.state()["history"]), 2)

    def test_pending_credential_lifetime_blocks_a_shared_extension(self):
        self.config = configuration(6)
        self.participants = self.config["participants"]
        with self.controller() as controller:
            controller.begin_stage(self.participants, 1)
            expiry = self.clock.time() + 1300
            prepared = [({"participant_id": participant["id"]}, PreparedCommand(
                ["fixture"], {}, self.output, credential_expires_at=expiry if index == 5 else None))
                for index, participant in enumerate(self.participants)]
            controller.ready_stage(1, prepared)
            requests = [self.start(controller, index) for index in range(5)]
            self.clock.elapsed = 100
            for request in requests[:4]:
                self.finish(controller, request)
            self.clock.elapsed = 600
            self.assertLessEqual(requests[4].remaining(), 0)
            self.assertEqual(self.plan()["extensions_used"], 0)
            self.assertEqual(self.plan()["reason"], "credential_lifetime")

    def test_live_repair_budget_does_not_receive_or_trigger_extensions(self):
        with self.controller() as controller:
            controller.begin_stage(self.participants, 2)
            requests = [self.start(controller, index, 2) for index in range(3)]
            self.clock.elapsed = 100
            self.finish(controller, requests[0])
            self.finish(controller, requests[1])
            repair = self.start(controller, 0, 2, "format_repair")
            self.clock.elapsed = 600
            self.assertEqual(requests[2].remaining(), 300)
            self.assertEqual(repair.remaining(), 100)
            self.clock.elapsed = 700
            self.assertLessEqual(repair.remaining(), 0)
            self.assertEqual(self.plan(2)["extensions_used"], 1)

    def test_cancellation_after_quorum_prevents_extension_at_the_boundary(self):
        cancelled = threading.Event()
        with self.controller(cancel_event=cancelled) as controller:
            third = self.late_quorum(controller)
            cancelled.set()
            self.clock.elapsed = 600
            self.assertLessEqual(third.remaining(), 0)
            self.assertEqual(self.plan()["extensions_used"], 0)

    def test_saved_cancellation_after_quorum_prevents_extension_at_the_boundary(self):
        with self.controller() as controller:
            third = self.late_quorum(controller)
            (self.output / "cancel.json").write_text(json.dumps({"run_id": controller.run_id}))
            self.clock.elapsed = 600
            self.assertLessEqual(third.remaining(), 0)
            self.assertEqual(self.plan()["extensions_used"], 0)

    def test_manual_fixed_limit_stops_further_automatic_extensions(self):
        with self.controller() as controller:
            third = self.late_quorum(controller)
            self.clock.elapsed = 600
            self.assertEqual(third.remaining(), 300)
            extend_timeout(self.output, timeout_seconds=1000)
            self.clock.elapsed = 1000
            self.assertLessEqual(third.remaining(), 0)
            self.assertEqual(self.plan()["extensions_used"], 1)
            self.assertEqual(self.plan()["budget_seconds"], 1000)

    def test_boundary_extension_and_manual_change_have_one_serial_order(self):
        with self.controller() as controller:
            third = self.late_quorum(controller)
            self.clock.elapsed = 600
            barrier = threading.Barrier(2)

            def remaining():
                barrier.wait(timeout=3)
                return third.remaining()

            def extend():
                barrier.wait(timeout=3)
                return extend_timeout(self.output, timeout_seconds=1000)

            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                checked = pool.submit(remaining)
                changed = pool.submit(extend)
                self.assertIn(checked.result(timeout=5), (300, 400))
                changed.result(timeout=5)
            self.assertEqual(third.remaining(), 400)
            self.assertEqual(self.state()["automatic"]["reason"], "runtime_fixed")
            operations = [event["operation"] for event in self.state()["history"]]
            self.assertIn(operations, (["set"], ["auto_extension", "set"]))

    def test_legacy_configuration_reports_how_to_migrate(self):
        for field in ("grace_seconds", "max_seconds"):
            with self.subTest(field=field):
                with self.assertRaisesRegex(RouteError, "max_extensions"):
                    validate_config(configuration(auto_timeout={field: 300}))

    def test_reports_read_version_one_and_version_two_saved_budgets(self):
        def report(state):
            return _report({"status": "incomplete", "chairman": {"status": "pending"},
                            "stage1": [], "stage2": [], "counts": {"valid_reviews": 0},
                            "ranking": [], "label_map": {}, "disagreements": [], "timeouts": state})

        with self.controller() as controller:
            third = self.late_quorum(controller)
            self.clock.elapsed = 600
            self.assertEqual(third.remaining(), 300)
            current = timeout_status(self.output)
            text = report(current)
            self.assertIn("base 600 seconds; effective 900.0 seconds", text)
            self.assertIn("Step: 300.0 seconds; derived maximum: 1200.0 seconds; extensions: 1/2", text)
            self.assertIn("auto_extension 900.0 seconds", text)
            legacy = json.loads(json.dumps(current))
            legacy["schema_version"] = 1
            legacy["automatic"] = {"enabled": True, "max_seconds": 1200, "reason": "enabled"}
            for plan in legacy["stages"].values():
                for key in ("step_seconds", "max_seconds", "extensions_used"):
                    plan.pop(key)
                plan["grace_applied"] = True
            legacy_text = report(legacy)
            self.assertIn("Ceiling: 1200 seconds", legacy_text)
            self.assertIn("base 600 seconds; effective 900.0 seconds", legacy_text)
            self.assertNotIn("derived maximum", legacy_text)

    def test_manual_change_preserves_a_version_one_saved_state(self):
        with self.controller() as controller:
            controller.begin_stage(self.participants, 1)
            request = self.start(controller, 0)
            data = self.state()
            data["schema_version"] = 1
            data["automatic"] = {"enabled": True, "grace_seconds": 300, "max_seconds": 1200,
                                 "learn_from_history": True, "reason": "enabled"}
            plan = data["stages"]["1"]
            for key in ("step_seconds", "max_seconds", "extensions_used"):
                plan.pop(key, None)
            plan.update(grace_applied=True, budget_seconds=840, reason="quorum_grace")
            data["requests"][request.key]["timeout_seconds"] = 840
            (self.output / "timeouts.json").write_text(json.dumps(data))
            self.assertEqual(timeout_status(self.output)["schema_version"], 1)
            extend_timeout(self.output, add_seconds=60)
            self.assertEqual(self.state()["schema_version"], 1)
            self.assertNotIn("extensions_used", self.plan())
            self.assertEqual(self.state()["participants"]["seat-0"]["timeout_seconds"], 900)
            self.assertEqual(request.remaining(), 900)


class AutomaticRunnerTests(unittest.TestCase):
    def test_preflight_selects_history_mode_without_recording_observations(self):
        history = History({("seat-0", 1): 930})
        with patch("council_runtime.timeouts.LatencyHistory", return_value=history), \
                patch("council_runtime.preflight._check", side_effect=lambda p, *_: {
                    "participant_id": p["id"], "status": "ready"}):
            result = preflight(configuration(), {}, mode="review")
        self.assertEqual(result["provider_calls"], 0)
        self.assertEqual(result["mode"], "review")
        self.assertEqual(result["stages"]["1"]["base_seconds"], 930)
        self.assertEqual(len(history.lookups), 6)
        self.assertEqual({row[1] for row in history.lookups}, {"review"})
        self.assertEqual(history.observations, [])

    def test_preflight_does_not_create_missing_history_and_honors_disable(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / "state"
            with patch.dict(os.environ, {"XDG_STATE_HOME": str(state)}), \
                    patch("council_runtime.preflight._check", side_effect=lambda p, *_: {
                        "participant_id": p["id"], "status": "ready"}):
                result = preflight(configuration(), {})
                self.assertTrue(result["automatic"]["enabled"])
                self.assertFalse(state.exists())
                disabled = preflight(configuration(), {}, auto_override=False)
                self.assertFalse(disabled["automatic"]["enabled"])
                self.assertEqual(disabled["stages"]["1"]["estimates"], {})
                self.assertFalse(state.exists())

    def test_preflight_learned_base_respects_checked_credential_lifetime(self):
        clock = Clock()
        history = History({("seat-0", 1): 930, ("seat-1", 2): 1000})
        with patch("council_runtime.timeouts.LatencyHistory", return_value=history), \
                patch("council_runtime.preflight.time", clock), \
                patch("council_runtime.preflight._check", side_effect=lambda p, *_: {
                    "participant_id": p["id"], "status": "ready", "credential_expires_at": clock.time() + 800}):
            result = preflight(configuration(), {})
        self.assertEqual(result["status"], "ready")
        for stage in result["stages"].values():
            self.assertEqual(stage["base_seconds"], 600)
            self.assertEqual(stage["reason"], "credential_lifetime")
        self.assertTrue(all("credential_expires_at" not in report for report in result["participants"]))

    def test_real_invoke_registers_success_and_a_process_observation(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            output = root / "run"
            output.mkdir()
            config = configuration()
            history = History()
            clock = Clock()
            participant = config["participants"][0]
            prepared = PreparedCommand(["fixture"], {}, root,
                                       parse_response=lambda *_: ParsedResponse("Independent finding"))
            record = {"participant_id": participant["id"], "stage": 1, "status": "preparing"}
            with patch("council_runtime.timeouts.time", clock), \
                    TimeoutController(output, config, history=history) as controller:
                controller.begin_stage(config["participants"], 1)
                with patch("council_runtime.runner.run_process",
                           return_value=ProcessResult("fixture", "", 0, "ok", 7)) as process:
                    result = _invoke(participant, record, prepared, "question", {"max_output_bytes": 1024},
                                     {"files": []}, None, timeout_controller=controller)
                self.assertEqual(result["status"], "ok")
                self.assertEqual(process.call_count, 1)
                self.assertEqual(history.observations[0][1]["duration_seconds"], 7)
                state = json.loads((output / "timeouts.json").read_text())
                self.assertEqual(state["stages"]["1"]["successful_participants"], [participant["id"]])

    def test_stage_collection_waits_for_every_local_process(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            output = root / "run"
            output.mkdir()
            config = configuration(timeout_seconds=2, auto_timeout={"max_extensions": 2})
            history = History()
            invoked = []

            def prepare(participant, stage, temporary, snapshot, source_env, sha256, cancel_event=None, **options):
                delay = (0.01, 0.02, 0.08)[int(participant["id"].split("-")[1])]
                record = {"participant_id": participant["id"], "stage": stage, "status": "preparing"}
                command = PreparedCommand(
                    [sys.executable, "-c", f"import time; time.sleep({delay}); print('answer')"],
                    dict(os.environ), root, parse_response=lambda *_: ParsedResponse("Independent finding"))
                invoked.append(participant["id"])
                return record, command

            with TimeoutController(output, config, history=history) as controller, \
                    patch("council_runtime.runner._prepare", side_effect=prepare):
                records = run_stage(config["participants"], 1, "question", root, root, {},
                                    {"max_output_bytes": 4096}, {"files": []}, timeout_controller=controller)
                self.assertEqual([row["status"] for row in records], ["ok"] * 3)
                self.assertEqual(len(invoked), 3)
                self.assertEqual(len(history.observations), 3)
                state = json.loads((output / "timeouts.json").read_text())
                self.assertEqual(len(state["stages"]["1"]["successful_participants"]), 3)
                self.assertEqual(len(state["requests"]), 3)

    def test_closed_output_pipes_keep_waiting_through_both_extensions(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            output = root / "run"
            output.mkdir()
            config = configuration(timeout_seconds=1)
            history = History()
            invoked = []

            def prepare(participant, stage, *_args, **_options):
                record = {"participant_id": participant["id"], "stage": stage, "status": "preparing"}
                code = ("import os,time; os.close(1); os.close(2); time.sleep(5)"
                        if participant["id"] == "seat-2" else "print('answer')")
                command = PreparedCommand([sys.executable, "-c", code], dict(os.environ), root,
                                          parse_response=lambda *_: ParsedResponse("Independent finding"))
                invoked.append(participant["id"])
                return record, command

            with TimeoutController(output, config, history=history) as controller, \
                    patch("council_runtime.runner._prepare", side_effect=prepare):
                records = run_stage(config["participants"], 1, "question", root, root, {},
                                    {"max_output_bytes": 4096}, {"files": []}, timeout_controller=controller)
                state = json.loads((output / "timeouts.json").read_text())
            self.assertEqual([row["status"] for row in records], ["ok", "ok", "timeout"])
            self.assertGreaterEqual(records[2]["duration_seconds"], 1.9)
            self.assertLess(records[2]["duration_seconds"], 4)
            self.assertEqual(state["stages"]["1"]["extensions_used"], 2)
            self.assertEqual(len(state["history"]), 2)
            self.assertEqual(len(invoked), 3)
            self.assertEqual(len(state["requests"]), 3)

    def test_real_runner_keeps_a_late_response_after_quorum_extension(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            output = root / "run"
            output.mkdir()
            config = configuration()
            history = History()
            clock = Clock()
            all_started = threading.Barrier(3)
            finished = [threading.Event(), threading.Event()]
            observed_remaining = []

            def prepare(participant, stage, *_args, **_options):
                record = {"participant_id": participant["id"], "stage": stage, "status": "preparing"}
                command = PreparedCommand([participant["id"]], {}, root,
                                          parse_response=lambda *_: ParsedResponse("Independent finding"))
                return record, command

            def process(argv, **options):
                index = int(argv[0].split("-")[1])
                all_started.wait(timeout=3)
                if index:
                    self.assertTrue(finished[index - 1].wait(timeout=3))
                clock.elapsed = (100, 540, 610)[index]
                if index == 2:
                    observed_remaining.append(options["time_budget"].remaining())
                return ProcessResult("answer", "", 0, "ok", clock.elapsed)

            with patch("council_runtime.timeouts.time", clock), \
                    TimeoutController(output, config, history=history) as controller:
                complete = controller.complete

                def register(participant, *args):
                    complete(participant, *args)
                    index = int(participant["id"].split("-")[1])
                    if index < 2:
                        finished[index].set()

                with patch("council_runtime.runner._prepare", side_effect=prepare), \
                        patch("council_runtime.runner.run_process", side_effect=process) as processes, \
                        patch.object(controller, "complete", side_effect=register):
                    records = run_stage(config["participants"], 1, "question", root, root, {},
                                        {"max_output_bytes": 4096}, {"files": []}, timeout_controller=controller)
                self.assertEqual([record["status"] for record in records], ["ok"] * 3)
                self.assertEqual(observed_remaining, [290])
                self.assertEqual(processes.call_count, 3)
                state = json.loads((output / "timeouts.json").read_text())
                self.assertEqual(state["stages"]["1"]["budget_seconds"], 900)

    def test_cli_rejects_fixed_and_automatic_flags_before_route_checks(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "config.json"
            path.write_text(json.dumps(configuration()))
            result = subprocess.run(
                [sys.executable, str(ROOT / "scripts/council.py"), "preflight", "--config", str(path),
                 "--timeout-seconds", "900", "--auto-timeout"], capture_output=True, text=True,
                env=dict(os.environ, XDG_STATE_HOME=str(root / "state")), timeout=5)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("not both", result.stderr)


if __name__ == "__main__":
    unittest.main()

import json
import unittest
from unittest.mock import patch

from . import test_isolated_planner as planner_fixtures
from receipt_fixture import isolated_sender
from do_again.browser import runtime
from do_again.browser.errors import BrowserSubmissionUncertain
from do_again.core.schema import OperatorError
from do_again.service.isolated_flow import run_isolated_once
from do_again.service.isolated_planner import plan_isolated_request


class IsolatedPreDispatchRetryTests(unittest.TestCase):
    def setUp(self):
        self.fixture = planner_fixtures.IsolatedPlannerTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)

    def _intent(self):
        path, = (self.fixture.state / "planning-intents").glob("*.json")
        return path, json.loads(path.read_text())

    def _completed(self, target, prompt, *, before_dispatch, **kwargs):
        before_dispatch()
        envelope = json.loads(prompt)
        return {
            "chat_url": self.fixture.bound,
            "response": json.dumps({
                "call_id": envelope["call_id"], "status": "goal_complete"
            }),
        }

    def test_known_busy_preflight_can_resume_through_full_flow(self):
        sender, _ = self.fixture.mocks(runtime.send_message)
        with patch.object(runtime, "_assistant_snapshot", return_value={"busy": True}), patch.object(
            runtime.cdp, "press_enter"
        ) as enter:
            with self.assertRaisesRegex(runtime.BrowserError, "still generating"):
                run_isolated_once(**self.fixture.task)
            enter.assert_not_called()
        _, before = self._intent()
        self.assertEqual(before["state"], "pre_dispatch_failed")
        sender.side_effect = isolated_sender(self._completed)
        self.assertEqual(
            run_isolated_once(**self.fixture.task)["state"], "model_declared_complete"
        )
        _, after = self._intent()
        self.assertEqual(after["state"], "goal_complete")
        self.assertEqual(after["pre_dispatch_attempts"], 2)
        self.assertEqual(after["request_id"], before["request_id"])
        self.assertEqual(sender.call_count, 2)

    def test_browser_startup_failures_spend_the_same_durable_budget(self):
        sender, create = self.fixture.mocks(self._completed)

        def offline(**kwargs):
            self.assertEqual(self._intent()[1]["state"], "reserved")
            raise runtime.BrowserError("browser offline")

        with patch.object(runtime, "ensure_browser_running", side_effect=offline) as start:
            for attempt in range(1, 4):
                with self.assertRaisesRegex(runtime.BrowserError, "browser offline"):
                    plan_isolated_request(**self.fixture.task)
                self.assertEqual(self._intent()[1]["pre_dispatch_attempts"], attempt)
            with self.assertRaisesRegex(OperatorError, "retry budget"):
                plan_isolated_request(**self.fixture.task)
        self.assertEqual(start.call_count, 3)
        create.assert_not_called()
        sender.assert_not_called()

    def test_lost_target_creation_can_reuse_but_never_reopen_the_tab(self):
        sender, create = self.fixture.mocks(self._completed)
        create.side_effect = runtime.cdp.CdpTimeoutError("lost reply")
        with patch.object(runtime, "_find_chatgpt_target", return_value=None):
            with self.assertRaisesRegex(runtime.cdp.CdpTimeoutError, "lost reply"):
                plan_isolated_request(**self.fixture.task)
            self.assertIs(self._intent()[1]["preflight_only"], True)
            with self.assertRaisesRegex(runtime.BrowserError, "previous target"):
                plan_isolated_request(**self.fixture.task)
        sender.assert_not_called()
        self.assertEqual(plan_isolated_request(**self.fixture.task)["state"], "model_declared_complete")
        create.assert_called_once()
        sender.assert_called_once()
        self.assertEqual(self._intent()[1]["pre_dispatch_attempts"], 3)

    def test_protocol_error_at_composer_never_reuses_the_setup_exception(self):
        sender, _ = self.fixture.mocks(runtime.cdp.CdpTimeoutError("unknown composer outcome"))
        with self.assertRaises(runtime.cdp.CdpTimeoutError):
            plan_isolated_request(**self.fixture.task)
        with self.assertRaisesRegex(OperatorError, "uncertain"):
            plan_isolated_request(**self.fixture.task)
        sender.assert_called_once()

    def test_pre_dispatch_attempt_budget_survives_repeated_invocations(self):
        sender, _ = self.fixture.mocks(runtime.send_message)
        with patch.object(runtime, "_assistant_snapshot", return_value={"busy": True}), patch.object(
            runtime.cdp, "press_enter"
        ) as enter:
            for _ in range(3):
                with self.assertRaisesRegex(runtime.BrowserError, "still generating"):
                    plan_isolated_request(**self.fixture.task)
            with self.assertRaisesRegex(OperatorError, "retry budget"):
                plan_isolated_request(**self.fixture.task)
            with self.assertRaises(OperatorError):
                plan_isolated_request(**dict(self.fixture.task, goal="Different goal"))
            enter.assert_not_called()
        self.assertEqual(sender.call_count, 3)
        self.assertEqual(self._intent()[1]["pre_dispatch_attempts"], 3)

    def test_browser_error_after_dispatch_hook_remains_blocked(self):
        def failed(target, prompt, *, before_dispatch, **kwargs):
            before_dispatch()
            raise runtime.BrowserError("quota or transport response unavailable")

        sender, _ = self.fixture.mocks(failed)
        with self.assertRaises(runtime.BrowserError):
            plan_isolated_request(**self.fixture.task)
        self.assertEqual(self._intent()[1]["state"], "dispatch_started")
        with self.assertRaisesRegex(OperatorError, "outcome uncertain"):
            plan_isolated_request(**self.fixture.task)
        sender.assert_called_once()

    def test_legacy_reserved_intent_remains_blocked(self):
        sender, _ = self.fixture.mocks(runtime.send_message)
        with patch.object(runtime, "_assistant_snapshot", return_value={"busy": True}):
            with self.assertRaises(runtime.BrowserError):
                plan_isolated_request(**self.fixture.task)
        path, record = self._intent()
        record["state"] = "reserved"
        record.pop("dispatch_hook_version", None)
        record.pop("pre_dispatch_attempts", None)
        path.write_text(json.dumps(record))
        with self.assertRaisesRegex(OperatorError, "outcome uncertain"):
            plan_isolated_request(**self.fixture.task)
        sender.assert_called_once()

    def test_uncertain_exception_without_hook_never_becomes_retryable(self):
        sender, _ = self.fixture.mocks(BrowserSubmissionUncertain("unknown send boundary"))
        with self.assertRaises(BrowserSubmissionUncertain):
            plan_isolated_request(**self.fixture.task)
        self.assertEqual(self._intent()[1]["state"], "reserved")
        with self.assertRaisesRegex(OperatorError, "outcome uncertain"):
            plan_isolated_request(**self.fixture.task)
        sender.assert_called_once()

    def test_lost_hook_cannot_turn_an_unproven_result_into_completion(self):
        def unbound(target, prompt, **kwargs):
            return {"chat_url": self.fixture.bound, "response": json.dumps({
                "call_id": json.loads(prompt)["call_id"], "status": "goal_complete"})}

        sender, _ = self.fixture.mocks(unbound)
        with self.assertRaisesRegex(OperatorError, "dispatch boundary"):
            plan_isolated_request(**self.fixture.task)
        self.assertEqual(self._intent()[1]["state"], "reserved")
        with self.assertRaisesRegex(OperatorError, "uncertain"):
            plan_isolated_request(**self.fixture.task)
        sender.assert_called_once()

    def test_unclassified_failure_does_not_authorize_another_send(self):
        sender, _ = self.fixture.mocks(OSError("unknown boundary"))
        with self.assertRaises(OSError):
            plan_isolated_request(**self.fixture.task)
        with self.assertRaisesRegex(OperatorError, "uncertain"):
            plan_isolated_request(**self.fixture.task)
        sender.assert_called_once()

    def test_pre_dispatch_retry_rejects_contradictory_saved_evidence(self):
        sender, _ = self.fixture.mocks(runtime.BrowserError("busy"))
        with self.assertRaises(runtime.BrowserError):
            plan_isolated_request(**self.fixture.task)
        path, record = self._intent()
        for delta in ({"dispatch": {"target_id": "possible-send"}},
                      {"response_sha256": "a"*64}, {"pre_dispatch_error": "OSError"},
                      {"recovered_publication_head": "b"*40}, {"request_fingerprint": "d"*64},
                      {"published_at_utc": "2026-01-01T00:00:02Z"}, {"receipt_sha256": "e"*64},
                      {"dispatch_hook_version": True}):
            path.write_text(json.dumps({**record, **delta}))
            with self.subTest(delta=delta), self.assertRaisesRegex(OperatorError, "uncertain"):
                plan_isolated_request(**self.fixture.task)
        sender.assert_called_once()

    def test_changed_attempt_during_browser_preparation_is_not_overwritten(self):
        sender, _ = self.fixture.mocks(runtime.BrowserError("not ready"))
        with self.assertRaises(runtime.BrowserError):
            plan_isolated_request(**self.fixture.task)
        path, previous = self._intent()
        changed = dict(previous, state="dispatch_started")

        def switch(*args, **kwargs):
            path.write_text(json.dumps(changed))
            return self.fixture.target, {}

        with patch.object(runtime, "wait_for_authenticated", side_effect=switch):
            with self.assertRaisesRegex(OperatorError, "changed during"):
                plan_isolated_request(**self.fixture.task)
        self.assertEqual(json.loads(path.read_text()), changed)
        sender.assert_called_once()

    def test_pre_dispatch_retry_cannot_switch_conversations(self):
        sender, _ = self.fixture.mocks(runtime.send_message)
        with patch.object(runtime, "_assistant_snapshot", return_value={"busy": True}):
            with self.assertRaises(runtime.BrowserError):
                plan_isolated_request(**self.fixture.task)
        self.fixture.bound = "https://chatgpt.com/c/11234567-89ab-4cde-8012-0123456789ab"
        self.fixture.target.url = self.fixture.bound
        with patch.object(runtime, "project_record", return_value={"chat_url": self.fixture.bound}):
            with self.assertRaisesRegex(OperatorError, "identity changed"):
                plan_isolated_request(**self.fixture.task)
        sender.assert_called_once()


if __name__ == "__main__":
    unittest.main()

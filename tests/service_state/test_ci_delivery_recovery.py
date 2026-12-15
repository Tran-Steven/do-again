from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from do_again.service import liveness
from receipt_fixture import planning_turn


TERMINAL = {
    "state": "terminal",
    "status": "completed",
    "conclusion": "success",
    "head_sha": "a" * 40,
}


class CiUncertainDeliveryTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(liveness.wakes, "checkout_guard", return_value=lambda: True))
        self.admission = self.enterContext(patch.object(liveness.wakes, "require_active", return_value={
            "epoch": 1, "goal_revision": "v1", "unresolved_executions": [],
        }))
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.control = self.root / "control"
        self.state = self.root / "state"
        self.state.mkdir()
        (self.repo / "do-again.toml").write_text(
            "[do_again]\ncontinuous = true\nidle_seconds = 60\nrecovery_seconds = 60\n"
        )
        requests = self.control / "automation/do_again/requests"
        requests.mkdir(parents=True)
        receipts = self.control / "automation/do_again/receipts"
        receipts.mkdir(parents=True)
        request = {
            "request_id": "wait-1",
            "continuation": {
                "goal_state": "waiting_for_ci",
                "goal_id": "fix-12",
                "ci": {
                    "repository": "Tran-Steven/do-again",
                    "run_id": 101,
                    "head_sha": "a" * 40,
                },
            },
        }
        self.request, self.requests, self.receipts = request, requests, receipts
        self.publish()

    def publish(self):
        rid = self.request["request_id"]
        (self.requests / f"{rid}.json").write_text(json.dumps(self.request))
        (self.receipts / f"{rid}.json").write_text(json.dumps({
            "request_id": rid, "state": "succeeded",
            "request_fingerprint": liveness.request_fingerprint(self.request),
        }))

    def tick(self):
        return liveness.check_liveness(self.repo, self.control, self.state)

    def mocks(self):
        from contextlib import ExitStack
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.object(liveness, "_github_actions_run", return_value=TERMINAL))
        stack.enter_context(patch.object(liveness.browser, "browser_status", return_value={
            "running": True, "auth_required": False, "port": 9223,
        }))
        stack.enter_context(patch.object(liveness.browser, "ensure_browser_running", return_value={"port": 9223}))
        stack.enter_context(patch.object(liveness.browser, "project_record", return_value={"chat_url": "https://chatgpt.com/c/owned-project"}))
        stack.enter_context(patch.object(liveness.browser, "_find_chatgpt_target", return_value={"id": "target"}))
        stack.enter_context(patch.object(liveness.browser, "_assistant_snapshot", return_value={"busy": False}))
        stack.enter_context(patch.object(liveness.browser, "_context_limit_warning", return_value=""))
        contains = stack.enter_context(patch.object(liveness.browser, "_page_contains", return_value=False))
        send = stack.enter_context(patch.object(liveness.browser, "send_message"))
        return send, contains

    def snapshot(self):
        return json.loads((self.state / "liveness.json").read_text())

    def test_terminal_ci_waits_for_browser_cooldown_then_rechecks_before_dispatch(self):
        send, _ = self.mocks()
        with (patch.object(liveness.time, "time", return_value=1000) as clock,
              patch.object(liveness.browser, "ensure_browser_running", side_effect=TimeoutError) as start,
              patch.object(liveness, "_github_actions_run", side_effect=[TERMINAL, TERMINAL | {"conclusion": "failure"}]) as probe):
            self.assertEqual(self.tick(), "recovering")
            clock.return_value = 1010
            self.assertEqual(self.tick(), "recovering")
            start.assert_called_once()
            probe.assert_called_once()
            send.assert_not_called()
            start.side_effect = None
            start.return_value = {"port": 9223}
            clock.return_value = 1030
            self.assertEqual(self.tick(), "recovering")
            self.assertEqual(probe.call_count, 2)
        send.assert_called_once()
        self.assertIn("failure", send.call_args.args[1])
        self.assertIn(liveness.request_fingerprint(self.request), send.call_args.args[1])

    def test_new_run_attempt_is_checked_immediately_during_backoff(self):
        send, _ = self.mocks()
        with patch.object(liveness, "_github_actions_run", return_value={"state": "unavailable"}) as probe:
            self.assertEqual(self.tick(), "blocked")
            self.assertEqual(self.tick(), "blocked")
            probe.assert_called_once()
        self.request["continuation"]["ci"]["run_attempt"] = 2
        self.request["request_id"] = "wait-2"
        self.publish()
        with patch.object(liveness, "_github_actions_run", return_value=TERMINAL | {"run_attempt": 2}):
            self.assertEqual(self.tick(), "recovering")
        send.assert_called_once()

    def test_same_run_attempt_survives_changed_goal_label_head_and_mirror_loss(self):
        send, _ = self.mocks()
        self.tick()
        self.assertIn("run 101 attempt 1", send.call_args.args[1])
        self.assertIn("a" * 40, send.call_args.args[1])
        for number, (label, head) in enumerate((("different", "a"), ("fix-12", "f")), 2):
            (self.state / "liveness.json").unlink()
            self.request["request_id"] = f"wait-{number}"
            self.request["continuation"]["goal_id"] = label
            self.request["continuation"]["ci"]["head_sha"] = head * 40
            self.publish()
            with patch.object(liveness, "_github_actions_run", return_value=TERMINAL | {"head_sha": head * 40}):
                self.assertEqual(self.tick(), "stalled_ci_handoff")
        send.assert_called_once()

    def test_preupgrade_attempt_remains_reserved_under_new_label(self):
        send, _ = self.mocks()
        self.tick()
        original = next((self.state / "wake-history").glob("ci-*.json"))
        row = json.loads(original.read_bytes())
        row["identity"]["event"].update(head=row.pop("head"), goal_id=row.pop("goal_id"))
        row["marker"] = liveness.wakes.marker_for(row["identity"])
        old_key = liveness.request_fingerprint(row["identity"])
        original.with_name(f"ci-{old_key}.json").write_text(json.dumps(row))
        original.unlink()
        (self.state / "liveness.json").unlink()
        self.request["continuation"]["goal_id"] = "another-label"
        self.publish()
        self.assertEqual(self.tick(), "stalled_ci_handoff")
        send.assert_called_once()

    def test_busy_or_unknown_chat_does_not_consume_ci_attempt(self):
        send, _ = self.mocks()
        for snapshot, expected in (({}, "blocked"), ({"busy": "false"}, "blocked"), ({"busy": True}, "generating")):
            with patch.object(liveness.browser, "_assistant_snapshot", return_value=snapshot):
                self.assertEqual(self.tick(), expected)
        self.assertFalse((self.state / "wake-history").exists())
        self.assertEqual(self.tick(), "recovering")
        send.assert_called_once()

    def test_missing_dispatch_proof_or_repeated_callback_does_not_authorize_a_gesture(self):
        send, _ = self.mocks()
        gestures = []

        def fake(*args, before_dispatch, **kwargs):
            before_dispatch()
            gestures.append(1)

        send.side_effect = fake
        with self.assertRaisesRegex(liveness.browser.BrowserError, "unverified"):
            self.tick()
        self.assertEqual(self.tick(), "ci_delivery_uncertain")
        self.assertEqual(gestures, [])
        send.assert_called_once()

    def test_activity_and_unrelated_receipts_never_renew_ci_wake(self):
        send, _ = self.mocks()
        self.tick()
        marker = self.snapshot()["ci_delivery_marker"]
        self.tick()
        for status in ("failed", "succeeded"):
            rid = "other-" + status
            (self.requests / f"{rid}.json").write_text(json.dumps({"request_id": rid}))
            self.assertEqual(self.tick(), "working")
            (self.receipts / f"{rid}.json").write_text(json.dumps({"request_id": rid, "state": status}))
            self.tick()
            self.assertEqual(self.snapshot()["ci_delivery_marker"], marker)
            send.assert_called_once()

    def test_attempt_and_goal_revision_are_independent_of_token_or_pause_epoch(self):
        send, _ = self.mocks()
        self.tick()
        self.request["request_id"] = "wait-2"
        self.publish()
        self.admission.return_value["epoch"] = 3
        self.tick()
        send.assert_called_once()
        self.request["continuation"]["ci"]["run_attempt"] = 2
        self.request["request_id"] = "wait-3"
        self.publish()
        self.assertEqual(self.tick(), "blocked")
        with patch.object(liveness, "_github_actions_run", return_value=TERMINAL | {"run_attempt": 2}):
            self.tick()
            self.tick()
            self.assertEqual(send.call_count, 2)
            self.admission.return_value["goal_revision"] = "v2"
            self.request["request_id"] = "wait-4"
            self.request["continuation"]["goal_id"] = "new-goal"
            self.publish()
            self.tick()
            self.assertEqual(send.call_count, 3)
            self.admission.return_value["goal_revision"] = "v1"
            self.request["request_id"] = "wait-5"
            self.request["continuation"]["goal_id"] = "fix-12"
            self.publish()
            self.tick()
            self.assertEqual(send.call_count, 3)

    def test_cancelled_or_reused_goal_does_not_dispatch(self):
        send, _ = self.mocks()
        self.request["continuation"]["ci"]["run_id"] = 202
        (self.requests / "wait-1.json").write_text(json.dumps(self.request))
        self.assertEqual(self.tick(), "blocked")
        self.publish()
        cancel = self.requests.parent / "cancellations"
        cancel.mkdir()
        (cancel / "wait-1.json").write_text("{}")
        self.assertEqual(self.tick(), "cancelled")
        send.assert_not_called()

    def test_receipt_arriving_during_ci_probe_prevents_reservation(self):
        from do_again.service.daemon import _queue_receipt
        send, _ = self.mocks()

        def probe(ci):
            _queue_receipt(self.state, {"request_id": "other"})
            return TERMINAL

        with patch.object(liveness, "_github_actions_run", side_effect=probe):
            with self.assertRaisesRegex(liveness.browser.BrowserError, "changed before wake"):
                self.tick()
        self.assertEqual(self.tick(), "working")
        self.assertFalse((self.state / "wake-history").exists())
        send.assert_not_called()

    def test_pause_between_probe_and_reservation_blocks(self):
        send, _ = self.mocks()

        def probe(ci):
            self.admission.return_value["epoch"] += 1
            return TERMINAL

        with patch.object(liveness, "_github_actions_run", side_effect=probe):
            with self.assertRaisesRegex(liveness.browser.BrowserError, "changed before wake"):
                self.tick()
        send.assert_not_called()

    def test_changed_goal_between_probe_and_reservation_blocks(self):
        send, _ = self.mocks()

        def probe(ci):
            self.request["continuation"]["goal_state"] = "paused"
            self.publish()
            return TERMINAL

        with patch.object(liveness, "_github_actions_run", side_effect=probe):
            with self.assertRaisesRegex(liveness.browser.BrowserError, "changed before wake"):
                self.tick()
        self.assertEqual(self.tick(), "paused")
        send.assert_not_called()

    def test_racing_probes_acquire_at_most_one_claim(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier
        send, _ = self.mocks()
        barrier = Barrier(2)

        def probe(ci):
            barrier.wait(timeout=3)
            return TERMINAL

        def compete():
            try:
                return self.tick()
            except FileExistsError:
                return "lost-exclusive-claim"

        with patch.object(liveness, "_github_actions_run", side_effect=probe):
            with ThreadPoolExecutor(max_workers=2) as pool:
                tasks = [pool.submit(compete) for _ in range(2)]
                self.assertIn("recovering", [task.result() for task in tasks])
        send.assert_called_once()
        self.assertEqual(len(list((self.state / "wake-history").glob("ci-*.json"))), 1)

    def test_crash_after_claim_and_before_mirror_preserves_budget(self):
        send, _ = self.mocks()
        with patch.object(liveness, "atomic_json", side_effect=InterruptedError):
            with self.assertRaises(InterruptedError):
                self.tick()
        self.assertEqual(self.tick(), "ci_delivery_uncertain")
        send.assert_not_called()

    def test_epoch_change_after_dispatch_proof_prevents_final_press(self):
        send, _ = self.mocks()
        gestures = []

        def compose(target, text, *, before_dispatch, before_press, evidence, expected_chat_url, **kwargs):
            evidence.update(planning_turn(expected_chat_url, text)["dispatch"])
            before_dispatch()
            self.admission.return_value["epoch"] += 1
            if before_press() is True:
                gestures.append(1)

        send.side_effect = compose
        with self.assertRaisesRegex(liveness.browser.BrowserError, "changed before wake"):
            self.tick()
        self.assertEqual(gestures, [])
        self.assertEqual(self.tick(), "ci_delivery_uncertain")
        send.assert_called_once()

    def test_pause_after_reservation_but_before_gesture(self):
        send, _ = self.mocks()
        gestures = []

        def fake(*args, before_dispatch, **kwargs):
            self.admission.return_value["epoch"] += 1
            before_dispatch()
            gestures.append(1)

        send.side_effect = fake
        with self.assertRaisesRegex(liveness.browser.BrowserError, "changed before wake"):
            self.tick()
        self.assertEqual(self.tick(), "ci_delivery_uncertain")
        self.assertFalse(gestures)
        send.assert_called_once()

    def test_legacy_marker_and_lost_gesture_result_never_replay(self):
        from datetime import datetime, timedelta, timezone
        from types import SimpleNamespace
        from do_again.service.session_summary import build_summary
        send, _ = self.mocks()
        old = "Tran-Steven/do-again:101:" + "a" * 40 + ":failure"
        (self.state / "liveness.json").write_text(json.dumps({"ci_terminal_fingerprint": old}))
        self.assertEqual(self.tick(), "stalled_ci_handoff")
        send.assert_not_called()
        self.request["continuation"]["ci"]["run_id"] += 1
        self.request["request_id"] = "wait-2"
        self.publish()
        gestures = []

        def fake(target, text, *, before_dispatch, evidence, expected_chat_url, required_route, **kwargs):
            evidence.update(planning_turn(expected_chat_url, text, required=required_route)["dispatch"])
            before_dispatch()
            gestures.append(1)
            with self.assertRaisesRegex(liveness.browser.BrowserError, "repeated"):
                before_dispatch()
            raise TimeoutError

        send.side_effect = fake
        with self.assertRaises(TimeoutError):
            self.tick()
        (self.state / "liveness.json").unlink()
        self.assertEqual(self.tick(), "ci_delivery_uncertain")
        self.assertEqual(gestures, [1])
        layout = SimpleNamespace(repo=self.repo, control_worktree=self.control, state_dir=self.state, browser_enabled=True)
        report = build_summary(layout, since=datetime.now(timezone.utc) - timedelta(minutes=1))
        self.assertEqual(report["wake_evidence"], {
            "ci": 1, "idle": 0, "verified_routes": 1, "uncertain": 1,
            "submitted_unverified": 0, "observed": 0, "invalid": 0,
        })
        self.assertEqual(report["latest_review"], "none")
        self.assertNotIn("chatgpt.com", json.dumps(report))

    def test_timeout_on_send_does_not_stall_silently_forever(self):
        send, contains = self.mocks()
        send.side_effect = TimeoutError("CDP Runtime.evaluate click timed out")
        with patch.object(liveness.time, "time", return_value=1000.0):
            with self.assertRaises(TimeoutError):
                liveness.check_liveness(self.repo, self.control, self.state)
            first = self.snapshot()
            self.assertEqual(first["ci_delivery_phase"], "uncertain")
            self.assertEqual(first["state"], "ci_delivery_uncertain")
            self.assertTrue(first["ci_delivery_marker"].startswith("DO_AGAIN_CI_GATE_COMPLETE token="))
        # Simulate multiple daemon restarts without a confirmed chat message.
        with patch.object(liveness.time, "time", return_value=1010.0):
            self.assertEqual(liveness.check_liveness(self.repo, self.control, self.state), "ci_delivery_uncertain")
            self.assertEqual(liveness.check_liveness(self.repo, self.control, self.state), "ci_delivery_uncertain")
        send.assert_called_once()
        with patch.object(liveness.time, "time", return_value=1061.0):
            self.assertEqual(liveness.check_liveness(self.repo, self.control, self.state), "stalled_ci_handoff")
        assert "no subsequent goal" in self.snapshot()["ci_error"]
        send.assert_called_once()

    def test_successful_submit_not_automatically_considered_acknowledged(self):
        send, _ = self.mocks()
        with patch.object(liveness.time, "time", return_value=1000.0):
            self.assertEqual(liveness.check_liveness(self.repo, self.control, self.state), "recovering")
            row = self.snapshot()
            self.assertEqual(row["ci_delivery_phase"], "submitted_unverified")
        with patch.object(liveness.time, "time", return_value=1020.0):
            self.assertEqual(liveness.check_liveness(self.repo, self.control, self.state), "recovering")
        with patch.object(liveness.time, "time", return_value=1061.0):
            self.assertEqual(liveness.check_liveness(self.repo, self.control, self.state), "stalled_ci_handoff")
        send.assert_called_once()

    def test_observed_user_message_is_not_model_ack(self):
        send, contains = self.mocks()
        contains.return_value = True
        with patch.object(liveness.time, "time", return_value=1000.0):
            liveness.check_liveness(self.repo, self.control, self.state)
        with patch.object(liveness.time, "time", return_value=1020.0):
            self.assertEqual(liveness.check_liveness(self.repo, self.control, self.state), "ci_handoff_observed")
        with patch.object(liveness.time, "time", return_value=1061.0):
            self.assertEqual(liveness.check_liveness(self.repo, self.control, self.state), "stalled_ci_handoff")
        send.assert_called_once()

    def test_readonly_probe_timeout_preserves_state_and_escalates(self):
        send, contains = self.mocks()
        send.side_effect = TimeoutError("uncertain submit")
        contains.side_effect = TimeoutError("read-only snapshot timeout")
        with patch.object(liveness.time, "time", return_value=1000.0):
            with self.assertRaises(TimeoutError):
                liveness.check_liveness(self.repo, self.control, self.state)
        with patch.object(liveness.time, "time", return_value=1030.0):
            self.assertEqual(liveness.check_liveness(self.repo, self.control, self.state), "ci_delivery_uncertain")
        self.assertEqual(self.snapshot()["ci_probe_error"], "TimeoutError")
        with patch.object(liveness.time, "time", return_value=1061.0):
            self.assertEqual(liveness.check_liveness(self.repo, self.control, self.state), "stalled_ci_handoff")
        send.assert_called_once()

    def test_failed_ci_unknown_send_escalates_without_duplicate(self):
        send, _ = self.mocks()
        send.side_effect = TimeoutError("CDP submit result uncertain")
        failed = dict(TERMINAL, conclusion="failure")
        with patch.object(liveness, "_github_actions_run", return_value=failed):
            with patch.object(liveness.time, "time", return_value=1000.0):
                with self.assertRaises(TimeoutError):
                    liveness.check_liveness(self.repo, self.control, self.state)
            self.assertEqual(self.snapshot()["ci_conclusion"], "failure")
            with patch.object(liveness.time, "time", return_value=1061.0):
                self.assertEqual(
                    liveness.check_liveness(self.repo, self.control, self.state),
                    "stalled_ci_handoff",
                )
            self.assertIn("no subsequent goal transition", self.snapshot()["ci_error"])
        send.assert_called_once()

    def test_pending_request_prevents_parallel_ci_resume(self):
        send, _ = self.mocks()
        requests = self.control / "automation/do_again/requests"
        (requests / "still-running.json").write_text('{"request_id":"still-running"}')
        with patch.object(liveness, "_github_actions_run", side_effect=AssertionError("should not query CI while running")):
            self.assertEqual(liveness.check_liveness(self.repo, self.control, self.state), "working")
        send.assert_not_called()

    def test_new_request_goal_state_clears_old_ci_wait_without_duplicate_send(self):
        send, _ = self.mocks()
        with patch.object(liveness.time, "time", return_value=1000.0):
            liveness.check_liveness(self.repo, self.control, self.state)
        request = {
            "request_id": "next",
            "continuation": {"goal_state": "validated_complete", "goal_id": "fix-12"},
        }
        file = self.control / "automation/do_again/requests/next.json"
        file.write_text(json.dumps(request))
        # mtimes are ordered because goal discovery selects most recent.
        os.utime(file, None)
        with patch.object(liveness.time, "time", return_value=1030.0):
            self.assertEqual(liveness.check_liveness(self.repo, self.control, self.state), "validated_complete")
        (self.control / "automation/do_again/receipts/next.json").write_text('{"request_id":"next","state":"succeeded"}')
        with patch.object(liveness.time, "time", return_value=1031.0):
            self.assertEqual(liveness.check_liveness(self.repo, self.control, self.state), "validated_complete")
        send.assert_called_once()


if __name__ == "__main__":
    unittest.main()

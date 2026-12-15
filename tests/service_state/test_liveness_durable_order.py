from __future__ import annotations

import json
import os
import tempfile
import time
import unittest
from contextlib import ExitStack
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock, patch

from do_again.service import liveness


class DurableLivenessOrderTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(liveness.wakes, "checkout_guard", return_value=lambda: True))
        self.admission = self.enterContext(patch.object(liveness.wakes, "require_active", return_value={
            "epoch": 1, "goal_revision": "v1", "unresolved_executions": [],
        }))
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.repo = root / "repo"
        self.control = root / "control"
        self.state = root / "state"
        self.requests = self.control / "automation/do_again/requests"
        self.receipts = self.control / "automation/do_again/receipts"
        for path in (self.repo, self.state, self.requests, self.receipts):
            path.mkdir(parents=True)
        (self.repo / "do-again.toml").write_text(
            "[do_again]\ncontinuous = true\nidle_seconds = 60\nrecovery_seconds = 60\n"
        )
        self.now = time.time()

    def _record(self, directory, request_id, timestamp_field, timestamp, **extra):
        path = directory / f"{request_id}.json"
        path.write_text(json.dumps({
            "request_id": request_id,
            timestamp_field: datetime.fromtimestamp(timestamp, timezone.utc).isoformat(),
            **extra,
        }))
        os.utime(path, (timestamp, timestamp))
        return path

    def test_completed_goal_survives_restored_older_request(self):
        older = self._record(
            self.requests, "older-request", "issued_at_utc", self.now - 7200,
            continuation={"goal_state": "in_progress"},
        )
        self._record(
            self.requests, "newer-request", "issued_at_utc", self.now - 3600,
            continuation={"goal_state": "completed"},
        )
        os.utime(older, (self.now, self.now))
        with patch.object(liveness.browser, "ensure_browser_running") as browser:
            self.assertEqual(
                liveness.check_liveness(self.repo, self.control, self.state), "completed"
            )
        browser.assert_not_called()

    def test_older_paused_goal_cannot_hide_newer_active_goal(self):
        older = self._record(
            self.requests, "older-request", "issued_at_utc", self.now - 7200,
            continuation={"goal_state": "paused"},
        )
        self._record(
            self.requests, "newer-request", "issued_at_utc", self.now - 3600,
            continuation={"goal_state": "in_progress"},
        )
        os.utime(older, (self.now, self.now))
        self.assertEqual(liveness._latest_goal(self.control)["request_id"], "newer-request")

    def test_stop_wins_tied_times_even_when_active_id_sorts_last(self):
        stamp = self.now - 60
        for stop in ("completed", "paused", "validated_complete", "blocked"):
            with self.subTest(stop=stop):
                self._record(self.requests, "a-stop", "issued_at_utc", stamp, continuation={"goal_state": stop})
                self._record(self.requests, "z-run", "issued_at_utc", stamp, continuation={"goal_state": "in_progress"})
                self.assertEqual(liveness._latest_goal(self.control)["goal_state"], stop)
        for name, state in (("a-stop", "paused"), ("z-run", "in_progress")):
            path = self.requests / f"{name}.json"
            path.write_text(json.dumps({"continuation": {"goal_state": state}}))
            os.utime(path, (stamp, stamp))
        self.assertEqual(liveness._latest_goal(self.control)["goal_state"], "paused")

    def test_unrelated_receipt_cannot_cut_short_the_execution_handoff_deadline(self):
        self._record(self.requests, "waiting-request", "issued_at_utc", self.now - 50,
                     continuation={"goal_state": "waiting_for_execution", "goal_id": "main-goal"})
        self._record(self.receipts, "waiting-request", "finished_at_utc", self.now - 20, state="succeeded")
        self._record(self.receipts, "other-receipt", "finished_at_utc", self.now - 10, state="succeeded")
        with patch.object(liveness.time, "time", return_value=self.now):
            self.assertEqual(liveness.check_liveness(self.repo, self.control, self.state), "waiting_for_execution")
            path = self._record(self.requests, "other-receipt", "issued_at_utc", self.now - 120,
                                continuation={"goal_state": "in_progress", "goal_id": "other-goal"})
            digest = liveness.request_fingerprint(json.loads(path.read_text()))
            self._record(self.receipts, "other-receipt", "finished_at_utc", self.now - 10,
                         state="succeeded", request_fingerprint=digest)
            self.assertEqual(liveness.check_liveness(self.repo, self.control, self.state), "waiting_for_execution")
            self.assertFalse(liveness.queue_snapshot(self.control, self.now).latest_bound)

    def test_orphan_dates_are_diagnostic_and_nonterminal_rows_cannot_release_a_wait(self):
        self._record(self.receipts, "orphaned", "finished_at_utc", self.now - 3600)
        queue = liveness.queue_snapshot(self.control, self.now)
        self.assertEqual(queue.receipts["orphaned"]["binding"], "orphan")
        self.assertEqual((queue.latest, queue.finished, queue.invalid), ((0.0, ""), {}, 0))
        with patch.object(liveness.wakes, "authority", return_value={
            "goal_revision": "v1", "project": str(self.repo), "branch": "operator-control",
        }), patch.object(liveness, "_ready_target") as target:
            self.assertEqual(liveness.check_liveness(self.repo, self.control, self.state), "idle_grace")
            target.assert_not_called()
        rid = "waiting-request"
        self._record(self.requests, rid, "issued_at_utc", self.now - 7200,
                     continuation={"goal_state": "waiting_for_execution", "goal_id": "same-goal"})
        for fields in ({}, {"state": "claimed"}):
            self._record(self.receipts, rid, "finished_at_utc", self.now - 3600, **fields)
            queue = liveness.queue_snapshot(self.control, self.now)
            self.assertIn(rid, queue.pending)
            self.assertNotIn(rid, queue.finished)
            with patch.object(liveness.browser, "ensure_browser_running") as browser:
                self.assertEqual(liveness.check_liveness(self.repo, self.control, self.state), "blocked")
            browser.assert_not_called()

    def test_restoring_old_receipt_cannot_reset_continuation_budget(self):
        for rid in ("older-request", "newer-request"):
            self._record(self.requests, rid, "issued_at_utc", self.now - 7300)
        older = self._record(
            self.receipts, "older-request", "finished_at_utc", self.now - 7200, state="succeeded"
        )
        self._record(
            self.receipts, "newer-request", "finished_at_utc", self.now - 3600, state="succeeded"
        )
        with ExitStack() as stack:
            mocks = {
                "ensure_browser_running": {"port": 9223},
                "browser_status": {"running": True, "auth_required": False, "port": 9223},
                "project_record": {"chat_url": "https://chatgpt.com/c/project"},
                "_find_chatgpt_target": Mock(),
                "_assistant_snapshot": {"busy": False},
                "_context_limit_warning": "",
                "_page_contains": False,
            }
            for name, value in mocks.items():
                stack.enter_context(patch.object(liveness.browser, name, return_value=value))
            send = stack.enter_context(patch.object(liveness.browser, "send_message"))
            self.assertEqual(
                liveness.check_liveness(self.repo, self.control, self.state), "recovering"
            )
            os.utime(older, (self.now - 120, self.now - 120))
            self.assertEqual(
                liveness.check_liveness(self.repo, self.control, self.state), "recovering"
            )
            send.assert_called_once()
        saved = json.loads((self.state / "liveness.json").read_text())
        self.assertEqual(saved["receipt_id"], "newer-request")

    def test_finished_execution_deadline_survives_receipt_restoration(self):
        self._record(
            self.requests, "waiting-request", "issued_at_utc", self.now - 7200,
            continuation={"goal_state": "waiting_for_execution"},
        )
        receipt = self._record(
            self.receipts, "waiting-request", "finished_at_utc", self.now - 3600, state="succeeded"
        )
        os.utime(receipt, (self.now, self.now))
        state, action = liveness._handle_goal_lifecycle(
            self.repo, self.control, self.state, {}, liveness._settings(self.repo)
        )
        self.assertIsNone(action)
        self.assertEqual(state["goal_state"], "in_progress")

    def test_old_pending_request_remains_stale_after_restoration(self):
        request = self._record(
            self.requests, "pending-request", "issued_at_utc", self.now - 7500
        )
        os.utime(request, (self.now, self.now))
        self.assertTrue(liveness._pending_stale(self.control, self.now))

    def test_invalid_or_future_issuance_cannot_reactivate_completed_goal(self):
        self._record(
            self.requests, "completed-request", "issued_at_utc", self.now - 3600,
            continuation={"goal_state": "completed"},
        )
        future = datetime.fromtimestamp(self.now + 3600, timezone.utc).isoformat()
        for issued_at in ("malformed", None, future):
            with self.subTest(issued_at=issued_at):
                (self.requests / "invalid-request.json").write_text(json.dumps({
                    "request_id": "invalid-request", "issued_at_utc": issued_at,
                    "continuation": {"goal_state": "in_progress"},
                }))
                with patch.object(liveness.browser, "ensure_browser_running") as browser:
                    self.assertEqual(
                        liveness.check_liveness(self.repo, self.control, self.state), "completed"
                    )
                browser.assert_not_called()


if __name__ == "__main__":
    unittest.main()

from __future__ import annotations

import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from do_again.service import liveness


def completed_request(control, rid, at):
    root = control / "automation/do_again"
    request = {"request_id": rid}
    receipt = dict(request, state="succeeded", request_fingerprint=liveness.request_fingerprint(request))
    for section, value in (("requests", request), ("receipts", receipt)):
        path = root / section / f"{rid}.json"
        liveness.atomic_json(path, value)
        os.utime(path, (at, at))


class LivenessDecisionTests(unittest.TestCase):
    def test_idle_receipt_triggers_bounded_recovery_then_stall(self):
        base = {"receipt_id": "r1", "progress_at": 100.0, "attempts": 0}
        result, action = liveness._decision(
            base, receipt_id="r1", receipt_time=100, pending=False,
            busy=False, now=200, idle_seconds=60, recovery_seconds=60,
        )
        self.assertEqual(action, "resume")
        first = {**result, "attempts": 1, "last_resume_at": 201}
        _, action = liveness._decision(
            first, receipt_id="r1", receipt_time=100, pending=False,
            busy=False, now=240, idle_seconds=60, recovery_seconds=60,
        )
        self.assertEqual(action, "wait")
        stalled, action = liveness._decision(
            first, receipt_id="r1", receipt_time=100, pending=False,
            busy=False, now=262, idle_seconds=60, recovery_seconds=60,
        )
        self.assertEqual(action, "report")
        self.assertEqual(stalled["state"], "stalled_idle_handoff")

    def test_stuck_generation_is_reported_without_prompting(self):
        old = {"receipt_id": "r1", "progress_at": 100.0, "busy_since": 100.0}
        value, action = liveness._decision(
            old, receipt_id="r1", receipt_time=100.0, pending=False,
            busy=True, now=2000.0, idle_seconds=60, recovery_seconds=60,
        )
        self.assertEqual(value["state"], "stalled_generating")
        self.assertEqual(action, "report_busy")

    def test_queue_activity_alone_never_resets_retry_budget(self):
        old = {"receipt_id": "r1", "progress_at": 100, "attempts": 2, "last_resume_at": 180}
        value, action = liveness._decision(
            old, receipt_id="r2", receipt_time=220, pending=False,
            busy=False, now=240, idle_seconds=60, recovery_seconds=60,
        )
        self.assertEqual(action, "report")
        self.assertEqual(value["attempts"], 2)
        self.assertEqual(value["state"], "stalled_idle_handoff")
        self.assertEqual(value["queue_moved_at"], 220)
        self.assertEqual(value["progress_at"], 100)

    def test_pending_or_generating_never_prompts(self):
        old = {"receipt_id": "r1", "progress_at": 100, "attempts": 1}
        for pending, busy in ((True, False), (False, True)):
            _, action = liveness._decision(
                old, receipt_id="r1", receipt_time=100, pending=pending,
                busy=busy, now=500, idle_seconds=60, recovery_seconds=60,
            )
            self.assertEqual(action, "wait")


class LivenessIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.passive = self.enterContext(patch.object(liveness.browser, "browser_status", return_value={
            "running": True, "auth_required": False, "port": 9223,
        }))
        self.enterContext(patch.object(liveness.wakes, "checkout_guard", return_value=lambda: True))
        self.admission = self.enterContext(patch.object(liveness.wakes, "require_active", return_value={
            "epoch": 1, "goal_revision": "v1", "unresolved_executions": [],
        }))
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        root = Path(self.dir.name)
        self.repo = root / "repo"
        self.repo.mkdir()
        self.state = root / "state"
        self.state.mkdir()
        self.control = root / "control"
        self.control.mkdir()
        self.receipts = self.control / "automation/do_again/receipts"
        self.receipts.mkdir(parents=True)
        completed_request(self.control, "r1", time.time() - 3600)
        (self.repo / "do-again.toml").write_text(
            "[do_again]\ncontinuous = true\nidle_seconds = 60\nrecovery_seconds = 60\n",
            encoding="utf-8",
        )
        self.target = Mock()
        self.browser_patches = [
            patch.object(liveness.browser, "ensure_browser_running", return_value={"port": 9223}),
            patch.object(liveness.browser, "project_record", return_value={"chat_url": "https://chatgpt.com/c/project"}),
            patch.object(liveness.browser, "_find_chatgpt_target", return_value=self.target),
            patch.object(liveness.browser, "_assistant_snapshot", return_value={"busy": False}),
            patch.object(liveness.browser, "_context_limit_warning", return_value=""),
            patch.object(liveness.browser, "_page_contains", return_value=False),
            patch.object(liveness.browser, "send_message"),
        ]

    def _mock_browser(self):
        stack = __import__("contextlib").ExitStack()
        self.addCleanup(stack.close)
        return [stack.enter_context(p) for p in self.browser_patches]

    def test_idle_prompt_targets_the_bound_branch_and_goal_without_copying_summary(self):
        mocks = self._mock_browser()
        branch = "safe/control"
        mocks[1].return_value["control_branch"] = branch
        with (self.repo / "do-again.toml").open("a", encoding="utf-8") as stream:
            stream.write(f'control_branch = "{branch}"\n')
        request = dict(request_id="r1", continuation={"goal_id": "goal-1", "summary": "private fixture"})
        digest = liveness.request_fingerprint(request)
        stamp = time.time() - 3600
        for name, record in (("requests", request), ("receipts", dict(request_id="r1", state="succeeded",
                                                                      request_fingerprint=digest))):
            path = self.receipts.parent / name / "r1.json"
            liveness.atomic_json(path, record)
            os.utime(path, (stamp, stamp))
        self.assertEqual(liveness.check_liveness(self.repo, self.control, self.state), "recovering")
        prompt = mocks[-1].call_args.args[1]
        for value in (branch, "automation/do_again/requests/r1.json", digest):
            self.assertIn(value, prompt)
        self.assertNotIn("operator-control", prompt)
        self.assertNotIn("private fixture", prompt)

    def test_continuation_is_one_shot_across_ticks_and_restarts(self):
        mocks = self._mock_browser()
        send = mocks[-1]
        self.assertEqual(liveness.check_liveness(self.repo, self.control, self.state), "recovering")
        send.assert_called_once()
        self.assertEqual(liveness.check_liveness(self.repo, self.control, self.state), "recovering")
        send.assert_called_once()
        record = json.loads((self.state / "liveness.json").read_text())
        self.assertEqual(record["attempts"], 1)

    def test_idle_resume_timeout_never_replays_even_after_recovery_deadline(self):
        mocks = self._mock_browser()
        send = mocks[-1]
        send.side_effect = TimeoutError("CDP click response timed out")
        with self.assertRaises(TimeoutError):
            liveness.check_liveness(self.repo, self.control, self.state)
        row=json.loads((self.state/"liveness.json").read_text())
        self.assertTrue(row["idle_resume_marker"].startswith("DO_AGAIN_LIVENESS_CONTINUE token="))
        self.assertEqual(row["idle_resume_phase"],"uncertain")
        self.assertEqual(row["attempts"],1)
        send.side_effect=None
        self.assertEqual(liveness.check_liveness(self.repo,self.control,self.state),"idle_delivery_uncertain")
        row["idle_resume_at"]=time.time()-120
        (self.state/"liveness.json").write_text(json.dumps(row))
        self.assertEqual(liveness.check_liveness(self.repo,self.control,self.state),"stalled_idle_handoff")
        self.assertIn("No verified decision",json.loads((self.state/"liveness.json").read_text())["idle_resume_error"])
        send.assert_called_once()

    def test_unreachable_browser_still_escalates_at_local_deadline(self):
        mocks=self._mock_browser()
        mocks[-1].side_effect=TimeoutError("CDP send outcome unknown")
        with self.assertRaises(TimeoutError):
            liveness.check_liveness(self.repo,self.control,self.state)
        row=json.loads((self.state/"liveness.json").read_text())
        row["idle_resume_at"]=time.time()-120
        (self.state/"liveness.json").write_text(json.dumps(row))
        with patch.object(liveness.browser,"ensure_browser_running",side_effect=OSError("browser offline")) as startup:
            self.assertEqual(liveness.check_liveness(self.repo,self.control,self.state),"stalled_idle_handoff")
            startup.assert_not_called()
        mocks[-1].assert_called_once()

    def test_submitted_and_observed_message_not_treated_as_completed(self):
        mocks=self._mock_browser()
        send=mocks[-1]
        self.assertEqual(liveness.check_liveness(self.repo,self.control,self.state),"recovering")
        self.assertIn("DO_AGAIN_LIVENESS_CONTINUE token=",send.call_args.args[1])
        mocks[5].return_value=True
        self.assertEqual(liveness.check_liveness(self.repo,self.control,self.state),"idle_handoff_observed")
        self.assertEqual(liveness.check_liveness(self.repo,self.control,self.state),"idle_handoff_observed")
        send.assert_called_once()
        self.assertEqual(json.loads((self.state/"liveness.json").read_text())["idle_resume_phase"],"observed")

    def test_new_receipt_preserves_old_idle_marker(self):
        mocks=self._mock_browser()
        liveness.check_liveness(self.repo,self.control,self.state)
        old_marker = json.loads((self.state/"liveness.json").read_text())["idle_resume_marker"]
        completed_request(self.control, "r2", time.time())
        self.assertEqual(liveness.check_liveness(self.repo,self.control,self.state),"recovering")
        row=json.loads((self.state/"liveness.json").read_text())
        self.assertEqual(row["attempts"],1)
        self.assertEqual(old_marker,row["idle_resume_marker"])
        self.assertEqual(row["receipt_id"], "r2")
        mocks[-1].assert_called_once()

    def test_preupgrade_unverified_resume_fails_closed(self):
        mocks=self._mock_browser()
        (self.state/"liveness.json").write_text(json.dumps({
            "receipt_id":"r1","progress_at":time.time()-3600,
            "attempts":1,"last_resume_at":time.time()-3600,"state":"recovering"
        }))
        self.assertEqual(liveness.check_liveness(self.repo,self.control,self.state),"stalled_legacy_continuation_unverified")
        mocks[-1].assert_not_called()

    def test_preflight_outage_has_two_startup_attempts_then_requires_a_fresh_bound_composer(self):
        startup, record, *_ = mocks = self._mock_browser()
        start = time.time()
        startup.side_effect = TimeoutError("private diagnostic")
        self.passive.return_value["running"] = False

        def tick(offset):
            with patch.object(liveness.time, "time", return_value=start + offset):
                return liveness.check_liveness(self.repo, self.control, self.state)

        for offset in (0, 2, 29, 30, 59):
            self.assertEqual(tick(offset), "recovering")
        self.assertEqual(tick(60), "stalled_browser")
        self.assertEqual(tick(61), "stalled_browser")
        self.assertNotIn("private diagnostic", (self.state / "liveness.json").read_text())
        self.assertFalse((self.state / "wake-history").exists())
        self.passive.return_value["running"] = True
        with patch.object(liveness.browser, "page_status", return_value={
                "prompt": True, "login": False, "challenge": False, "busy": False, "limited": False, "binding_notice": "", "url": "https://chatgpt.com/c/different",
        }) as probe:
            self.assertEqual(tick(180), "stalled_browser")
            mocks[-1].assert_not_called()
            probe.return_value["url"] = record.return_value["chat_url"]
            self.assertEqual(tick(420), "recovering")
        self.assertEqual(startup.call_count, 2)
        mocks[-1].assert_called_once()
        self.assertNotIn("browser_retry", json.loads((self.state / "liveness.json").read_text()))

    def test_missed_tab_creation_response_never_opens_another_tab_for_the_same_destination(self):
        mocks = self._mock_browser()
        mocks[2].return_value = None
        tick = lambda: liveness.check_liveness(self.repo, self.control, self.state)
        with patch.object(liveness.cdp, "create_target", side_effect=TimeoutError("no reply")) as create:
            self.assertEqual(tick(), "recovering")
            (self.state / "liveness.json").unlink()
            self.assertEqual(tick(), "recovering")
            create.assert_called_once()
            mocks[-1].assert_not_called()
            mocks[2].return_value = self.target
            with patch.object(liveness.time, "time", return_value=time.time() + 31):
                self.assertEqual(tick(), "recovering")
            create.assert_called_once()
            mocks[-1].assert_called_once()

    def test_uncertain_send_observation_cannot_start_a_browser_or_open_a_target(self):
        mocks = self._mock_browser()
        mocks[-1].side_effect = TimeoutError("outcome unknown")
        tick = lambda: liveness.check_liveness(self.repo, self.control, self.state)
        with self.assertRaises(TimeoutError):
            tick()
        self.passive.return_value["running"] = False
        with patch.object(liveness.cdp, "create_target") as create:
            self.assertEqual(tick(), "idle_delivery_uncertain")
        self.passive.assert_called_once_with(verify_session=False)
        mocks[0].assert_called_once()
        mocks[-1].assert_called_once()
        create.assert_not_called()

    def test_busy_chat_does_not_receive_prompt(self):
        mocks = self._mock_browser()
        mocks[3].return_value = {"busy": True}
        self.assertEqual(liveness.check_liveness(self.repo, self.control, self.state), "generating")
        mocks[-1].assert_not_called()

    def test_unfinished_request_prevents_prompt(self):
        self._mock_browser()
        requests = self.control / "automation/do_again/requests"
        (requests / "r2.json").write_text("{}")
        self.assertEqual(liveness.check_liveness(self.repo, self.control, self.state), "working")

    def test_new_receipt_cannot_reset_stall_even_after_mirror_loss(self):
        mocks = self._mock_browser()
        liveness.check_liveness(self.repo, self.control, self.state)
        (self.state / "liveness.json").unlink()
        completed_request(self.control, "r2", time.time())
        with patch.object(liveness.time, "time", return_value=time.time()+61):
            self.assertEqual(liveness.check_liveness(self.repo, self.control, self.state), "stalled_idle_handoff")
        state = json.loads((self.state / "liveness.json").read_text())
        self.assertEqual(state["attempts"], 1)
        mocks[-1].assert_called_once()

    def _negative(self, rid, now, *, fields=None, observed=None, execution=None, terminal=None):
        from datetime import datetime, timezone
        from do_again.core.progress import inputs_digest
        from do_again.core.schema import atomic_json, request_fingerprint
        request = {"request_id": rid, "operation": "check", "args": {"case": "one"},
                   "continuation": {"goal_id": "same-goal"}}
        request.update(fields or {})
        digest = request_fingerprint(request)
        result = {"request_fingerprint": digest, "result": {"returncode": 1, "timed_out": False} | (observed or {})}
        result.update(execution or {})
        receipt = {"request_id": rid, "request_fingerprint": digest, "state": "failed", "result": result,
                   "finished_at_utc": datetime.fromtimestamp(now, timezone.utc).isoformat()}
        receipt.update(terminal or {})
        atomic_json(self.receipts.parent / "requests" / f"{rid}.json", request)
        atomic_json(self.receipts / f"{rid}.json", receipt)
        atomic_json(self.state / "ledger" / f"{rid}.json", {
            "state": "terminal", "receipt": receipt, "request_fingerprint": digest})
        return {"schema_version": 1, "goal_revision": "v1", "goal_id": "same-goal", "request_id": rid,
                "request_fingerprint": digest, "receipt_sha256": request_fingerprint(receipt),
                "observation_sha256": request_fingerprint(result), "inputs_sha256": inputs_digest(request),
                "kind": "uncertainty_reduced", "decision_sha256": "b"*64,
                "before": ["a"*64, "b"*64], "after": ["b"*64]}

    def test_review_accepts_a_wrapped_full_size_receipt_without_raising_the_receipt_limit(self):
        from do_again.core.control import CONTROL_RECORD_BYTES
        from do_again.core.schema import OperatorError, atomic_json

        rid, now = "negative-large", time.time()
        receipt = self.receipts / f"{rid}.json"
        ledger = self.state / "ledger" / f"{rid}.json"
        self._negative(rid, now - 1, observed={"detail": ""})
        detail = "x" * (CONTROL_RECORD_BYTES - receipt.stat().st_size)
        review = self._negative(rid, now - 1, observed={"detail": detail})
        atomic_json(self.state / "progress_review.json", review)
        self.assertEqual(receipt.stat().st_size, CONTROL_RECORD_BYTES)
        self.assertGreater(ledger.stat().st_size, CONTROL_RECORD_BYTES)
        args = self.control, self.state, {"goal_id": "same-goal"}, "v1", now
        self.assertEqual(liveness.reviewed_progress(*args).kind, "uncertainty_reduced")
        with receipt.open("ab") as stream:
            stream.write(b" ")
        with self.assertRaises(OperatorError):
            liveness.reviewed_progress(*args)

    def test_equivalent_empty_inputs_cannot_renew_a_preexisting_uncertain_wake(self):
        from do_again.core.schema import atomic_json, request_fingerprint
        from do_again.core.progress import inputs_digest

        mocks = self._mock_browser()
        now = time.time()
        review = self._negative("failed-old", now - 200)
        inputs = dict(operation="check", args={"case": "one"})
        old = request_fingerprint(dict(inputs, expected=None, limits=None))
        self.assertEqual(inputs_digest(inputs), inputs_digest(dict(inputs, expected={}, limits={})))
        self.assertNotEqual(old, inputs_digest(inputs))
        path = self.state / "progress_review.json"
        atomic_json(path, review | {"inputs_sha256": old})
        reviewed = liveness.reviewed_progress(self.control, self.state, {"goal_id": "same-goal"}, "v1", now)
        legacy_key = request_fingerprint({"inputs": old, "decision": review["decision_sha256"]})
        self.assertTrue(reviewed.matches(legacy_key))
        binding = liveness.wakes.authority(self.repo)
        revision = liveness.wakes.queue_revision(self.control, self.state)
        fence = liveness.wakes.Fence(self.repo, self.control, self.state, revision, binding, lambda: True)
        old_wake = fence.reservation("idle", {"progress": legacy_key})
        old_wake.claim(fence, now - 120, liveness.wakes.marker_for(old_wake.identity))
        fresh = self._negative("failed-new", now - 1, fields={"expected": {}, "limits": {}})
        atomic_json(path, fresh)
        self.assertEqual(liveness.check_liveness(self.repo, self.control, self.state), "stalled_idle_handoff")
        mocks[-1].assert_not_called()

    def test_bound_but_contradictory_execution_cannot_count_as_progress(self):
        from do_again.core.schema import OperatorError, atomic_json

        now = time.time()
        for change in (dict(execution={"operation": "other"}), dict(observed={"state": "succeeded"}),
                       dict(terminal={"operation": "other"}), dict(terminal={"started_at_utc": "2099-01-01T00:00:00Z"}),
                       dict(fields={"issued_at_utc": "2099-01-01T00:00:00Z"})):
            with self.subTest(change=change):
                review = self._negative("failed-001", now - 1, **change)
                atomic_json(self.state / "progress_review.json", review)
                with self.assertRaises(OperatorError):
                    liveness.reviewed_progress(self.control, self.state, {"goal_id": "same-goal"}, "v1", now)

    def test_reviewed_negative_requires_the_requested_source_despite_matching_hashes(self):
        from do_again.core.schema import OperatorError, atomic_json
        from do_again.service.session_summary import _review_status

        now = time.time()
        expected = dict(repo_branch="work", repo_head="a"*40)
        wrong = dict(expected, repo_head="b"*40)

        def check(execution, authority):
            review = self._negative("reviewed-test", now - 1, fields=dict(expected=expected),
                                    observed=dict(authority=authority), execution=execution)
            atomic_json(self.state / "progress_review.json", review)
            return liveness.reviewed_progress(self.control, self.state, {"goal_id": "same-goal"}, "v1", now)

        valid = check(dict(authority_before=expected, authority_after=expected), expected)
        self.assertEqual(valid.kind, "uncertainty_reduced")
        contradictory = self._negative("reviewed-test", now - 1, observed=dict(authority=expected),
                                       execution=dict(authority_after=wrong))
        atomic_json(self.state / "progress_review.json", contradictory)
        with self.assertRaisesRegex(OperatorError, "changed source"):
            liveness.reviewed_progress(self.control, self.state, {"goal_id": "same-goal"}, "v1", now)
        layout = Mock(control_worktree=self.control, state_dir=self.state)
        live = dict(idle_goal_revision="v1", progress_key=valid.key, progress_checked_at=valid.finished_at)
        for execution, authority in (
            ({}, expected),
            (dict(authority_before=wrong), expected),
            (dict(authority_before=dict(expected, repo_branch="other")), expected),
            (dict(authority_before=expected, authority_after=wrong), expected),
            (dict(authority_before=expected), wrong),
        ):
            with self.subTest(execution=execution, observed=authority):
                with self.assertRaises(OperatorError):
                    check(execution, authority)
                queue = liveness.queue_snapshot(self.control, now)
                self.assertEqual(_review_status(layout, live, queue, now - 60, now), "unverified")

    def test_reviewed_correction_must_remain_on_the_bound_branch(self):
        from do_again.core.schema import OperatorError, atomic_json

        now = time.time()
        before = dict(repo_branch="work", repo_head="a"*40)
        after = dict(repo_branch="work", repo_head="b"*40)

        def check(branch):
            review = self._negative(
                "changed-001", now - 1, fields=dict(operation="git_commit", expected=before),
                observed=dict(state="succeeded", returncode=0, base_sha=before["repo_head"], authority=after),
                execution=dict(operation="git_commit", authority_before=before,
                               authority_after=dict(after, repo_branch=branch)),
                terminal=dict(operation="git_commit", state="succeeded"),
            )
            atomic_json(self.state / "progress_review.json", review | {"kind": "correction_applied"})
            return liveness.reviewed_progress(self.control, self.state, {"goal_id": "same-goal"}, "v1", now)

        self.assertEqual(check("work").kind, "correction_applied")
        with self.assertRaises(OperatorError):
            check("wrong")
        before.pop("repo_branch")
        after.pop("repo_branch")
        with self.assertRaises(OperatorError):
            check(None)

    def test_stale_destination_and_full_chat_do_not_reserve_or_repeat_a_wake(self):
        mocks = self._mock_browser()
        tick = lambda: liveness.check_liveness(self.repo, self.control, self.state)
        mocks[3].return_value = {"busy": False, "url": "https://chatgpt.com/c/wrong"}
        self.assertEqual(tick(), "blocked")
        mocks[3].return_value["url"] = "https://chatgpt.com/c/project"
        mocks[4].return_value = "full"
        self.assertEqual(tick(), "stalled_context_limit")
        opened = mocks[0].call_count
        self.assertEqual(tick(), "stalled_context_limit")
        self.assertEqual(mocks[0].call_count, opened)
        self.assertFalse((self.state / "wake-history").exists())
        mocks[-1].assert_not_called()
        successor = "https://chatgpt.com/c/successor"
        mocks[1].return_value = {"chat_url": successor}
        mocks[3].return_value["url"] = successor
        mocks[4].return_value = ""
        self.assertEqual(tick(), "recovering")
        mocks[-1].assert_called_once()
        self.assertEqual(mocks[-1].call_args.kwargs["expected_chat_url"], successor)

    def test_unknown_activity_and_malformed_or_unrelated_evidence_block_idle(self):
        mocks = self._mock_browser()
        tick = lambda: liveness.check_liveness(self.repo, self.control, self.state)
        for snapshot in (None, {}, {"busy": 0}, {"busy": "false"}):
            mocks[3].return_value = snapshot
            self.assertEqual(tick(), "blocked")
        mocks[3].return_value = {"busy": False}
        requests = self.receipts.parent / "requests"
        (requests / "new-request.json").write_text('{"request_id":"new-request"}')
        receipt = self.receipts / "new-request.json"
        for payload in ("{", '{"request_id":"other","state":"succeeded"}',
                        '{"request_id":"new-request","request_fingerprint":"other","state":"failed"}',
                        '{"request_id":"new-request","state":"pending","state":"succeeded"}',
                        '{"request_id":"new-request","state":"succeeded","finished_at_utc":"bad"}'):
            receipt.write_text(payload)
            os.utime(receipt, (100,100))
            self.assertEqual(tick(), "blocked")
        self.assertFalse((self.state / "wake-history").exists())
        mocks[-1].assert_not_called()

    def test_reviewed_wake_survives_loss_of_review_pointer_and_status(self):
        mocks = self._mock_browser()
        now = time.time()
        review_path = self.state / "progress_review.json"
        review_path.write_text(json.dumps(self._negative("failed-001", now - 100)))
        tick = lambda: liveness.check_liveness(self.repo, self.control, self.state)
        self.assertEqual(tick(), "idle_grace")
        mocks[0].assert_not_called()
        with patch.object(liveness.time, "time", return_value=now + 61):
            self.assertEqual(tick(), "recovering")
        (self.state / "liveness.json").unlink()
        review_path.unlink()
        with patch.object(liveness.time, "time", return_value=now + 125):
            self.assertEqual(tick(), "stalled_idle_handoff")
        mocks[-1].assert_called_once()

    def test_ledger_change_during_browser_preflight_invalidates_review(self):
        mocks = self._mock_browser()
        now = time.time()
        review = self._negative("failed-001", now - 100)
        (self.state / "progress_review.json").write_text(json.dumps(review))
        tick = lambda: liveness.check_liveness(self.repo, self.control, self.state)
        self.assertEqual(tick(), "idle_grace")
        mocks[4].side_effect = lambda target: (self.state / "ledger/failed-001.json").unlink()
        with patch.object(liveness.time, "time", return_value=now + 61):
            with self.assertRaisesRegex(liveness.browser.BrowserError, "changed before wake"):
                tick()
        mocks[-1].assert_not_called()

    def test_repeated_negative_evidence_needs_a_consequential_review(self):
        from datetime import datetime, timezone
        from do_again.core.schema import OperatorError, atomic_json
        from do_again.service.session_summary import build_summary
        send = self._mock_browser()[-1]
        now = time.time()

        def tick(offset):
            with patch.object(liveness.time, "time", return_value=now + offset):
                return liveness.check_liveness(self.repo, self.control, self.state)

        def negative(rid, offset):
            return self._negative(rid, now + offset)

        self.assertEqual(tick(0), "recovering")
        negative("failed-001", 2)
        self.assertEqual(tick(3), "recovering")
        review = negative("failed-002", 62)
        self.assertEqual(tick(63), "stalled_idle_handoff")
        state = json.loads((self.state / "liveness.json").read_text())
        self.assertEqual(state["blocker_repeats"], 2)
        send.assert_called_once()
        for change in ({"receipt_sha256": "f"*64}, {"after": review["before"]}, {"kind": "queue_moved"}):
            atomic_json(self.state / "progress_review.json", review | change)
            with self.assertRaises(OperatorError):
                tick(64)
        atomic_json(self.state / "progress_review.json", review)
        self.assertEqual(tick(65), "idle_grace")
        self.assertEqual(tick(126), "recovering")
        self.assertEqual(send.call_count, 2)
        layout = Mock(repo=self.repo, control_worktree=self.control, state_dir=self.state, browser_enabled=False)
        report = build_summary(layout, since=datetime.fromtimestamp(now - 1, timezone.utc),
                               now=datetime.fromtimestamp(now + 130, timezone.utc))
        self.assertEqual(report["latest_review"], "uncertainty_reduced")
        self.assertEqual(report["wake_evidence"]["idle"], 2)
        self.assertEqual(report["receipt_evidence"]["repeated_blockers"], 1)
        self.assertIn("failed-002", send.call_args.args[1])
        atomic_json(self.state / "progress_review.json", negative("failed-003", 190))
        self.assertEqual(tick(191), "stalled_idle_handoff")
        self.assertEqual(send.call_count, 2)

    def test_rejected_execution_cannot_replace_a_paused_goal_with_idle_authority(self):
        mocks = self._mock_browser()
        requests = self.receipts.parent / "requests"
        for state in ("blocked", "blocked_ambiguous_replay", "error"):
            request = {"request_id": "new-goal", "continuation": {"goal_id": "latest-goal"}}
            receipt = {"request_id": "new-goal", "state": state,
                       "request_fingerprint": liveness.request_fingerprint(request)}
            (requests / "new-goal.json").write_text(json.dumps(request))
            (self.receipts / "new-goal.json").write_text(json.dumps(receipt))
            os.utime(self.receipts / "new-goal.json", (100, 100))
            self.assertEqual(liveness.check_liveness(self.repo, self.control, self.state), "blocked")
        mocks[-1].assert_not_called()

    def test_receipt_after_empty_outbox_check_suppresses_idle_wake(self):
        from do_again.service.daemon import _queue_receipt
        mocks = self._mock_browser()

        def interleave(target):
            _queue_receipt(self.state, {"request_id": "new-receipt"})
            return ""

        mocks[4].side_effect = interleave
        with self.assertRaisesRegex(liveness.browser.BrowserError, "changed before wake"):
            liveness.check_liveness(self.repo, self.control, self.state)
        mocks[-1].assert_not_called()
        self.assertFalse((self.state / "wake-history").exists())

    def test_only_an_accepted_goal_revision_moves_the_budget_without_review(self):
        mocks = self._mock_browser()
        tick = lambda: liveness.check_liveness(self.repo, self.control, self.state)
        self.assertEqual(tick(), "recovering")
        self.admission.return_value["epoch"] = 5
        with patch.object(liveness.time, "time", return_value=time.time() + 120):
            self.assertEqual(tick(), "stalled_idle_handoff")
            self.admission.return_value["goal_revision"] = "new"
            self.assertEqual(tick(), "idle_grace")
            self.admission.return_value["goal_revision"] = "v1"
            self.assertEqual(tick(), "stalled_idle_handoff")
        mocks[-1].assert_called_once()

    def test_stale_unfinished_request_is_classified_as_stall(self):
        self._mock_browser()
        requests = self.control / "automation/do_again/requests"
        path = requests / "r2.json"
        path.write_text("{}")
        os.utime(path, (time.time() - 7500, time.time() - 7500))
        self.assertEqual(liveness.check_liveness(self.repo, self.control, self.state), "stalled_pending")

    def test_continuous_disabled_never_opens_browser(self):
        (self.repo / "do-again.toml").write_text("[do_again]\ncontinuous = false\n")
        with patch.object(liveness.browser, "ensure_browser_running") as browser:
            self.assertEqual(liveness.check_liveness(self.repo, self.control, self.state), "disabled")
            browser.assert_not_called()

    def test_send_exception_keeps_durable_at_most_once_budget(self):
        mocks = self._mock_browser()
        mocks[-1].side_effect = RuntimeError("transport uncertain")
        with self.assertRaisesRegex(RuntimeError, "transport uncertain"):
            liveness.check_liveness(self.repo, self.control, self.state)
        value = json.loads((self.state / "liveness.json").read_text())
        self.assertEqual(value["attempts"], 1)
        mocks[-1].side_effect = None
        liveness.check_liveness(self.repo, self.control, self.state)
        mocks[-1].assert_called_once()

    def _stalled_project(self):
        self._mock_browser()
        with (self.repo / "do-again.toml").open("a") as settings:
            settings.write('report_stalls = true\nstall_issue_repo = "Tran-Steven/do-again"\n')
        tick = lambda: liveness.check_liveness(self.repo, self.control, self.state)
        self.assertEqual(tick(), "recovering")
        deadline = time.time() + 61

        def report(offset=0):
            with patch.object(liveness.time, "time", return_value=deadline + offset):
                self.assertEqual(tick(), "stalled_idle_handoff")
            return json.loads((self.state / "liveness.json").read_text())

        return report

    def test_unavailable_issue_cli_is_recorded_without_crash(self):
        report = self._stalled_project()
        with patch.object(liveness.subprocess, "run", side_effect=FileNotFoundError("missing")):
            value = report()
        self.assertEqual(value["issue_report"], "unavailable")
        self.assertGreater(value["next_report_at"], time.time())

    def test_issue_reporting_deduplicates_existing_issue_even_after_closure(self):
        report = self._stalled_project()
        existing = Mock(returncode=0, stdout=json.dumps([
            {"number": 42, "state": "OPEN", "title": "[do-again] No-progress after bounded continuation (repo)"}
        ]))
        with patch.object(liveness.subprocess, "run", return_value=existing) as run:
            self.assertEqual(report()["issue_number"], 42)
            (self.state / "liveness.json").unlink()
            run.return_value = Mock(returncode=0, stdout="[]")
            self.assertEqual(report(3660)["issue_number"], 42)
        run.assert_called_once()
        self.assertNotIn(str(self.repo.parent), str(run.call_args))

    def test_issue_reporting_restart_dedupes_without_search_index(self):
        report = self._stalled_project()
        empty = Mock(returncode=0, stdout="[]")
        created = Mock(returncode=0, stdout="https://github.com/Tran-Steven/do-again/issues/19\n")
        with patch.object(liveness.subprocess, "run", side_effect=[empty, created]) as run:
            first = report()
            (self.state / "liveness.json").unlink()
            second = report(7200)
        self.assertEqual(first["issue_report"], "created")
        self.assertEqual(first["issue_number"], 19)
        self.assertEqual(second["issue_report"], "existing")
        self.assertEqual(second["issue_number"], 19)
        self.assertNotIn("--search", run.call_args_list[0].args[0])
        self.assertEqual(run.call_count, 2)

    def test_issue_reporting_creates_sanitized_issue_once(self):
        report = self._stalled_project()
        listed = Mock(returncode=0, stdout="[]")
        created = Mock(returncode=0, stdout="https://github.com/Tran-Steven/do-again/issues/11\n")
        with patch.object(liveness.subprocess, "run", side_effect=[listed, created]) as run:
            value = report()
            report()
        self.assertEqual(value["issue_number"], 11)
        self.assertEqual(value["issue_report"], "created")
        self.assertEqual(run.call_count, 2)
        self.assertIn("No candidate records", str(run.call_args))
        self.assertNotIn(str(self.repo.parent), str(run.call_args))
        self.assertNotIn("(repo)", str(run.call_args))
        self.assertNotIn("chatgpt.com", str(run.call_args))

    def test_issue_timeout_reconciles_by_read_only_even_when_prior_post_is_temporarily_invisible(self):
        report = self._stalled_project()
        empty = Mock(returncode=0, stdout="[]")
        timeout = liveness.subprocess.TimeoutExpired("gh", 30)
        with patch.object(liveness.subprocess, "run", side_effect=[empty, timeout, empty]) as run:
            self.assertEqual(report()["issue_report"], "uncertain")
            create = run.call_args.args[0]
            title = create[create.index("--title") + 1]
            (self.state / "liveness.json").unlink()
            self.assertEqual(report(2)["issue_report"], "uncertain")
            self.assertEqual([call.args[0][2] for call in run.call_args_list], ["list", "create", "list"])
        visible = Mock(returncode=0, stdout=json.dumps([{"number": 78, "state": "CLOSED", "title": title}]))
        with patch.object(liveness.subprocess, "run", return_value=visible) as run:
            self.assertEqual(report(3660)["issue_number"], 78)
            self.assertEqual(report(8000)["issue_number"], 78)
        run.assert_called_once()

    def test_incomplete_or_ambiguous_issue_lookup_never_posts(self):
        report = self._stalled_project()
        for i, raw in enumerate(('{}', '[null]', '[{"title":"a","title":"b","number":1}]',
                                 json.dumps([{"title": "other", "state": "OPEN", "number": n+1} for n in range(1000)]))):
            with patch.object(liveness.subprocess, "run", return_value=Mock(returncode=0, stdout=raw)) as run:
                self.assertEqual(report(i * 4000)["issue_report"], "unavailable")
                run.assert_called_once()
        self.assertFalse((self.state / "stall-reports").exists())

    def test_preupgrade_closed_issue_defers_the_first_revision_even_after_mirror_loss(self):
        report = self._stalled_project()
        old = Mock(returncode=0, stdout=json.dumps([{
            "number": 30, "title": "[do-again] No-progress after bounded continuation (repo)", "state": "CLOSED",
        }]))
        with patch.object(liveness.subprocess, "run", return_value=old) as run:
            self.assertEqual(report()["issue_report"], "legacy_unverified")
            (self.state / "liveness.json").unlink()
            self.assertEqual(report(31)["issue_report"], "legacy_unverified")
            for call in run.call_args_list:
                args = call.args[0]
                self.assertEqual(args[2], "list")
                self.assertEqual(args[args.index("--state") + 1], "all")
        self.admission.return_value["goal_revision"] = "v2"
        (self.state / "liveness.json").unlink()
        self.assertEqual(liveness.check_liveness(self.repo, self.control, self.state), "recovering")
        created = Mock(returncode=0, stdout="https://github.com/Tran-Steven/do-again/issues/111\n")
        with patch.object(liveness.subprocess, "run", side_effect=[old, created]):
            self.assertEqual(report(1000)["issue_number"], 111)

    def test_reporting_disabled_after_claim_prevents_issuance_and_retains_budget(self):
        report = self._stalled_project()
        reserve = liveness.reserve_bytes
        settings = self.repo / "do-again.toml"
        original = settings.read_text()

        def disable(path, data):
            reserve(path, data)
            settings.write_text(original.replace("report_stalls = true", "report_stalls = false"))

        with patch.object(liveness, "reserve_bytes", side_effect=disable), patch.object(
                liveness.subprocess, "run", return_value=Mock(returncode=0, stdout="[]")) as run:
            with self.assertRaisesRegex(liveness.browser.BrowserError, "changed before wake"):
                report()
            settings.write_text(original)
            self.assertEqual(report(4000)["issue_report"], "uncertain")
            self.assertEqual([call.args[0][2] for call in run.call_args_list], ["list", "list"])

    def test_issue_lookup_cannot_cross_a_pause(self):
        report = self._stalled_project()

        def pause(*args, **kwargs):
            self.admission.return_value["epoch"] += 1
            return Mock(returncode=0, stdout="[]")

        with patch.object(liveness.subprocess, "run", side_effect=pause) as run:
            with self.assertRaisesRegex(liveness.browser.BrowserError, "changed before wake"):
                report()
        run.assert_called_once()
        self.assertFalse((self.state / "stall-reports").exists())

    def test_competing_incident_claims_only_permit_one_attempt(self):
        report = self._stalled_project()
        reserve = liveness.reserve_bytes

        def competing(path, body):
            reserve(path, body)
            reserve(path, body)

        with patch.object(liveness, "reserve_bytes", side_effect=competing), patch.object(
                liveness.subprocess, "run", return_value=Mock(returncode=0, stdout="[]")) as run:
            self.assertEqual(report()["issue_report"], "uncertain")
            self.assertEqual(report(3660)["issue_report"], "uncertain")
            self.assertEqual([call.args[0][2] for call in run.call_args_list], ["list", "list"])


class CiGoalLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.passive = self.enterContext(patch.object(liveness.browser, "browser_status", return_value={
            "running": True, "auth_required": False, "port": 9223,
        }))
        self.enterContext(patch.object(liveness.wakes, "checkout_guard", return_value=lambda: True))
        self.admission = self.enterContext(patch.object(liveness.wakes, "require_active", return_value={
            "epoch": 1, "goal_revision": "v1", "unresolved_executions": [],
        }))
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.repo = self.root / "repo"
        self.control = self.root / "control"
        self.state = self.root / "state"
        self.repo.mkdir()
        self.control.mkdir()
        self.state.mkdir()
        (self.repo / "do-again.toml").write_text(
            "[do_again]\ncontinuous = true\nidle_seconds = 60\nrecovery_seconds = 60\n"
        )
        (self.control / "automation/do_again/requests").mkdir(parents=True)
        (self.control / "automation/do_again/receipts").mkdir(parents=True)

    def _request(self, state="waiting_for_ci"):
        payload = {
            "schema_version": 1,
            "request_id": "ci-wait-1",
            "operation": "status",
            "args": {},
            "expected": {},
            "limits": {},
            "continuation": {
                "acknowledged_receipts": [],
                "goal_state": state,
                "goal_id": "rollout-pr11",
                "ci": {
                    "repository": "Tran-Steven/do-again",
                    "run_id": 37716899421,
                    "head_sha": "1d92d174d49e058e0dfe46d55b5fe7bceba70fe5",
                },
            },
        }
        path = self.control / "automation/do_again/requests/ci-wait-1.json"
        path.write_text(json.dumps(payload))
        (self.control / "automation/do_again/receipts/ci-wait-1.json").write_text(
            json.dumps({"request_id":"ci-wait-1","state":"succeeded",
                        "request_fingerprint": liveness.request_fingerprint(payload)})
        )

    def _browser(self):
        patches = [
            patch.object(liveness.browser, "ensure_browser_running", return_value={"port":9223}),
            patch.object(liveness.browser, "project_record", return_value={"chat_url":"https://chatgpt.com/c/x"}),
            patch.object(liveness.browser, "_find_chatgpt_target", return_value={"id":"target"}),
            patch.object(liveness.browser, "_assistant_snapshot", return_value={"busy": False}),
            patch.object(liveness.browser, "_context_limit_warning", return_value=""),
            patch.object(liveness.browser, "_page_contains", return_value=False),
            patch.object(liveness.browser, "send_message"),
        ]
        mocks=[p.start() for p in patches]
        for p in patches: self.addCleanup(p.stop)
        return mocks

    def test_waiting_ci_stays_quiet_until_terminal(self):
        self._request()
        mocks=self._browser()
        with patch.object(liveness, "_github_actions_run", return_value={
            "state":"waiting","status":"in_progress","head_sha":"1d92d174d49e058e0dfe46d55b5fe7bceba70fe5"
        }):
            self.assertEqual(liveness.check_liveness(self.repo,self.control,self.state),"waiting_for_ci")
        mocks[-1].assert_not_called()

    def test_wait_backoff_uses_real_fresh_status_after_brief_or_prolonged_outages(self):
        self._request()
        send = self._browser()[-1]
        head = "1d92d174d49e058e0dfe46d55b5fe7bceba70fe5"
        pending = {"state": "waiting", "status": "in_progress", "head_sha": head}
        outage = {"state": "unavailable", "error": "unreachable"}
        done = {"state": "terminal", "status": "completed", "head_sha": head, "conclusion": "success"}
        start = time.time()

        def tick(offset):
            with patch.object(liveness.time, "time", return_value=start + offset):
                return liveness.check_liveness(self.repo, self.control, self.state)

        with patch.object(liveness, "_github_actions_run", side_effect=[pending, pending, outage, outage, outage, done]) as probe:
            for offset in (0, 2, 29, 30, 31, 60, 89):
                self.assertEqual(tick(offset), "waiting_for_ci")
            self.assertEqual(probe.call_count, 2)
            for offset in (90, 95, 120, 149):
                self.assertEqual(tick(offset), "blocked")
            self.assertEqual(tick(150), "stalled_ci_probe")
            self.assertEqual(tick(269), "stalled_ci_probe")
            send.assert_not_called()
            self.assertEqual(tick(270), "recovering")
            self.assertEqual(probe.call_count, 6)
            send.assert_called_once()

    def test_missing_or_contradictory_run_status_cannot_masquerade_as_a_valid_wait(self):
        ci = dict(repository="owner/repo", run_id=500, head_sha="a" * 40)
        row = dict(repository=ci["repository"], id=500, run_attempt=1, head_sha=ci["head_sha"])
        for change in ({}, {"status": None}, {"status": "unknown"}, {"status": "queued", "conclusion": "success"}):
            with patch.object(liveness.subprocess, "run", return_value=Mock(
                    returncode=0, stdout=json.dumps(row | change))):
                self.assertEqual(liveness._github_actions_run(ci)["state"], "invalid")

    def test_terminal_ci_resumes_exactly_once_across_restart(self):
        self._request()
        mocks=self._browser()
        probe={"state":"terminal","status":"completed","conclusion":"success","head_sha":"1d92d174d49e058e0dfe46d55b5fe7bceba70fe5"}
        with patch.object(liveness, "_github_actions_run", return_value=probe):
            self.assertEqual(liveness.check_liveness(self.repo,self.control,self.state),"recovering")
            self.assertEqual(liveness.check_liveness(self.repo,self.control,self.state),"recovering")
        mocks[-1].assert_called_once()
        state=json.loads((self.state/"liveness.json").read_text())
        self.assertEqual(state["goal_state"],"waiting_for_ci")
        self.assertEqual(state["ci_conclusion"],"success")
        self.assertIn("ci_terminal_fingerprint",state)

    def test_terminal_failed_ci_also_wakes_agent_for_diagnosis(self):
        self._request()
        mocks=self._browser()
        with patch.object(liveness, "_github_actions_run", return_value={
            "state":"terminal","status":"completed","conclusion":"failure","head_sha":"1d92d174d49e058e0dfe46d55b5fe7bceba70fe5"
        }):
            self.assertEqual(liveness.check_liveness(self.repo,self.control,self.state),"recovering")
        sent=mocks[-1].call_args.args[1]
        self.assertIn("failure",sent)
        self.assertIn("diagnose before mutation",sent)

    def test_ci_head_mismatch_blocks_without_prompt(self):
        self._request()
        mocks=self._browser()
        with patch.object(liveness, "_github_actions_run", return_value={
            "state":"mismatch","status":"completed","conclusion":"success","head_sha":"0"*40
        }):
            self.assertEqual(liveness.check_liveness(self.repo,self.control,self.state),"blocked")
        mocks[-1].assert_not_called()

    def test_completed_waiting_goal_with_newer_receipt_resumes_continuous_watchdog(self):
        self._request(state="waiting_for_execution")
        goal_receipt=self.control/"automation/do_again/receipts/ci-wait-1.json"
        os.utime(goal_receipt,(time.time()-3600,time.time()-3600))
        completed_request(self.control, "newer-done", time.time())
        mocks=self._browser()
        with patch.object(liveness.browser,"_assistant_snapshot",return_value={"busy":False}),patch.object(
            liveness.browser,"_context_limit_warning",return_value=""
        ):
            self.assertEqual(liveness.check_liveness(self.repo,self.control,self.state),"idle_grace")
        row=json.loads((self.state/"liveness.json").read_text())
        self.assertEqual(row["state"],"idle_grace")
        self.assertEqual(row["receipt_id"],"newer-done")
        mocks[-1].assert_not_called()

    def test_completed_waiting_goal_without_newer_receipt_unlocks_after_deadline(self):
        self._request(state="waiting_for_execution")
        path=self.control/"automation/do_again/receipts/ci-wait-1.json"
        os.utime(path,(time.time()-3600,time.time()-3600))
        value, action=liveness._handle_goal_lifecycle(
            self.repo,self.control,self.state,{},liveness._settings(self.repo))
        self.assertEqual(action,None)
        self.assertEqual(value["goal_state"],"in_progress")

    def test_waiting_goal_with_real_outstanding_execution_never_resumes(self):
        self._request(state="waiting_for_execution")
        (self.control/"automation/do_again/requests/pending.json").write_text("{}")
        value,action=liveness._handle_goal_lifecycle(
            self.repo,self.control,self.state,{},liveness._settings(self.repo))
        self.assertEqual((value["state"],action),("waiting_for_execution","wait"))

    def test_waiting_goal_with_no_matching_receipt_escalates_without_send(self):
        self._request(state="waiting_for_execution")
        (self.control/"automation/do_again/receipts/ci-wait-1.json").unlink()
        request=self.control/"automation/do_again/requests/ci-wait-1.json"
        os.utime(request,(time.time()-7500,time.time()-7500))
        mocks=self._browser()
        self.assertEqual(liveness.check_liveness(self.repo,self.control,self.state),"stalled_pending")
        mocks[-1].assert_not_called()

    def test_paused_and_validated_complete_never_prompt(self):
        mocks=self._browser()
        for goal_state in ("paused","validated_complete"):
            payload={
                "request_id":f"r-{goal_state}",
                "continuation":{"acknowledged_receipts":[],"goal_state":goal_state},
            }
            path=self.control/f"automation/do_again/requests/r-{goal_state}.json"
            path.write_text(json.dumps(payload))
            os.utime(path,None)
            self.assertEqual(liveness.check_liveness(self.repo,self.control,self.state),goal_state)
        mocks[-1].assert_not_called()


if __name__ == "__main__":
    unittest.main()

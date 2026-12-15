from __future__ import annotations

import hashlib
import json
import os
import subprocess
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import Mock, patch

from do_again.browser import cdp
from do_again.browser import runtime as browser
from do_again.browser.errors import BrowserAuthRequired, BrowserSubmissionUncertain
from do_again.core.control import CONTROL_RECORD_BYTES
from do_again.service import daemon
from receipt_fixture import ReceiptSurface, answer, terminal, transition_sender


class SimulatedCrash(BaseException):
    pass


class RolloverControlTests(unittest.TestCase):
    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.repo), *args], capture_output=True, check=True,
                              text=True).stdout.strip()

    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, {"DO_AGAIN_HOME": str(root / "home")}))
        self.repo = root / "repo"
        self.repo.mkdir()
        self.control = browser._control_worktree_for_repo(self.repo)
        self.control.parent.mkdir(parents=True)
        self.git("init", "-b", "main")
        self.git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                 "commit", "--allow-empty", "-qm", "source")
        self.head = self.git("rev-parse", "HEAD")
        remote = str(root / "remote.git")
        self.git("remote", "add", "origin", remote)
        self.git("update-ref", "refs/remotes/origin/operator-control", self.head)
        self.git("worktree", "add", "--detach", str(self.control), self.head)
        self.old = cdp.Target("old", "https://chatgpt.com/c/old", "", "offline")
        self.record = browser.register_project(self.repo, remote_url=remote,
                                               control_branch="operator-control", chat_url=self.old.url)
        new = cdp.Target("new", browser.CHATGPT_URL, "", "offline")
        self.create = self.enterContext(patch.object(cdp, "create_target", return_value=new))
        self.enterContext(patch.object(browser, "wait_for_authenticated", return_value=(new, {})))
        self.enterContext(patch.object(cdp, "close_target", return_value=True))
        self.enterContext(patch.object(browser.secrets, "token_hex", return_value="fixed-token"))
        self.send = self.enterContext(patch.object(browser, "send_message",
                                      side_effect=transition_sender("DO_AGAIN_HANDOFF_READY fixed-token")))

    def test_live_outbox_requires_a_successful_poll_even_with_a_local_tracking_ref(self):
        state = self.control.parent / "state"
        (self.repo / "do-again.toml").write_text("[do_again]\nbrowser=true\n")
        queued = daemon._queue_receipt(state, terminal("receipt-handoff", state))
        agent = Mock(repo=self.repo, control_worktree=self.control, branch="operator-control",
                     state_dir=state, remote="origin", stop_requested=False)
        agent.synced_control_head.return_value = None
        with (
            patch.object(daemon.admission, "require_active", return_value={"goal_revision": "test", "epoch": 1}), patch.object(daemon, "activate_project"),
            patch.object(browser, "ensure_browser_running", return_value={"port": 9224}),
            patch.object(browser, "_find_chatgpt_target", return_value=self.old),
            patch.object(browser, "_rollover_needed", return_value=True),
            patch.object(browser, "_page_contains", return_value=False),
            patch.object(browser, "_composer_state", return_value=dict(url=self.old.url, busy=False, empty=True)),
        ):
            with self.assertRaisesRegex(browser.BrowserError, "successful control synchronization"):
                daemon._drain_browser_outbox_locked(self.repo, state, agent=agent)
            agent.synced_control_head.return_value = self.head
            self.control.rename(self.control.with_name("removed"))
            with self.assertRaisesRegex(browser.BrowserError, "missing or unrelated control checkout"):
                daemon._drain_browser_outbox_locked(self.repo, state, agent=agent)
        self.assertTrue(queued.exists())
        self.assertFalse(daemon._uncertain_delivery_path(state).exists())
        self.create.assert_not_called()
        self.send.assert_not_called()

    def test_wrong_branch_over_the_same_empty_queue_stops_before_reservation(self):
        submit = self.send.side_effect

        def change(*args, **kwargs):
            self.git("-C", str(self.control), "switch", "-c", "other")
            return submit(*args, **kwargs)

        self.send.side_effect = change
        with self.assertRaisesRegex(browser.BrowserError, "rollover control"):
            browser._rollover_project_chat(self.repo, self.record, port=9224)
        transaction = browser._read_json(browser._rollover_transaction_path(self.repo))
        self.assertEqual(transaction["state"], "failed")
        self.assertNotIn("dispatch_reserved", transaction)
        self.assertEqual(browser.project_record(self.repo), self.record)

    def test_synced_empty_control_can_roll_over_and_saved_proof_remains_offline(self):
        poll = Mock(return_value=self.head)
        _, updated = browser._rollover_project_chat(self.repo, self.record, port=9224, poll_head=poll)
        self.assertEqual(browser._read_json(Path(updated["last_checkpoint_path"]))["control_head"], self.head)
        poll.assert_called_with(self.control, "operator-control", "origin")
        self.control.rename(self.control.with_name("removed"))
        self.assertIsNone(browser.project_route(self.repo))
        self.send.assert_called_once()


class HandoffRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(browser.handoff, "rollover_head", return_value="a"*40))
        self.enterContext(patch.object(daemon.admission, "require_active", return_value={"goal_revision": "test", "epoch": 1}))
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.state = self.root / "state"
        env = patch.dict(os.environ, {"DO_AGAIN_HOME": str(self.root / "home")})
        env.start()
        self.addCleanup(env.stop)
        self.old = cdp.Target("old", "https://chatgpt.com/c/old", "", "ws://127.0.0.1/old")
        self.new = cdp.Target("new", "https://chatgpt.com/c/new", "", "ws://127.0.0.1/new")
        self.receipt = terminal("receipt-handoff", self.state)

    def bind(self, target):
        return browser.register_project(
            self.repo,
            remote_url="https://github.com/example/repo.git",
            control_branch="operator-control",
            chat_url=target.url,
        )

    def delivery_mocks(self, mode):
        self.bind(self.old)
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.object(daemon, "activate_project"))
        stack.enter_context(patch.object(browser, "running_port", return_value=9224))
        stack.enter_context(patch.object(browser, "ensure_browser_running", return_value={"port": 9224}))
        stack.enter_context(patch.object(
            browser, "_find_chatgpt_target",
            side_effect=lambda port, url: self.new if url == self.new.url else self.old,
        ))
        auth = stack.enter_context(patch.object(
            browser, "wait_for_authenticated",
            side_effect=lambda port, **kwargs: (kwargs["target"], {}),
        ))
        stack.enter_context(patch.object(browser, "_assistant_snapshot", return_value={"busy": False, "count": 0}))
        self.answers = stack.enter_context(patch.object(browser, "_answer_state", side_effect=browser.BrowserError()))
        needed = stack.enter_context(patch.object(browser, "_rollover_needed", return_value=mode == "proactive"))
        warnings = ["maximum length", "maximum length", ""] if mode == "reactive" else None
        stack.enter_context(patch.object(browser, "_context_limit_warning", side_effect=warnings, return_value=""))
        rollover = stack.enter_context(patch.object(
            browser, "_rollover_project_chat",
            side_effect=lambda repo, record, **kwargs: (self.new, self.bind(self.new)),
        ))
        contains = stack.enter_context(patch.object(browser, "_page_contains", return_value=False))
        stack.enter_context(patch.object(cdp, "evaluate", side_effect=lambda tab, js, **kw: dict(
            url=tab.url, users=0, focused=True, empty=kw["user_gesture"] or tab == self.old,
            matches=not kw["user_gesture"], submit_blocked=False,
            surfaces=["Chat"], controls=["GPT-6.2 High"], matching_users=0, busy=False,
        )))
        insert = stack.enter_context(patch.object(cdp, "insert_text"))
        stack.enter_context(patch.object(browser.time, "sleep"))

        def enter(target):
            intent = daemon._read_uncertain_delivery(self.state)
            self.assertEqual(intent["chat_url"], target.url)
            self.assertEqual(intent["dispatch"]["target_id"], target.id)
            self.assertEqual(intent["dispatch"]["chat_url"], target.url)
            self.assertEqual(intent["dispatch"]["prompt_sha256"],
                             hashlib.sha256(insert.call_args.args[1].encode()).hexdigest())
            self.assertEqual(intent["request_ids"], [self.receipt["request_id"]])
            self.assertEqual(
                intent["receipt_fingerprints"][self.receipt["request_id"]],
                daemon._receipt_fingerprint(self.receipt),
            )
            raise TimeoutError("lost reply after Enter")

        press = stack.enter_context(patch.object(cdp, "press_enter", side_effect=enter))
        return contains, rollover, press, insert, auth, needed

    def test_optional_review_does_not_supply_the_objective_or_cross_goal_boundaries(self):
        folder = browser._control_worktree_for_repo(self.repo) / "automation/do_again/requests"
        folder.mkdir(parents=True)
        note = dict(protocol="optional-review-notice-1", origin="human_diagnostic", scope="development_only",
                      status="unresolved", certainty="unverified", basis="recollection",
                      case_sha256="1"*64, revision_sha256="2"*64)

        def put(number, goal="goal-alpha", **fields):
            name = f"optional-{number}"
            (folder / (name + ".json")).write_text(json.dumps(dict(
                request_id=name, issued_at_utc=f"2025-11-01T16:0{number}:00Z",
                continuation=dict(goal_id=goal, goal_state="in_progress", **fields))))

        def handoff():
            result = browser._build_rollover_checkpoint(self.repo, self.bind(self.old), token="test")
            self.assertNotIn("private marker", json.dumps(result))
            return browser._checkpoint_transfer_view(result)

        put(1, review_notice=note)
        one = handoff()
        self.assertEqual(one["latest_operator_progress"]["review_references"], [note])
        self.assertNotIn(note["case_sha256"], one["objective"])
        revised = dict(note, revision_sha256="3"*64, basis="uncertain")
        put(2, review_notice=revised)
        put(3, summary="Run the next synthetic check")
        current = handoff()
        self.assertEqual(current["objective"], "Run the next synthetic check")
        self.assertEqual(current["latest_operator_progress"]["review_references"], [revised])
        changed = browser._build_rollover_checkpoint(self.repo, self.bind(self.old), token="changed")
        changed["latest_operator_progress"]["goal_id"] = "unrelated-goal"
        self.assertNotIn("review_references", browser._checkpoint_transfer_view(changed)["latest_operator_progress"])
        put(4, summary=dict(protocol="optional-review-1", note="private marker"))
        self.assertTrue(handoff()["latest_operator_progress"]["review_withheld"])
        old = dict(objective=json.dumps(dict(protocol="optional-review-1", note="private marker")),
                   latest_operator_progress=dict(summary=dict(note="private marker")))
        self.assertNotIn("private marker", json.dumps(browser._checkpoint_transfer_view(old)))
        put(5, goal="goal-beta", summary="Other work")
        self.assertNotIn("review_references", handoff()["latest_operator_progress"])

    def test_old_review_metadata_cannot_become_a_summary_or_objective(self):
        for text in ("optional-review-plan-2", "human_diagnostic", '{"protocol":"optional-review-pool-1"}',
                     json.dumps({"wrapped": json.dumps({"review_references": []})})):
            checkpoint = dict(objective=text, latest_operator_progress=dict(summary=text, goal_id="goal-alpha"))
            view = browser._checkpoint_transfer_view(checkpoint)
            self.assertIsNone(view["objective"])
            self.assertTrue(view["latest_operator_progress"]["review_withheld"])
            self.assertNotIn("summary", view["latest_operator_progress"])

    def test_only_active_work_guides_next_action_and_rejected_reviews_stay_withheld(self):
        from do_again.core.schema import request_fingerprint

        root = browser._control_worktree_for_repo(self.repo) / "automation/do_again"
        for folder in ("requests", "receipts", "cancellations"):
            (root / folder).mkdir(parents=True)
        note = dict(protocol="optional-review-notice-1", origin="human_diagnostic", scope="development_only",
                    status="unresolved", certainty="unverified", basis="recollection",
                    case_sha256="a" * 64, revision_sha256="b" * 64)

        def put(index, state, goal="goal-alpha", **fields):
            rid = f"request-{index}"
            request = dict(request_id=rid, issued_at_utc=f"2025-11-01T16:0{index}:00Z",
                           continuation=dict(goal_id=goal, goal_state="in_progress", **fields))
            (root / "requests" / (rid + ".json")).write_text(json.dumps(request))
            if state:
                (root / "receipts" / (rid + ".json")).write_text(json.dumps(
                    dict(request_id=rid, request_fingerprint=request_fingerprint(request), state=state)))

        def handoff():
            return browser._checkpoint_transfer_view(
                browser._build_rollover_checkpoint(self.repo, self.bind(self.old), token="test"))

        put(1, None, "other-goal", summary="Ignore this former task")
        put(2, "failed", "other-goal", summary="Ignore this failure")
        put(3, "succeeded", summary="Check the synthetic result")
        put(4, None, review_notice=note)
        self.assertEqual(handoff()["objective"], "Check the synthetic result")
        put(5, "blocked", review_notice=dict(note, revision_sha256="c" * 64))
        put(6, "succeeded", summary="Inspect the matching receipt")
        view = handoff()
        self.assertNotIn("review_references", view["latest_operator_progress"])
        self.assertEqual(view["goal_pending_count"], 1)
        self.assertEqual(view["goal_unresolved_count"], 1)
        self.assertEqual(view["pending_request_count"], 2)
        self.assertEqual(view["unresolved_count"], 2)
        (root / "cancellations" / "request-4.json").write_text("{}")
        self.assertIn("request-5", handoff()["next_action"])
        (root / "cancellations" / "request-5.json").write_text("{}")
        self.assertNotIn("request-", handoff()["next_action"])
        self.assertNotIn("review_references", handoff()["latest_operator_progress"])

    def test_checkpoint_uses_same_goal_as_watchdog_and_retains_latest_receipt(self):
        from do_again.service import liveness
        from do_again.core.schema import request_fingerprint

        control = browser._control_worktree_for_repo(self.repo)
        requests = control / "automation/do_again/requests"
        receipts = requests.parent / "receipts"
        requests.mkdir(parents=True)
        receipts.mkdir()
        for i in range(42):
            name = "a-latest" if i == 41 else f"z-older-{i:02d}"
            issued = "2025-11-01T09:41:00-07:00" if i == 41 else f"2025-11-01T16:{i:02d}:00Z"
            request = dict(request_id=name, issued_at_utc=issued, continuation={
                "summary": name, "goal_state": "completed" if i == 41 else "in_progress",
                "acknowledged_receipts": [f"acknowledged-{i}" for i in range(70)],
                "extra": "private and not needed",
            })
            (requests / f"{name}.json").write_text(json.dumps(request))
            (receipts / f"{name}.json").write_text(json.dumps({
                "request_id": name, "finished_at_utc": issued, "state": "succeeded",
                "request_fingerprint": request_fingerprint(request),
            }))
        for key, issued in (("future-time", "2099-01-01T00:00:00Z"), ("invalid-time", "invalid")):
            (requests / f"{key}.json").write_text(json.dumps({
                "issued_at_utc": issued, "continuation": {"summary": "resume old work"},
            }))
        checkpoint = browser._build_rollover_checkpoint(self.repo, self.bind(self.old), token="test")
        view = browser._checkpoint_transfer_view(checkpoint)
        self.assertEqual(view["goal_request_id"], liveness._latest_goal(control)["request_id"])
        self.assertEqual(view["objective"], "a-latest")
        self.assertEqual(view["goal_request_sha256"], request_fingerprint(request))
        self.assertEqual(view["completed_request_ids"][-1], "a-latest")
        self.assertIn("a-latest", view["receipts"])
        self.assertEqual(view["excluded_request_count"], 2)
        self.assertIn("Do not resume", view["next_action"])
        self.assertEqual(len(view["latest_operator_progress"]["acknowledged_receipts"]), 40)
        self.assertNotIn("extra", view["latest_operator_progress"])
        self.assertEqual(len(checkpoint["latest_operator_progress"]["acknowledged_receipts"]), 70)
        (receipts / "a-latest.json").write_text(json.dumps({
            "request_id": "a-latest", "request_fingerprint": "changed", "state": "succeeded",
        }))
        with self.assertRaisesRegex(browser.BrowserError, "does not match"):
            browser._build_rollover_checkpoint(self.repo, self.bind(self.old), token="test2")

    def test_timestamp_without_terminal_state_cannot_be_handed_off_as_complete(self):
        control = browser._control_worktree_for_repo(self.repo)
        root = control / "automation/do_again"
        rid = "waiting-request"
        browser._atomic_json(root / "requests" / f"{rid}.json",
                             dict(request_id=rid, continuation=dict(goal_state="waiting_for_execution")))
        browser._atomic_json(root / "receipts" / f"{rid}.json",
                             dict(request_id=rid, finished_at_utc="2025-11-01T16:02:00Z"))
        with self.assertRaisesRegex(browser.BrowserError, "does not match"):
            browser._build_rollover_checkpoint(self.repo, self.bind(self.old), token="test")

    def test_cancelled_goal_and_ci_attempt_are_preserved_in_the_successor(self):
        from do_again.core.schema import request_fingerprint
        control = browser._control_worktree_for_repo(self.repo)
        root = control / "automation/do_again"
        for name in ("requests", "receipts", "cancellations"):
            (root / name).mkdir(parents=True)
        rid = "request-42"
        ci = {"repository": "fixture/code", "head_sha": "a" * 40, "run_id": 9, "run_attempt": 3,
              "extra": "unrelated note"}
        request = {"request_id": rid, "continuation": {
            "goal_id": "goal-alpha", "goal_state": "waiting_for_ci", "ci": ci,
            "acknowledged_receipts": [{"summary": "unrelated note"}],
        }}
        (root / "requests" / (rid + ".json")).write_text(json.dumps(request))
        (root / "receipts" / (rid + ".json")).write_text(json.dumps({
            "request_id": rid, "request_fingerprint": request_fingerprint(request), "state": "succeeded",
        }))

        def build():
            cp = browser._build_rollover_checkpoint(self.repo, self.bind(self.old), token="test")
            self.assertNotIn("unrelated note", json.dumps(cp))
            return browser._checkpoint_transfer_view(cp)

        view = build()
        self.assertEqual(view["latest_operator_progress"]["ci"]["run_attempt"], 3)
        self.assertEqual(view["goal_receipt"]["binding"], "matched")
        (root / "cancellations" / (rid + ".json")).write_text("{}")
        stopped = build()
        self.assertEqual(stopped["latest_operator_progress"]["goal_state"], "cancelled")
        self.assertEqual(stopped["cancellation_unverified_count"], 1)
        self.assertEqual(stopped["cancelled_request_count"], 0)
        self.assertIn("Do not resume", stopped["next_action"])
        self.assertNotIn("ci", stopped["latest_operator_progress"])

    def test_pending_cancel_only_becomes_confirmed_with_the_matching_terminal_receipt(self):
        from do_again.core.progress import queue_snapshot
        from do_again.core.schema import request_fingerprint
        control = browser._control_worktree_for_repo(self.repo)
        root = control / "automation/do_again"
        for name in ("requests", "receipts", "cancellations"):
            (root / name).mkdir(parents=True)
        rid = "request-stop"
        request = dict(request_id=rid, issued_at_utc="2025-11-01T16:01:00Z",
                       continuation=dict(goal_id="goal-stop", goal_state="in_progress"))
        key = dict(request_id=rid, request_fingerprint=request_fingerprint(request))
        marker = dict(key, schema_version=1, state="cancelled_before_execution",
                      cancelled_at_utc="2025-11-01T16:02:00Z", reason="PRIVATE_REASON")
        (root / "requests" / (rid + ".json")).write_text(json.dumps(request))
        path = root / "cancellations" / (rid + ".json")
        path.write_text(json.dumps(marker))

        def counts():
            cp = browser._build_rollover_checkpoint(self.repo, self.bind(self.old), token="test")
            self.assertNotIn("PRIVATE_REASON", json.dumps(cp))
            view = browser._checkpoint_transfer_view(cp)
            self.assertEqual(view["pending_request_count"], 0)
            self.assertIn("Do not resume", view["next_action"])
            return (view["cancellation_requested_count"], view["cancelled_request_count"],
                    view["cancellation_unverified_count"])

        self.assertEqual(counts(), (1, 0, 0))
        self.assertIn(rid, queue_snapshot(control, 1800000000).pending)
        receipt = root / "receipts" / (rid + ".json")
        receipt.write_text(json.dumps(dict(key, state="cancelled", finished_at_utc="2025-11-01T16:03:00Z")))
        self.assertEqual(counts(), (0, 1, 0))
        path.unlink()
        self.assertEqual(counts(), (0, 1, 0))
        old = browser._checkpoint_transfer_view({"cancelled_request_ids": [rid]})
        self.assertEqual((old["cancelled_request_count"], old["cancellation_unverified_count"]), (0, 1))

    def test_long_ids_are_budgeted_by_encoded_bytes_and_keep_current_failure(self):
        from do_again.browser import handoff
        ids = [f"task-{n:03}" + "x" * 150 for n in range(102)]
        receipts = {rid: dict(state="blocked", sha256="e" * 64) for rid in ids[:61]}
        checkpoint = {
            "handoff_token": "abc", "goal_request_id": ids[0], "completed_request_ids": ids[:61],
            "pending_request_ids": ids[61:], "objective": "界" * 1800, "receipts": receipts,
            "latest_operator_progress": {"acknowledged_receipts": ids[:60]},
            "unresolved_issues": [dict(request_id=key, **receipt) for key, receipt in receipts.items()],
        }
        message = handoff.prompt("project", checkpoint)
        self.assertLessEqual(len(message.encode()), 32768)
        result, _ = json.JSONDecoder().raw_decode(message.split("Checkpoint JSON:\n")[1])
        self.assertEqual(result["goal_receipt"], receipts[ids[0]])
        self.assertEqual(result["pending_request_ids"][-1], ids[-1])
        self.assertEqual(result["unresolved_count"], 61)
        self.assertEqual(result["unresolved_issues"][-1]["request_id"], ids[60])
        self.assertEqual(result["completed_request_count"], 61)
        self.assertLess(len(result["completed_request_ids"]), 40)
        self.assertEqual(len(checkpoint["receipts"]), 61)
        with self.assertRaises(browser.BrowserError):
            handoff.prompt("p" * 32768, checkpoint)

    def test_actual_rollover_prompt_uses_bounded_transfer_and_keeps_full_checkpoint(self):
        record = self.bind(self.old)
        checkpoint = {
            "schema_version": 1,
            "handoff_token": "fixed-token",
            "project": "repo",
            "objective": "evaluate the existing goal",
            "completed_request_ids": [f"done-{i}" for i in range(100)],
            "pending_request_ids": [f"pending-{i}" for i in range(75)],
            "receipts": {f"done-{i}": {"state": "succeeded", "sha256": str(i)} for i in range(100)},
            "unresolved_issues": [{"request_id": f"bad-{i}", "state": "failed"} for i in range(30)],
        }
        with (
            patch.object(browser, "_build_rollover_checkpoint", return_value=checkpoint),
            patch.object(browser.secrets, "token_hex", return_value="fixed-token"),
            patch.object(cdp, "create_target", return_value=self.new),
            patch.object(browser, "wait_for_authenticated", return_value=(self.new, {})),
            patch.object(browser, "send_message", side_effect=transition_sender("DO_AGAIN_HANDOFF_READY fixed-token", self.new.url)) as send,
            patch.object(cdp, "close_target"),
        ):
            browser._rollover_project_chat(self.repo, record, port=9224, old_target=self.old)
        prompt = send.call_args.args[1]
        tx = json.loads(browser._rollover_transaction_path(self.repo).read_text())
        self.assertEqual(tx["prompt_sha256"], hashlib.sha256(prompt.encode()).hexdigest())
        self.assertEqual(tx["checkpoint_sha256"], browser._sha256_file(Path(tx["checkpoint_path"])))
        transferred, _ = json.JSONDecoder().raw_decode(prompt.split("Checkpoint JSON:\n", 1)[1])
        self.assertEqual(transferred["completed_request_ids"], checkpoint["completed_request_ids"][-40:])
        self.assertEqual(transferred["pending_request_ids"], checkpoint["pending_request_ids"][-40:])
        self.assertEqual(transferred["completed_request_count"], 100)
        self.assertEqual(transferred["pending_request_count"], 75)
        self.assertEqual(len(transferred["receipts"]), 40)
        self.assertEqual(len(transferred["unresolved_issues"]), 20)
        durable = json.loads(Path(transferred["durable_checkpoint_path"]).read_text())
        self.assertEqual(len(durable["completed_request_ids"]), 100)
        self.assertEqual(len(durable["pending_request_ids"]), 75)
        self.assertEqual(len(durable["receipts"]), 100)
        self.assertEqual(len(durable["unresolved_issues"]), 30)

    def assert_rollover_delivery(self, mode):
        queued = daemon._queue_receipt(self.state, self.receipt)
        contains, rollover, press, insert, _, _ = self.delivery_mocks(mode)
        with self.assertRaises(BrowserSubmissionUncertain):
            daemon._drain_browser_outbox_locked(self.repo, self.state)
        self.assertEqual(daemon._read_uncertain_delivery(self.state)["chat_url"], self.new.url)
        self.assertTrue(queued.exists())
        for _ in range(3):
            with self.assertRaises(BrowserSubmissionUncertain):
                daemon._drain_browser_outbox_locked(self.repo, self.state)
        rollover.assert_called_once()
        press.assert_called_once_with(self.new)
        contains.return_value = True
        with self.assertRaises(BrowserSubmissionUncertain):
            daemon._drain_browser_outbox_locked(self.repo, self.state)
        self.answers.side_effect = None
        self.answers.return_value = answer(insert.call_args.args[1], [self.receipt], self.new.url, prior=0)
        self.assertEqual(daemon._drain_browser_outbox_locked(self.repo, self.state), 1)
        self.assertFalse(queued.exists())
        self.assertFalse(daemon._uncertain_delivery_path(self.state).exists())
        self.assertIsNone(daemon._queue_receipt(self.state, self.receipt, repo=self.repo))
        self.assertEqual(daemon._drain_browser_outbox_locked(self.repo, self.state), 0)
        press.assert_called_once()

    def test_proactive_rollover_journals_successor_before_enter_and_never_replays(self):
        self.assert_rollover_delivery("proactive")

    def test_context_limit_retry_journals_successor_before_enter_and_never_replays(self):
        self.assert_rollover_delivery("reactive")

    def test_preparation_failure_after_rollover_has_no_false_dispatch_intent(self):
        queued = daemon._queue_receipt(self.state, self.receipt)
        _, rollover, press, insert, _, needed = self.delivery_mocks("proactive")
        insert.side_effect = RuntimeError("composer transport failed before Enter")
        with self.assertRaisesRegex(RuntimeError, "before Enter"):
            daemon._drain_browser_outbox_locked(self.repo, self.state)
        self.assertTrue(queued.exists())
        self.assertFalse(daemon._uncertain_delivery_path(self.state).exists())
        press.assert_not_called()
        needed.return_value = False
        insert.side_effect = None
        with self.assertRaises(BrowserSubmissionUncertain):
            daemon._drain_browser_outbox_locked(self.repo, self.state)
        rollover.assert_called_once()
        press.assert_called_once_with(self.new)

    def test_authentication_failure_after_rollover_stops_before_dispatch(self):
        queued = daemon._queue_receipt(self.state, self.receipt)
        _, _, press, _, auth, _ = self.delivery_mocks("proactive")
        auth.side_effect = BrowserAuthRequired("sign in required")
        with self.assertRaises(BrowserAuthRequired):
            daemon._drain_browser_outbox_locked(self.repo, self.state)
        self.assertTrue(queued.exists())
        self.assertFalse(daemon._uncertain_delivery_path(self.state).exists())
        press.assert_not_called()

    def test_journal_write_failure_prevents_enter(self):
        queued = daemon._queue_receipt(self.state, self.receipt)
        _, _, press, insert, _, _ = self.delivery_mocks("proactive")
        write = daemon.reserve_bytes

        def fail_intent(path, value):
            if path == daemon._uncertain_delivery_path(self.state):
                raise OSError("intent disk write failed")
            return write(path, value)

        with patch.object(daemon, "reserve_bytes", side_effect=fail_intent):
            with self.assertRaisesRegex(OSError, "intent disk"):
                daemon._drain_browser_outbox_locked(self.repo, self.state)
        self.assertTrue(queued.exists())
        insert.assert_called_once()
        press.assert_not_called()

    def assert_rollover_bootstrap_is_not_replayed(self, failure, expected_state):
        self.bind(self.old)
        queued = daemon._queue_receipt(self.state, self.receipt)
        checkpoint = {
            "handoff_token": "fixed-token", "completed_request_ids": [],
            "pending_request_ids": [], "receipts": {},
        }

        def interrupt(proof):
            raise failure

        uncertain_bootstrap = transition_sender("unused", after_reserve=interrupt)

        with (
            patch.object(daemon, "activate_project"),
            patch.object(browser, "ensure_browser_running", return_value={"port": 9224}),
            patch.object(browser, "_find_chatgpt_target", return_value=self.old),
            patch.object(browser, "_rollover_needed", return_value=True),
            patch.object(browser, "_page_contains", return_value=False),
            patch.object(browser, "_composer_state", return_value=dict(url=self.old.url, busy=False, empty=True)),
            patch.object(browser, "_build_rollover_checkpoint", return_value=checkpoint),
            patch.object(browser.secrets, "token_hex", return_value="fixed-token"),
            patch.object(cdp, "create_target", return_value=self.new) as create,
            patch.object(browser, "wait_for_authenticated", return_value=(self.new, {})),
            patch.object(browser, "send_message", side_effect=uncertain_bootstrap) as send,
            patch.object(cdp, "close_target") as close,
        ):
            with self.assertRaises(type(failure)):
                daemon._drain_browser_outbox_locked(self.repo, self.state)
            for _ in range(2):
                with self.assertRaises(BrowserSubmissionUncertain):
                    daemon._drain_browser_outbox_locked(self.repo, self.state)
        create.assert_called_once()
        send.assert_called_once()
        close.assert_not_called()
        self.assertTrue(queued.exists())
        self.assertFalse(daemon._uncertain_delivery_path(self.state).exists())
        self.assertEqual(browser.project_record(self.repo)["chat_url"], self.old.url)
        transaction = browser._read_json(browser._rollover_transaction_path(self.repo))
        self.assertEqual(transaction["state"], expected_state)
        self.assertEqual(transaction["successor_target_id"], self.new.id)

    def test_uncertain_rollover_bootstrap_is_never_replayed_by_receipt_recovery(self):
        self.assert_rollover_bootstrap_is_not_replayed(
            BrowserSubmissionUncertain("rollover reply lost after Enter"), "submission_uncertain"
        )

    def test_rollover_dispatch_intent_survives_process_exit_without_replay(self):
        self.assert_rollover_bootstrap_is_not_replayed(SimulatedCrash(), "dispatching")

    def assert_rollover_result_is_not_replayed(self, stage, failure):
        self.bind(self.old)
        daemon._queue_receipt(self.state, self.receipt)
        checkpoint = {
            "handoff_token": "fixed-token", "completed_request_ids": [],
            "pending_request_ids": [], "receipts": {},
        }
        write = browser._atomic_json
        failed = False

        def fail_after_state(path, value):
            nonlocal failed
            write(path, value)
            if path == browser._rollover_transaction_path(self.repo) and value.get("state") == stage and not failed:
                failed = True
                raise failure

        acknowledge = transition_sender("DO_AGAIN_HANDOFF_READY fixed-token", self.new.url)

        with (
            patch.object(daemon, "activate_project"),
            patch.object(browser, "ensure_browser_running", return_value={"port": 9224}),
            patch.object(browser, "_find_chatgpt_target", return_value=self.old),
            patch.object(browser, "_rollover_needed", return_value=True),
            patch.object(browser, "_page_contains", return_value=False),
            patch.object(browser, "_composer_state", return_value=dict(url=self.old.url, busy=False, empty=True)),
            patch.object(browser, "_build_rollover_checkpoint", return_value=checkpoint),
            patch.object(browser.secrets, "token_hex", return_value="fixed-token"),
            patch.object(cdp, "create_target", return_value=self.new) as create,
            patch.object(browser, "wait_for_authenticated", return_value=(self.new, {})),
            patch.object(browser, "send_message", side_effect=acknowledge) as send,
            patch.object(browser, "_atomic_json", side_effect=fail_after_state),
            patch.object(cdp, "close_target") as close,
        ):
            initial_error = BrowserSubmissionUncertain if isinstance(failure, Exception) else type(failure)
            with self.assertRaises(initial_error):
                daemon._drain_browser_outbox_locked(self.repo, self.state)
            with self.assertRaises(BrowserSubmissionUncertain):
                daemon._drain_browser_outbox_locked(self.repo, self.state)
        create.assert_called_once()
        send.assert_called_once()
        close.assert_not_called()
        self.assertEqual(browser.project_record(self.repo)["chat_url"], self.old.url)
        self.assertFalse(daemon._uncertain_delivery_path(self.state).exists())
        expected_state = "submission_uncertain" if isinstance(failure, Exception) else stage
        transaction = browser._read_json(browser._rollover_transaction_path(self.repo))
        self.assertEqual(transaction["state"], expected_state)

    def test_rollover_crash_after_successor_response_never_replays_handoff(self):
        self.assert_rollover_result_is_not_replayed("successor_created", SimulatedCrash())

    def test_rollover_crash_after_handoff_ack_never_replays_handoff(self):
        self.assert_rollover_result_is_not_replayed("acknowledged", SimulatedCrash())

    def simulate_rollover(self, record, *, before_reserve=None, after_reserve=None, after_send=None):
        submit = transition_sender("DO_AGAIN_HANDOFF_READY fixed-token", after_reserve=after_reserve)

        def send(*args, **kwargs):
            if before_reserve:
                before_reserve()
            sent = submit(*args, **kwargs)
            if after_send:
                after_send(sent)
            return sent

        with (
            patch.object(browser.secrets, "token_hex", return_value="fixed-token"),
            patch.object(cdp, "create_target", return_value=self.new),
            patch.object(browser, "wait_for_authenticated", return_value=(self.new, {})),
            patch.object(browser, "send_message", side_effect=send),
            patch.object(cdp, "close_target", return_value=True),
        ):
            browser._rollover_project_chat(self.repo, record, port=9224)

    def test_new_head_request_receipt_or_stop_invalidates_the_snapshot_before_reservation(self):
        record = self.bind(self.old)
        history = browser._control_worktree_for_repo(self.repo) / "automation/do_again"
        request = history / "requests/first-turn.json"
        browser._atomic_json(request, dict(request_id="first-turn", continuation={"goal_state": "in_progress"}))
        git = {"rev-parse": "a"*40, "branch": "main"}
        events = {
            "head": lambda: git.update({"rev-parse": "b"*40}),
            "branch": lambda: git.update(branch="other"),
            "pause": lambda: browser._atomic_json(
                request, dict(request_id="first-turn", continuation={"goal_state": "paused"})),
            "receipt": lambda: browser._atomic_json(history / "receipts/first-turn.json",
                                                     {"request_id": "first-turn", "state": "failed"}),
            "stop": lambda: browser._atomic_json(history / "cancellations/first-turn.json", {}),
        }
        with patch.object(browser.handoff, "_git", side_effect=lambda _, command, *args: git[command]):
            for event, change in events.items():
                with self.subTest(event=event), self.assertRaisesRegex(browser.BrowserError, "history changed"):
                    self.simulate_rollover(record, before_reserve=change)
                transaction = browser._read_json(browser._rollover_transaction_path(self.repo))
                self.assertEqual(transaction["state"], "failed")
                self.assertNotIn("dispatch_reserved", transaction)
                self.assertEqual(browser.project_record(self.repo), record)

    def test_pause_after_reservation_prevents_the_successor_gesture(self):
        record = self.bind(self.old)
        request = browser._control_worktree_for_repo(self.repo) / "automation/do_again/requests/pause-now.json"
        def pause(_):
            browser._atomic_json(request, dict(request_id="pause-now", continuation={"goal_state": "paused"}))
        accepted = []
        with self.assertRaises(BrowserSubmissionUncertain):
            self.simulate_rollover(record, after_reserve=pause, after_send=accepted.append)
        self.assertFalse(accepted)
        tx = browser._read_json(browser._rollover_transaction_path(self.repo))
        self.assertEqual(tx["state"], "submission_uncertain")
        self.assertIsNone(tx["successor_chat_url"])
        self.assertEqual(browser.project_record(self.repo)["chat_url"], self.old.url)
        with self.assertRaises(BrowserSubmissionUncertain):
            browser.project_route(self.repo)

    def test_pause_after_dispatch_holds_the_successor_without_replay(self):
        record = self.bind(self.old)
        request = browser._control_worktree_for_repo(self.repo) / "automation/do_again/requests/pause-now.json"

        def pause(_):
            browser._atomic_json(request, dict(request_id="pause-now", continuation={"goal_state": "paused"}))

        with self.assertRaises(BrowserSubmissionUncertain):
            self.simulate_rollover(record, after_send=pause)
        transaction = browser._read_json(browser._rollover_transaction_path(self.repo))
        self.assertEqual(transaction["state"], "submission_uncertain")
        self.assertEqual(transaction["successor_chat_url"], self.new.url)
        self.assertEqual(browser.project_record(self.repo)["chat_url"], self.old.url)
        with self.assertRaises(BrowserSubmissionUncertain):
            browser.project_route(self.repo)

    def test_oversize_history_is_withheld_before_reading_the_body(self):
        record = self.bind(self.old)
        root = browser._control_worktree_for_repo(self.repo) / "automation/do_again"
        request = root / "requests/first-turn.json"
        receipt = root / "receipts/first-turn.json"
        read = Path.open

        def check(path, *args, **kwargs):
            if path == large:
                self.fail("oversized history body was opened")
            return read(path, *args, **kwargs)

        for large in (request, receipt):
            large.parent.mkdir(parents=True)
            with large.open("wb") as stream:
                stream.truncate(CONTROL_RECORD_BYTES + 1)
            with patch.object(Path, "open", autospec=True, side_effect=check):
                if large == request:
                    result = browser._build_rollover_checkpoint(self.repo, record, token="first")
                    self.assertEqual(result["excluded_request_ids"], ["first-turn"])
                else:
                    with self.assertRaisesRegex(browser.BrowserError, "unreadable rollover receipt"):
                        browser._build_rollover_checkpoint(self.repo, record, token="second")
            if large == request:
                browser._atomic_json(request, {"request_id": "first-turn"})

    def test_rollover_and_wakes_keep_the_original_queue_identity(self):
        from do_again.service import wakes
        from do_again.core.schema import request_fingerprint
        control = browser._control_worktree_for_repo(self.repo)
        records = []

        def stamp(path):
            info = path.stat()
            return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns

        for kind in ("requests", "receipts", "cancellations"):
            folder = control / "automation/do_again" / kind
            for name in ("b", "a"):
                browser._atomic_json(folder / (name + ".json"), {})
            records.append((kind, stamp(folder)))
            records.extend((kind, path.name, stamp(path)) for path in sorted(folder.glob("*.json")))
        expected = request_fingerprint(dict(queue=records, outbox=(), delivered=(), progress=()))
        self.assertEqual(wakes.queue_revision(control, self.state), expected)
        self.assertEqual(browser.handoff.control_revision(control), request_fingerprint(records))

    def test_owned_successor_is_protected_if_binding_crashes_after_registration(self):
        record = self.bind(self.old)
        register = browser._record_owned_chat
        register(self.repo, self.old.url, created_reason="bootstrap")

        def interrupt(*args, **kwargs):
            register(*args, **kwargs)
            raise SimulatedCrash()

        with patch.object(browser, "_record_owned_chat", side_effect=interrupt), self.assertRaises(SimulatedCrash):
            self.simulate_rollover(record)
        self.assertEqual(browser.project_record(self.repo)["chat_url"], self.old.url)
        blocked = browser.queue_verified_archives(self.repo, candidate_ids=["new"], apply=True)
        self.assertEqual(blocked["queued_chat_ids"], [])
        by_id = {row["chat_id"]: row["reason"] for row in blocked["inventory"]["candidates"]}
        self.assertEqual(by_id, {"new": "unresolved_chat_transition", "old": "currently_bound"})
        stale = dict(chat_id="new", chat_url=self.new.url, project_key=record["key"], state="pending")
        browser._atomic_json(browser._archive_queue_path(self.repo), {"items": [stale]})
        with patch.object(browser, "ensure_browser_running") as start, self.assertRaises(BrowserSubmissionUncertain):
            browser.process_archive_queue(self.repo)
        start.assert_not_called()
        self.assertEqual(browser.archive_queue_status(self.repo)["items"], [stale])

    def test_settled_rollover_allows_only_predecessor_and_rechecks_before_archive_click(self):
        record = self.bind(self.old)
        browser._record_owned_chat(self.repo, self.old.url, created_reason="bootstrap")
        self.simulate_rollover(record)
        result = browser.queue_verified_archives(self.repo, candidate_ids=["old", "new"], apply=True)
        self.assertEqual(result["queued_chat_ids"], ["old"])

        def change_before_click(target, *, recheck):
            current = browser.project_record(self.repo)
            browser._atomic_json(browser._project_record_path(self.repo), dict(current, pending_handoff_token="next"))
            recheck()
            self.fail("archive click would proceed during another handoff")

        with (
            patch.object(browser, "ensure_browser_running", return_value={"port": 9224}),
            patch.object(cdp, "create_target", return_value=self.old),
            patch.object(browser, "wait_for_authenticated", return_value=(self.old, {})),
            patch.object(browser, "_archive_chat_via_ui", side_effect=change_before_click) as archive,
            patch.object(cdp, "close_target") as close,
        ):
            queue = browser.process_archive_queue(self.repo)
        archive.assert_called_once()
        close.assert_not_called()
        self.assertEqual(queue["items"][0]["state"], "archive_uncertain")

    def test_rollover_persistence_error_after_handoff_ack_preserves_uncertainty(self):
        self.assert_rollover_result_is_not_replayed("acknowledged", OSError("handoff state write failed"))

    def test_recovery_requires_a_durable_binding_after_the_replace_succeeded(self):
        record = self.bind(self.old)
        binding = browser._project_record_path(self.repo)
        transaction = browser._rollover_transaction_path(self.repo)
        sync = browser.persistence.sync_directory
        failed = []

        def interrupt(directory):
            if directory == binding.parent and browser.project_record(self.repo).get("chat_url") == self.new.url:
                failed.append(directory)
                raise OSError("interrupted binding directory sync")
            sync(directory)

        with patch.object(browser.persistence, "sync_directory", side_effect=interrupt):
            with self.assertRaises(BrowserSubmissionUncertain):
                self.simulate_rollover(record)
            published = binding.read_bytes()
            acknowledged = transaction.read_bytes()
            self.assertEqual(json.loads(acknowledged)["state"], "acknowledged")
            with self.assertRaises(BrowserSubmissionUncertain):
                browser._check_transitions(self.repo, recover=True)
            self.assertEqual(transaction.read_bytes(), acknowledged)
            self.assertEqual(failed, [binding.parent, binding.parent])
        with patch.object(browser, "send_message") as send, patch.object(cdp, "create_target") as create:
            restored, _ = browser._check_transitions(self.repo, recover=True)
            self.assertEqual(restored["chat_url"], self.new.url)
            self.assertEqual(binding.read_bytes(), published)
            settled = browser._read_json(transaction)
            self.assertEqual((settled["state"], settled["recovered_binding"]), ("bound", True))
            self.assertEqual(browser._check_transitions(self.repo)[0], restored)
            send.assert_not_called()
            create.assert_not_called()


class DeliveryFinalizationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.state = self.root / "state"
        self.receipts = [terminal(f"receipt-{name}", self.state) for name in ("a", "b")]
        self.paths = [daemon._queue_receipt(self.state, receipt) for receipt in self.receipts]
        self.surface = ReceiptSurface(self, self.repo)

    def submit(self):
        with self.assertRaises(BrowserSubmissionUncertain):
            daemon._drain_browser_outbox_locked(self.repo, self.state)

    def test_duplicate_receipt_fields_and_changed_numeric_types_stop_before_enter(self):
        queued = self.paths[0]
        terminal_path = self.state / "ledger" / queued.name
        for path in (queued, terminal_path):
            raw = path.read_bytes()
            path.write_bytes(b'{"state":"failed",' + raw[1:])
            with self.subTest(path=path.name), self.assertRaises(browser.BrowserError):
                daemon._drain_browser_outbox_locked(self.repo, self.state)
            path.write_bytes(raw)
        receipt = dict(self.receipts[0], result={"returncode": 0})
        alias = dict(receipt, result={"returncode": False})
        ledger = json.loads(terminal_path.read_bytes())
        daemon.atomic_json(queued, receipt)
        daemon.atomic_json(terminal_path, dict(ledger, receipt=alias))
        with self.assertRaisesRegex(BrowserSubmissionUncertain, "terminal ledger"):
            daemon._drain_browser_outbox_locked(self.repo, self.state)
        daemon.atomic_json(terminal_path, dict(ledger, receipt=receipt))
        daemon.atomic_json(queued, alias)
        with self.assertRaisesRegex(BrowserSubmissionUncertain, "contents changed"):
            daemon._pre_dispatch(self.state, [queued], [receipt], lambda: self.fail("reserved altered receipt"))
        self.surface.enter.assert_not_called()
        self.assertFalse(daemon._uncertain_delivery_path(self.state).exists())

    def test_ambiguous_reservation_or_confirmation_store_never_clears_the_queue(self):
        self.submit()
        journal = daemon._uncertain_delivery_path(self.state)
        original = journal.read_bytes()
        journal.write_bytes(b'{"request_ids":[],' + original[1:])
        with self.assertRaises(browser.BrowserError):
            daemon._drain_browser_outbox_locked(self.repo, self.state)
        journal.write_bytes(original)
        history = self.state / "browser_deliveries.json"
        history.write_bytes(b'{"schema_version":1,"receipts":{"x":"unknown"},"receipts":{}}')
        with self.assertRaises(browser.BrowserError):
            daemon._drain_browser_outbox_locked(self.repo, self.state)
        self.assertEqual(journal.read_bytes(), original)
        self.assertTrue(all(p.exists() for p in self.paths))
        self.surface.enter.assert_called_once()

    def test_confirmed_history_budget_failure_keeps_original_and_recovers_without_replay(self):
        self.submit()
        history = self.state / "browser_deliveries.json"
        daemon.atomic_json(history, {"schema_version": 1, "receipts": {}, "confirmations": {}})
        original = history.read_bytes()
        with patch.object(daemon, "DELIVERY_HISTORY_BYTES", len(original)), self.assertRaisesRegex(
                daemon.OperatorError, "byte limit"):
            daemon._drain_browser_outbox_locked(self.repo, self.state)
        self.assertEqual(history.read_bytes(), original)
        self.assertTrue(daemon._uncertain_delivery_path(self.state).is_file())
        self.assertTrue(all(p.is_file() for p in self.paths))
        self.assertEqual(daemon._drain_browser_outbox_locked(self.repo, self.state), 2)
        self.surface.enter.assert_called_once()

    def crash_during_cleanup(self):
        unlink = Path.unlink
        failed_path = self.paths[1]

        def fail_second(path, *args, **kwargs):
            if path == failed_path:
                raise SimulatedCrash()
            return unlink(path, *args, **kwargs)

        return patch.object(Path, "unlink", fail_second)

    def test_confirmed_batch_survives_partial_cleanup_without_resend(self):
        self.submit()
        with self.crash_during_cleanup():
            with self.assertRaises(SimulatedCrash):
                daemon._drain_browser_outbox_locked(self.repo, self.state)
        self.assertFalse(self.paths[0].exists())
        self.assertTrue(self.paths[1].exists())
        self.surface.notify.assert_called_once()
        with (
            patch.object(browser, "running_port") as ensure,
            patch.object(daemon, "notify_receipts") as resend,
        ):
            self.assertEqual(daemon._drain_browser_outbox_locked(self.repo, self.state), 2)
        ensure.assert_not_called()
        resend.assert_not_called()
        self.assertEqual(daemon._pending_outbox(self.state), [])
        for receipt in self.receipts:
            self.assertIsNone(daemon._queue_receipt(self.state, receipt, repo=self.repo))

    def test_an_old_fingerprint_cannot_complete_a_legacy_uncertain_journal(self):
        self.persist_uncertainty()
        old = daemon._read_uncertain_delivery(self.state)
        daemon.atomic_json(self.state / "browser_deliveries.json", {
            "schema_version": 1, "receipts": old["receipt_fingerprints"]
        })
        with self.assertRaises(BrowserSubmissionUncertain):
            daemon._drain_browser_outbox_locked(self.repo, self.state)
        self.assertEqual(daemon._read_uncertain_delivery(self.state), old)
        self.assertTrue(all(path.is_file() for path in self.paths))
        self.surface.enter.assert_not_called()
        daemon._uncertain_delivery_path(self.state).unlink()
        with self.assertRaises(BrowserSubmissionUncertain):
            daemon._drain_browser_outbox_locked(self.repo, self.state)
        self.assertTrue(all(path.is_file() for path in self.paths))
        self.surface.enter.assert_not_called()

    def test_interrupted_cleanup_revalidates_the_exact_reply_and_context(self):
        self.submit()
        with self.crash_during_cleanup(), self.assertRaises(SimulatedCrash):
            daemon._drain_browser_outbox_locked(self.repo, self.state)
        ledger = self.state / "browser_deliveries.json"
        saved = json.loads(ledger.read_bytes())
        for change in ({"journal_sha256": "a"*64}, {"reply_sha256": "a"*64},
                       {"turns_sha256": ""}, {"turns_sha256": "c"*64}, {"accepted_user_turns": 1}, {"receipts": {}}):
            changed = json.loads(json.dumps(saved))
            entry, = changed["confirmations"].values()
            entry.update(change)
            daemon.atomic_json(ledger, changed)
            with self.assertRaises(BrowserSubmissionUncertain):
                daemon._drain_browser_outbox_locked(self.repo, self.state)
            self.assertTrue(self.paths[1].is_file())
        daemon.atomic_json(ledger, saved)
        with patch.dict(self.surface.record, control_branch="other"), self.assertRaises(BrowserSubmissionUncertain):
            daemon._drain_browser_outbox_locked(self.repo, self.state)
        self.assertTrue(self.paths[1].exists())
        self.assertEqual(daemon._drain_browser_outbox_locked(self.repo, self.state), 2)
        self.surface.enter.assert_called_once()

    def test_delivery_record_failure_retains_entire_batch_and_uncertainty(self):
        self.submit()
        write = daemon.atomic_json

        def fail_delivery(path, value, **options):
            if path == self.state / "browser_deliveries.json":
                raise OSError("delivery record write failed")
            return write(path, value, **options)

        with patch.object(daemon, "atomic_json", side_effect=fail_delivery):
            with self.assertRaisesRegex(OSError, "delivery record"):
                daemon._drain_browser_outbox_locked(self.repo, self.state)
        self.assertTrue(all(path.exists() for path in self.paths))
        self.assertTrue(daemon._uncertain_delivery_path(self.state).exists())
        self.assertEqual(daemon._delivered_receipts(self.state), {})
        daemon._drain_browser_outbox_locked(self.repo, self.state)
        self.assertEqual(daemon._pending_outbox(self.state), [])
        self.surface.enter.assert_called_once()

    def test_delivered_identity_rejects_changed_receipt_content(self):
        with self.assertRaises(BrowserSubmissionUncertain):
            daemon._acknowledge_uncertain_batch(self.state, self.paths, repo=self.repo)
        self.submit()
        daemon._drain_browser_outbox_locked(self.repo, self.state)
        changed = dict(self.receipts[0], state="failed")
        with self.assertRaisesRegex(browser.BrowserError, "delivered content"):
            daemon._queue_receipt(self.state, changed)
        self.assertEqual(daemon._pending_outbox(self.state), [])

    def persist_uncertainty(self):
        daemon.atomic_json(daemon._uncertain_delivery_path(self.state), {
            "schema_version": 1,
            "request_ids": [receipt["request_id"] for receipt in self.receipts],
            "receipt_fingerprints": {
                receipt["request_id"]: daemon._receipt_fingerprint(receipt) for receipt in self.receipts
            },
            "batch_marker": "DO_AGAIN_RECEIPTS_READY request_ids=receipt-a,receipt-b",
            "chat_url": "https://chatgpt.com/c/bound",
            "state": "dispatching",
        })


if __name__ == "__main__":
    unittest.main()

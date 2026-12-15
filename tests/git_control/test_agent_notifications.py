from __future__ import annotations

import copy
import hashlib
import json
import subprocess
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import Mock, patch

from do_again.core.agent import Agent
from do_again.core.control import LEDGER_RECORD_BYTES, read_record_bytes
from do_again.core.schema import OperatorError, atomic_json, request_fingerprint, utc_now
from do_again.service import daemon
from receipt_fixture import ReceiptSurface

from . import completed_status


def git(path: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(path), *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


class AgentNotificationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.control = self.root / "control"
        self.control.mkdir()
        self.state = self.root / "state"
        self.policy = self.root / "policy.json"
        atomic_json(self.policy, {"schema_version": 1, "max_request_ttl_seconds": 3600})
        git(self.control, "init", "-b", "operator-control")
        git(self.control, "config", "user.name", "Fixture")
        git(self.control, "config", "user.email", "fixture@example.invalid")
        self.remote = self.root / "remote.git"
        subprocess.run(
            ["git", "init", "--bare", str(self.remote)],
            check=True,
            capture_output=True,
            text=True,
        )
        git(self.control, "remote", "add", "origin", str(self.remote))
        now = utc_now()
        self.request = {
            "schema_version": 1,
            "request_id": "notification-request-0001",
            "operation": "status",
            "issued_at_utc": now.isoformat(),
            "expires_at_utc": (now + timedelta(minutes=20)).isoformat(),
            "args": {},
            "expected": {},
            "limits": {},
            "continuation": {
                "goal_id": "notification-goal-0001",
                "goal_state": "in_progress",
                "acknowledged_receipts": [],
            },
        }
        self.path = self.publish_request(self.request)
        self.executor = Mock()
        self.executor.execute.side_effect = completed_status
        self.queue_writes = 0
        self.callback = Mock(side_effect=self.enqueue)
        self.agent = self.new_agent()

    def new_agent(self) -> Agent:
        return Agent(
            repo=self.repo,
            control_worktree=self.control,
            branch="operator-control",
            policy_path=self.policy,
            state_dir=self.state,
            receipt_callback=self.callback,
            executor=self.executor,
        )

    def publish_request(self, request: dict) -> Path:
        path = self.control / "automation/do_again/requests" / f"{request['request_id']}.json"
        atomic_json(path, request)
        git(self.control, "add", str(path.relative_to(self.control)))
        git(self.control, "commit", "-m", f"request {request['request_id']}")
        git(self.control, "push", "origin", "operator-control")
        return path

    def remote_receipt(self, request_id: str) -> dict:
        value = subprocess.run(
            [
                "git",
                f"--git-dir={self.remote}",
                "show",
                f"operator-control:automation/do_again/receipts/{request_id}.json",
            ],
            check=True,
            capture_output=True,
            text=True,
        ).stdout
        return json.loads(value)

    def enqueue(self, receipt: dict) -> None:
        self.assertEqual(self.remote_receipt(receipt["request_id"]), receipt)
        ledger = self.read_ledger(receipt["request_id"])
        self.assertEqual(ledger["receipt_notification"]["state"], "pending")
        path = self.state / "notification_queue" / f"{receipt['request_id']}.json"
        if path.exists():
            self.assertEqual(json.loads(path.read_text()), receipt)
            return
        atomic_json(path, receipt)
        self.queue_writes += 1

    def read_ledger(self, request_id: str | None = None) -> dict:
        request_id = request_id or self.request["request_id"]
        return json.loads((self.state / "ledger" / f"{request_id}.json").read_text())

    def terminal_receipt(self, *, request: dict | None = None, legacy: bool = False) -> dict:
        request = request or self.request
        receipt = self.agent.make_receipt(
            request=request,
            state="succeeded",
            started_at=request["issued_at_utc"],
            result={"result": {"returncode": 0}},
        )
        ledger = {
            "state": "terminal",
            "request_fingerprint": request_fingerprint(request),
            "receipt": receipt,
        }
        if legacy:
            atomic_json(self.agent.ledger_path(request["request_id"]), ledger)
        else:
            self.agent.write_ledger(request["request_id"], ledger)
        return receipt

    def record_progress(self, request: dict | None = None) -> None:
        request = request or self.request
        self.agent.record_operator_progress(
            request,
            request_id=request["request_id"],
            fingerprint=request_fingerprint(request),
        )

    def continuation(self):
        progress = dict(acknowledged_receipts=[self.request["request_id"]], goal_state="completed",
                        goal_id="notification-goal-0001", summary="done")
        request = dict(self.request, request_id="notification-request-0002", continuation=progress)
        self.publish_request(request)
        return request

    def test_progress_requires_durable_acknowledged_receipts(self):
        prior = self.terminal_receipt()
        request = self.continuation()
        relative = self.agent.receipt_relative(prior["request_id"])
        with (self.control / ".git/info/exclude").open("a") as rules:
            rules.write("\n/" + relative.as_posix() + "\n")
        atomic_json(self.control / relative, prior)
        self.assertEqual(git(self.control, "status", "--porcelain"), "")
        with self.assertRaisesRegex(OperatorError, "terminal receipt"):
            self.record_progress(request)
        atomic_json(self.control / relative, dict(prior, request_fingerprint="a"*64))
        git(self.control, "add", "-f", relative.as_posix())
        git(self.control, "commit", "-qm", "receipt for the wrong input")
        git(self.control, "push", "origin", "operator-control")
        with self.assertRaisesRegex(OperatorError, "terminal receipt"):
            self.record_progress(request)
        self.assertFalse((self.state / "operator_progress.json").exists())

    def test_progress_is_durable_and_receipt_echoes_semantics(self):
        self.agent.publish_receipt(self.terminal_receipt())
        request = self.continuation()
        self.record_progress(request)
        progress = json.loads((self.state / "operator_progress.json").read_text())
        self.assertEqual({k: progress[k] for k in request["continuation"]}, request["continuation"])
        receipt = self.agent.make_receipt(request=request, state="succeeded", started_at=request["issued_at_utc"])
        self.assertEqual(receipt["operator_progress"], request["continuation"])

    def test_execution_notifies_only_after_publication_and_marks_acceptance(self):
        self.assertEqual(self.agent.run(once=True), 0)
        self.executor.execute.assert_called_once_with(self.request)
        self.callback.assert_called_once()
        self.assertEqual(self.read_ledger()["receipt_notification"]["state"], "accepted")
        self.assertEqual(self.queue_writes, 1)
        self.assertEqual(self.new_agent().run(once=True), 0)
        self.callback.assert_called_once()
        self.executor.execute.assert_called_once()

    def test_terminal_recovery_publishes_and_notifies_without_execution(self):
        receipt = self.terminal_receipt()
        self.assertEqual(self.new_agent().run(once=True), 0)
        self.assertEqual(self.remote_receipt(self.request["request_id"]), receipt)
        reader = self.new_agent()
        with patch.object(reader, "local_ledger", wraps=reader.local_ledger) as reads:
            reader.recover_receipt_notification(self.request, receipt)
            reads.assert_called_once_with(self.request["request_id"])
        self.callback.assert_called_once_with(receipt)
        self.executor.execute.assert_not_called()
        self.assertEqual(self.read_ledger()["receipt_notification"]["state"], "accepted")

    def test_malformed_request_reports_one_bounded_observation_across_restart(self):
        data = b'{"private-fixture":"first","private-fixture":"second"}'
        self.path.write_bytes(data)
        git(self.control, "add", str(self.path.relative_to(self.control)))
        git(self.control, "commit", "-qm", "synthetic malformed request")
        git(self.control, "push", "origin", "operator-control")
        self.assertIn(self.path.resolve(), self.agent.request_paths())
        with patch("do_again.core.agent.read_record_bytes", wraps=read_record_bytes) as read:
            self.assertTrue(self.agent.process_path(self.path.resolve()))
        self.assertEqual(sum(c.args[0] == self.path.resolve() for c in read.call_args_list), 1)
        relative = self.agent.invalid_relative(self.path.resolve()).as_posix()
        published = git(self.remote, "show", f"operator-control:{relative}")
        self.assertNotIn("private-fixture", published)
        report = json.loads(published)
        self.assertEqual(report["request_file"], self.path.name)
        self.assertEqual(report["sha256"], hashlib.sha256(data).hexdigest())
        self.assertEqual(report["size_bytes"], len(data))
        self.assertEqual(report["state"], "invalid_request")
        before = git(self.remote, "rev-parse", "operator-control")
        self.assertFalse(self.new_agent().process_path(self.path.resolve()))
        self.assertEqual(git(self.remote, "rev-parse", "operator-control"), before)
        self.assertEqual(self.path.read_bytes(), data)
        self.executor.execute.assert_not_called()

    def test_invalid_request_diagnostics_never_echo_errors_or_unsafe_filenames(self):
        path = self.agent.requests_dir / "private-fixture name.json"
        path.write_bytes(b'{"value":"private-fixture"}')
        with patch.object(self.agent, "publish_json") as publish:
            self.assertTrue(self.agent.process_path(path))
            self.assertTrue(self.agent.publish_invalid_request(path, ValueError("private-fixture")))
            self.assertTrue(self.agent.publish_invalid_request(path, "private-fixture"))
        self.assertNotIn("private-fixture", str(publish.call_args_list))
        self.assertTrue(all(c.args[1]["size_bytes"] == path.stat().st_size for c in publish.call_args_list))
        self.executor.execute.assert_not_called()

    def test_blocked_timestamp_diagnostics_preserve_reason_without_the_input(self):
        for index, (stamp, reason) in enumerate((
                ("private-fixture", "invalid UTC timestamp"),
                ("0001-01-01T00:00:00+01:00", "invalid UTC timestamp"),
                ("2023-06-07T12:34:56", "timestamp must be timezone-aware"))):
            with self.subTest(reason=reason):
                rid = f"invalid-time-{index}"
                path = self.agent.requests_dir / f"{rid}.json"
                atomic_json(path, dict(self.request, request_id=rid, issued_at_utc=stamp))
                with (
                    patch.object(self.agent, "acquire_remote_claim", return_value=True),
                    patch.object(self.agent, "publish_receipt") as publish,
                    patch.object(self.agent, "notify_receipt"),
                    patch.object(self.agent, "publish_status"),
                ):
                    self.assertTrue(self.agent.process_path(path))
                receipt = publish.call_args.args[0]
                self.assertEqual(receipt["state"], "blocked")
                self.assertEqual(receipt["error"], "OperatorError: " + reason)
                self.assertNotIn(stamp, json.dumps(receipt))
        self.executor.execute.assert_not_called()

    def test_oversized_result_keeps_the_started_record_and_cannot_reexecute(self):
        self.executor.execute.side_effect = None
        self.executor.execute.return_value = {"result": {"output": "x" * LEDGER_RECORD_BYTES}}
        rid = self.request["request_id"]
        with self.assertRaisesRegex(OperatorError, "byte limit"):
            self.agent.process_path(self.path)
        self.assertEqual(self.agent.local_ledger(rid)["state"], "started")
        self.callback.assert_not_called()
        self.assertTrue(self.new_agent().process_path(self.path))
        self.assertEqual(self.remote_receipt(rid)["state"], "blocked_ambiguous_replay")
        self.executor.execute.assert_called_once()

    def test_malformed_or_oversized_local_evidence_cannot_be_treated_as_absent(self):
        path = self.agent.ledger_path(self.request["request_id"])
        path.parent.mkdir(parents=True, exist_ok=True)
        for raw in (b"{}", b"[]", b'{"state":"terminal"}', b'{"state":"unknown"}',
                    b'{"state":"started","extra":NaN}', b"{}" + b" " * (LEDGER_RECORD_BYTES - 1)):
            path.write_bytes(raw)
            with patch.object(self.agent, "acquire_remote_claim") as claim, self.assertRaises(OperatorError):
                self.agent.process_path(self.path)
            claim.assert_not_called()
            self.assertEqual(path.read_bytes(), raw)
        self.executor.execute.assert_not_called()

    def test_callback_cannot_start_if_its_acceptance_would_overflow_the_ledger(self):
        receipt = self.terminal_receipt()
        rid = receipt["request_id"]
        self.agent.publish_receipt(receipt)
        path = self.agent.ledger_path(rid)
        pending = dict(self.read_ledger(), details="")
        atomic_json(path, pending)
        pending["details"] = "x" * (LEDGER_RECORD_BYTES - path.stat().st_size)
        self.agent.write_ledger(rid, pending)
        self.assertEqual(path.stat().st_size, LEDGER_RECORD_BYTES)
        self.assertEqual(daemon._terminal_receipt(self.state, rid), receipt)
        with self.assertRaisesRegex(OperatorError, "byte limit"):
            self.agent.notify_receipt(receipt)
        self.callback.assert_not_called()
        self.assertEqual(self.agent.local_ledger(rid), pending)
        with path.open("ab") as stream:
            stream.write(b" ")
        with self.assertRaises(OperatorError):
            self.agent.local_ledger(rid)
        with self.assertRaises(daemon.BrowserError):
            daemon._terminal_receipt(self.state, rid)

    def test_failed_push_keeps_notification_pending_until_restart_sync(self):
        receipt = self.terminal_receipt()
        original_git = self.agent.git

        def fail_push(*args, **kwargs):
            if args[0] == "push":
                return subprocess.CompletedProcess(args, 1, "", "simulated rejection")
            return original_git(*args, **kwargs)

        with patch.object(self.agent, "git", side_effect=fail_push) as calls:
            with self.assertRaisesRegex(OperatorError, "uncertain"):
                self.agent.process_path(self.path)
        self.assertEqual(sum(c.args[0] == "push" for c in calls.call_args_list), 1)
        self.callback.assert_not_called()
        self.assertEqual(self.read_ledger()["receipt_notification"]["state"], "pending")
        self.assertEqual(self.read_ledger()["receipt"], receipt)
        self.assertFalse((self.control / self.agent.receipt_relative(self.request["request_id"])).exists())
        self.assertEqual(git(self.control, "status", "--porcelain"), "")
        with self.assertRaises(subprocess.CalledProcessError):
            self.remote_receipt(self.request["request_id"])
        self.assertEqual(self.new_agent().run(once=True), 0)
        self.callback.assert_called_once_with(receipt)
        self.executor.execute.assert_not_called()
        self.assertEqual(self.read_ledger()["receipt_notification"]["state"], "accepted")

    def test_old_unpushed_receipt_commit_recovers_only_with_exact_terminal_ledger(self):
        receipt = self.terminal_receipt()
        rid = receipt["request_id"]
        path = self.agent.receipt_relative(rid)
        atomic_json(self.control / path, receipt)
        git(self.control, "add", path.as_posix())
        git(self.control, "commit", "-qm", f"Do Again receipt {rid}: succeeded")
        saved = self.read_ledger()
        intended = git(self.control, "rev-parse", "HEAD")
        atomic_json(self.agent.ledger_path(rid), dict(saved, receipt=dict(receipt, state="failed")))
        with patch("sys.stderr"):
            self.assertEqual(self.new_agent().run(once=True), 1)
        self.assertNotEqual(git(self.remote, "rev-parse", "operator-control"), intended)
        self.callback.assert_not_called()
        atomic_json(self.agent.ledger_path(rid), saved)
        self.assertEqual(self.new_agent().run(once=True), 0)
        self.assertEqual(git(self.remote, "rev-parse", "operator-control"), intended)
        self.callback.assert_called_once_with(receipt)
        self.executor.execute.assert_not_called()

    def test_rewound_receipt_with_accepted_or_uncertain_notification_is_not_restored(self):
        receipt = self.terminal_receipt()
        rid = receipt["request_id"]
        ref = "refs/heads/operator-control"
        base = git(self.remote, "rev-parse", ref)
        self.agent.publish_receipt(receipt)
        self.agent.notify_receipt(receipt)
        accepted = self.read_ledger()
        tip = git(self.remote, "rev-parse", ref)
        git(self.remote, "update-ref", ref, base, tip)
        marker = accepted["receipt_notification"]
        for notice in (marker, dict(marker, state="uncertain"), dict(marker, state="pending"),
                       dict(state="pending", request_fingerprint="e" * 64), None):
            with self.subTest(notification=notice), patch.object(self.agent, "git", wraps=self.agent.git) as calls:
                atomic_json(self.agent.ledger_path(rid), dict(accepted, receipt_notification=notice))
                with self.assertRaisesRegex(OperatorError, "local-only"):
                    self.agent._sync_control(fast_forward_only=True, recover_receipt=True)
                self.assertFalse(any(c.args[0] == "push" for c in calls.call_args_list))
                self.assertEqual(git(self.remote, "rev-parse", ref), base)
                self.assertEqual(git(self.control, "rev-parse", "HEAD"), tip)

        atomic_json(self.agent.ledger_path(rid), accepted)
        git(self.control, "rm", self.agent.receipt_relative(rid).as_posix())
        git(self.control, "commit", "-qm", "remove synthetic receipt")
        git(self.control, "push", "origin", "operator-control")
        removed = git(self.remote, "rev-parse", ref)
        with self.assertRaisesRegex(OperatorError, "reconciliation"):
            self.agent.process_path(self.path)
        self.assertEqual(git(self.remote, "rev-parse", ref), removed)
        self.callback.assert_called_once_with(receipt)
        self.executor.execute.assert_not_called()

    def test_lost_receipt_response_and_later_remote_commit_recover_the_exact_receipt_once(self):
        receipt = self.terminal_receipt()
        run = self.agent.git

        def advance(*args, **kwargs):
            result = run(*args, **kwargs)
            if args[0] == "push":
                self.assertEqual(result.returncode, 0)
                tip = git(self.remote, "rev-parse", "operator-control")
                tree = git(self.control, "rev-parse", tip + "^{tree}")
                after = git(self.control, "commit-tree", tree, "-p", tip, "-m", "other progress")
                git(self.control, "push", "origin", after + ":refs/heads/operator-control")
                raise subprocess.TimeoutExpired("git push", 90)
            return result

        with patch.object(self.agent, "git", side_effect=advance) as calls:
            self.assertTrue(self.agent.process_path(self.path))
        self.assertEqual(sum(c.args[0] == "push" for c in calls.call_args_list), 1)
        self.assertFalse(self.new_agent().process_path(self.path))
        self.callback.assert_called_once_with(receipt)
        self.executor.execute.assert_not_called()

    def test_recovery_cannot_overwrite_or_notify_a_different_terminal_receipt(self):
        receipt = self.terminal_receipt()
        different = dict(receipt, state="failed")
        self.agent.publish_receipt(different)
        with self.assertRaisesRegex(OperatorError, "different terminal"):
            self.agent.publish_receipt(receipt)
        with self.assertRaisesRegex(OperatorError, "original published"):
            self.agent.notify_receipt(receipt)
        self.assertEqual(self.remote_receipt(receipt["request_id"]), different)
        self.assertEqual(self.read_ledger()["receipt_notification"]["state"], "pending")
        self.callback.assert_not_called()

    def test_remote_request_change_after_execution_blocks_stale_receipt(self):
        receipt = self.terminal_receipt()
        self.publish_request(dict(self.request, args={"changed": True}))
        with self.assertRaisesRegex(OperatorError, "committed request"):
            self.agent.publish_receipt(receipt)
        with self.assertRaises(subprocess.CalledProcessError):
            self.remote_receipt(receipt["request_id"])
        self.assertEqual(self.read_ledger()["receipt"], receipt)
        self.callback.assert_not_called()

    def test_failed_callback_retries_published_receipt_without_execution(self):
        self.callback.side_effect = OSError("queue unavailable")
        self.assertEqual(self.agent.run(once=True), 0)
        self.assertEqual(self.read_ledger()["receipt_notification"]["state"], "pending")
        self.assertIn(
            "queue unavailable",
            json.loads((self.state / "receipt_callback_error.json").read_text())["error"],
        )
        self.callback.side_effect = self.enqueue
        self.assertEqual(self.new_agent().run(once=True), 0)
        self.assertEqual(self.callback.call_count, 2)
        self.assertEqual(self.queue_writes, 1)
        self.executor.execute.assert_called_once()
        self.assertEqual(self.read_ledger()["receipt_notification"]["state"], "accepted")

    def test_crash_after_enqueue_before_acceptance_keeps_one_queue_entry(self):
        original_write = self.agent.write_ledger

        def crash_on_acceptance(request_id, value):
            if value.get("receipt_notification", {}).get("state") == "accepted":
                raise SystemExit("crash before acceptance")
            original_write(request_id, value)

        with patch.object(self.agent, "write_ledger", side_effect=crash_on_acceptance):
            with self.assertRaisesRegex(SystemExit, "crash before acceptance"):
                self.agent.run(once=True)
        self.assertEqual(self.queue_writes, 1)
        self.assertEqual(self.read_ledger()["receipt_notification"]["state"], "pending")
        self.assertEqual(self.new_agent().run(once=True), 0)
        self.assertEqual(self.queue_writes, 1)
        self.assertEqual(self.callback.call_count, 2)
        self.executor.execute.assert_called_once()
        self.assertEqual(self.read_ledger()["receipt_notification"]["state"], "accepted")

    def test_legacy_delivery_fingerprint_cannot_complete_an_unconfirmed_callback_or_renew_wake(self):
        from do_again.service.wakes import queue_revision
        receipt = self.terminal_receipt()
        self.agent.publish_receipt(receipt)
        rid = receipt["request_id"]
        legacy = self.state / "browser_deliveries.json"
        atomic_json(legacy, dict(schema_version=1, receipts={rid: request_fingerprint(receipt)}))
        self.callback.side_effect = lambda row: daemon._queue_receipt(self.state, row, repo=self.repo)
        self.assertIsNotNone(queue_revision(self.control, self.state))
        for attempt in range(2):
            self.new_agent().recover_receipt_notification(self.request, receipt)
            self.assertEqual(self.read_ledger()["receipt_notification"]["state"], "pending")
            self.assertIsNone(queue_revision(self.control, self.state))
            self.assertEqual(daemon._pending_outbox(self.state), [])
            self.assertTrue((self.state / "browser_delivery_holds" / (rid + ".json")).is_file())
            if attempt == 0:
                legacy.unlink()
        self.executor.execute.assert_not_called()

    def test_crash_after_browser_delivery_before_agent_acceptance_never_requeues(self):
        queued_paths = []
        original_write = self.agent.write_ledger

        def deliver(receipt):
            self.assertEqual(self.remote_receipt(receipt["request_id"]), receipt)
            self.assertEqual(self.read_ledger()["receipt_notification"]["state"], "pending")
            path = daemon._queue_receipt(self.state, receipt, repo=self.repo)
            queued_paths.append(path)
            if path is not None:
                with self.assertRaises(daemon.BrowserSubmissionUncertain):
                    daemon._drain_browser_outbox_locked(self.repo, self.state)
                self.assertEqual(daemon._drain_browser_outbox_locked(self.repo, self.state), 1)

        def crash_on_acceptance(request_id, value):
            if value.get("receipt_notification", {}).get("state") == "accepted":
                raise SystemExit("crash after browser delivery")
            original_write(request_id, value)

        self.callback.side_effect = deliver
        surface = ReceiptSurface(self, self.repo)
        with self.subTest("failure after receipt confirmation"):
            with patch.object(self.agent, "write_ledger", side_effect=crash_on_acceptance):
                with self.assertRaisesRegex(SystemExit, "crash after browser delivery"):
                    self.agent.run(once=True)
            self.assertEqual(self.read_ledger()["receipt_notification"]["state"], "pending")
            self.assertEqual(daemon._pending_outbox(self.state), [])
            receipt = self.remote_receipt(self.request["request_id"])
            self.assertEqual(
                daemon._delivered_receipts(self.state)[self.request["request_id"]],
                daemon._receipt_fingerprint(receipt),
            )
            self.assertEqual(self.new_agent().run(once=True), 0)
            surface.notify.assert_called_once()
        self.assertEqual(len(queued_paths), 2)
        self.assertIsInstance(queued_paths[0], Path)
        self.assertIsNone(queued_paths[1])
        self.assertFalse(queued_paths[0].exists())
        self.assertEqual(daemon._pending_outbox(self.state), [])
        self.assertEqual(self.callback.call_count, 2)
        self.executor.execute.assert_called_once_with(self.request)
        self.assertEqual(self.read_ledger()["receipt_notification"]["state"], "accepted")

    def test_receipt_found_after_request_lock_recovers_pending_notification(self):
        receipt = self.terminal_receipt()
        self.agent.publish_receipt(receipt)
        self.agent.sync()
        with patch.object(self.agent, "receipt_payload", side_effect=[None, receipt]):
            self.assertFalse(self.agent.process_path(self.path))
        self.callback.assert_called_once_with(receipt)
        self.executor.execute.assert_not_called()
        self.assertFalse(self.agent.request_lock_path(self.request["request_id"]).exists())
        self.assertEqual(self.read_ledger()["receipt_notification"]["state"], "accepted")

    def test_changed_request_does_not_notify_existing_receipt(self):
        receipt = self.terminal_receipt()
        self.agent.publish_receipt(receipt)
        changed = copy.deepcopy(self.request)
        changed["args"] = {"changed": True}
        self.publish_request(changed)
        self.assertEqual(self.new_agent().run(once=True), 0)
        self.callback.assert_not_called()
        self.executor.execute.assert_not_called()
        self.assertEqual(self.remote_receipt(self.request["request_id"]), receipt)
        self.assertEqual(self.read_ledger()["receipt_notification"]["state"], "pending")
        self.assertEqual(len(list(self.agent.conflicts_dir.rglob("*.json"))), 1)

    def test_mismatched_ledger_and_notification_identities_do_not_notify(self):
        receipt = self.terminal_receipt()
        self.agent.publish_receipt(receipt)
        original = self.read_ledger()
        variants = []
        for field, value in (("request_fingerprint", "f" * 64), ("state", "started")):
            ledger = copy.deepcopy(original)
            ledger[field] = value
            variants.append(ledger)
        for field, value in (("request_id", "different-request-0001"), ("state", "failed")):
            ledger = copy.deepcopy(original)
            ledger["receipt"][field] = value
            variants.append(ledger)
        ledger = copy.deepcopy(original)
        ledger["receipt_notification"]["request_fingerprint"] = "e" * 64
        variants.append(ledger)
        mixed = dict(original["receipt_notification"], accepted_at_utc=utc_now().isoformat())
        variants.append(dict(original, receipt_notification=mixed))
        for index, ledger in enumerate(variants):
            with self.subTest(variant=index):
                atomic_json(self.agent.ledger_path(self.request["request_id"]), ledger)
                self.assertEqual(self.new_agent().run(once=True), 0)
        self.callback.assert_not_called()
        self.executor.execute.assert_not_called()
        self.assertFalse((self.state / "receipt_notification_recovery.json").exists())

    def test_legacy_current_receipt_records_one_bounded_report_without_replay(self):
        receipt = self.terminal_receipt(legacy=True)
        self.agent.publish_receipt(receipt)
        self.record_progress()
        self.assertEqual(self.new_agent().run(once=True), 0)
        report_path = self.state / "receipt_notification_recovery.json"
        report = json.loads(report_path.read_text())
        self.assertEqual(report["state"], "blocked_legacy_delivery_unknown")
        self.assertEqual(report["request_id"], self.request["request_id"])
        before = report_path.stat().st_mtime_ns
        self.assertEqual(self.new_agent().run(once=True), 0)
        self.assertEqual(report_path.stat().st_mtime_ns, before)
        self.callback.assert_not_called()
        self.executor.execute.assert_not_called()
        self.assertNotIn("receipt_notification", self.read_ledger())

    def test_legacy_history_and_later_acknowledgment_do_not_trigger_recovery(self):
        receipt = self.terminal_receipt(legacy=True)
        self.agent.publish_receipt(receipt)
        later = copy.deepcopy(self.request)
        later["request_id"] = "notification-request-0002"
        later["continuation"]["acknowledged_receipts"] = [self.request["request_id"]]
        self.publish_request(later)
        later_receipt = self.terminal_receipt(request=later)
        self.agent.publish_receipt(later_receipt)
        self.agent.notify_receipt(later_receipt)
        self.record_progress(later)
        self.callback.reset_mock()
        self.assertEqual(self.new_agent().run(once=True), 0)
        self.callback.assert_not_called()
        self.executor.execute.assert_not_called()
        self.assertFalse((self.state / "receipt_notification_recovery.json").exists())
        self.assertNotIn("receipt_notification", self.read_ledger())

    def test_legacy_receipt_for_paused_goal_does_not_trigger_recovery(self):
        self.request["continuation"]["goal_state"] = "paused"
        self.publish_request(self.request)
        receipt = self.terminal_receipt(legacy=True)
        self.agent.publish_receipt(receipt)
        self.record_progress()
        self.assertEqual(self.new_agent().run(once=True), 0)
        self.callback.assert_not_called()
        self.executor.execute.assert_not_called()
        self.assertFalse((self.state / "receipt_notification_recovery.json").exists())

    def test_unpublished_legacy_terminal_receipt_is_enqueued_after_publication(self):
        receipt = self.terminal_receipt(legacy=True)
        self.assertEqual(self.new_agent().run(once=True), 0)
        self.callback.assert_called_once_with(receipt)
        self.executor.execute.assert_not_called()
        self.assertEqual(self.read_ledger()["receipt_notification"]["state"], "accepted")
        self.assertFalse((self.state / "receipt_notification_recovery.json").exists())


if __name__ == "__main__":
    unittest.main()

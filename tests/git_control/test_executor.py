from __future__ import annotations

import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from unittest.mock import Mock, patch

from do_again.core.agent import Agent
from do_again.core.schema import OperatorError, atomic_json, request_fingerprint, utc_now, validate_request

from . import completed_status


class ExecutorTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        self.policy = root / "policy.json"
        atomic_json(self.policy, {"schema_version": 1})
        self.layout = dict(repo=root, control_worktree=root / "control", policy_path=self.policy,
                           state_dir=root / "state", branch="operator-control")
        self.agent = self.new_agent()
        now = utc_now()
        self.request = dict(schema_version=1, request_id="request-12345678", operation="status",
                            issued_at_utc=now.isoformat(), expires_at_utc=(now + timedelta(minutes=5)).isoformat())
        self.path = self.agent.requests_dir / "request-12345678.json"
        self.fingerprint = request_fingerprint(self.request)

    def new_agent(self):
        agent = Agent(**self.layout, executor=Mock())
        agent.publish_receipt = Mock()
        agent.publish_status = Mock()
        agent.acquire_remote_claim = Mock(return_value=True)
        agent.publish_conflict = Mock(return_value=True)
        return agent

    def test_failed_poll_cannot_authorize_wakes_and_backoff_resets_only_after_a_complete_round(self):
        failed = OperatorError("unreadable queue")
        self.agent._synchronize = Mock(return_value="a" * 40)
        self.agent.request_paths = Mock(side_effect=[failed] * 7 + [[], failed])
        waits = []

        def pause(seconds):
            waits.append((seconds, self.agent.synced_control_head()))
            if len(waits) == 9:
                self.agent.stop_requested = True

        with patch.object(self.agent, "_wait_for_poll", side_effect=pause), patch("sys.stderr"):
            self.assertEqual(self.agent.run(), 0)
        self.assertEqual(waits, [(n, None) for n in (3, 6, 12, 24, 48, 60, 60)] + [(3, "a" * 40), (3, None)])
        self.agent.executor.execute.assert_not_called()

    def test_shutdown_interrupts_a_long_failed_poll_backoff(self):
        def stop(seconds):
            self.agent.stop_requested = True

        with patch("do_again.core.agent.time.sleep", side_effect=stop) as sleep:
            self.agent._wait_for_poll(60)
        sleep.assert_called_once_with(3)

    def test_request_ttl_is_bounded(self):
        self.request["expires_at_utc"] = (utc_now() + timedelta(hours=2)).isoformat()
        with self.assertRaisesRegex(OperatorError, "TTL exceeds"):
            validate_request(self.request, max_ttl_seconds=3600)

    def test_future_issued_request_is_rejected(self):
        future = utc_now() + timedelta(days=30)
        self.request.update(issued_at_utc=future.isoformat(),
                            expires_at_utc=(future + timedelta(minutes=30)).isoformat())
        with self.assertRaisesRegex(OperatorError, "future"):
            validate_request(self.request, max_ttl_seconds=3600)

    def test_request_paths_are_ordered_by_actual_timestamp(self):
        for letter, stamp in (("a", "2026-10-07T10:00:00+02:00"), ("b", "2026-10-07T09:00:00+00:00")):
            rid = f"order-request-{letter}"
            atomic_json(self.path.with_name(rid + ".json"), dict(request_id=rid, issued_at_utc=stamp))
        self.assertEqual([p.stem for p in self.agent.request_paths()], ["order-request-a", "order-request-b"])

    def test_malformed_request_remains_observable(self):
        self.path.parent.mkdir(parents=True)
        self.path.write_text("{not json", encoding="utf-8")
        self.assertIn(self.path, self.agent.request_paths())
        with patch.object(self.agent, "publish_invalid_request", return_value=True) as publish:
            self.assertTrue(self.agent.process_path(self.path))
        publish.assert_called_once()
        self.agent.executor.execute.assert_not_called()

    def test_existing_receipt_request_id_reuse_publishes_conflict(self):
        atomic_json(self.path, self.request)
        atomic_json(self.agent.receipts_dir / self.path.name, dict(
            request_id=self.path.stem, request_fingerprint="different", state="succeeded"))
        self.assertTrue(self.agent.process_path(self.path))
        self.agent.publish_conflict.assert_called_once()
        self.assertEqual(self.agent.publish_conflict.call_args.kwargs["existing_fingerprint"], "different")
        self.agent.executor.execute.assert_not_called()

    def test_ledger_fingerprint_reuse_publishes_conflict(self):
        atomic_json(self.path, self.request)
        receipt = dict(request_id=self.path.stem, request_fingerprint="different", state="succeeded")
        atomic_json(self.agent.ledger_path(self.path.stem), dict(
            state="terminal", request_fingerprint="different", receipt=receipt))
        self.assertTrue(self.agent.process_path(self.path))
        self.agent.publish_conflict.assert_called_once()
        self.agent.executor.execute.assert_not_called()

    def test_same_state_concurrent_agents_execute_once(self):
        atomic_json(self.path, self.request)
        started, release = threading.Event(), threading.Event()

        def execute(request):
            started.set()
            self.assertTrue(release.wait(5))
            return completed_status(request)

        contender = self.new_agent()
        self.agent.executor.execute.side_effect = execute
        with ThreadPoolExecutor(max_workers=1) as pool:
            first = pool.submit(self.agent.process_path, self.path)
            try:
                self.assertTrue(started.wait(5))
                self.assertFalse(contender.process_path(self.path))
            finally:
                release.set()
            self.assertTrue(first.result())
        self.agent.executor.execute.assert_called_once()
        contender.executor.execute.assert_not_called()
        self.agent.publish_receipt.assert_called_once()
        self.assertEqual(self.agent.publish_receipt.call_args.args[0]["state"], "succeeded")

    def test_legacy_restart_instruction_cannot_launch_or_restart_a_service(self):
        atomic_json(self.path, self.request)
        self.agent.executor.execute.return_value = dict(
            operation="status", request_fingerprint=self.fingerprint,
            result={"returncode": 0, "restart_after_receipt": True})
        with patch("subprocess.Popen") as spawn:
            self.assertTrue(self.agent.process_path(self.path))
        self.assertEqual(self.agent.publish_receipt.call_args.args[0]["state"], "failed")
        spawn.assert_not_called()

    def test_ambiguous_started_request_is_not_replayed(self):
        atomic_json(self.path, self.request)
        atomic_json(self.agent.ledger_path(self.path.stem), dict(
            state="started", started_at_utc=utc_now().isoformat(), request_fingerprint=self.fingerprint))
        self.assertTrue(self.agent.process_path(self.path))
        self.agent.executor.execute.assert_not_called()
        self.assertEqual(self.agent.publish_receipt.call_args.args[0]["state"], "blocked_ambiguous_replay")


if __name__ == "__main__":
    unittest.main()

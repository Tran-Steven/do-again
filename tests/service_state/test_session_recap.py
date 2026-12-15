from __future__ import annotations

import io
import json
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from do_again.core.schema import atomic_json, request_fingerprint
from do_again.service.session_summary import (
    build_summary, render_summary, save_summary, session_start,
)


class LocalSessionRecapTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.repo = root / "repo"
        self.repo.mkdir()
        self.control = root / "control"
        self.control.mkdir()
        self.state = root / "state"
        self.state.mkdir()
        self.layout = SimpleNamespace(repo=self.repo, control_worktree=self.control,
                                      state_dir=self.state, browser_enabled=False, embedded_chat=False)
        self.now = datetime(2026, 10, 8, 5, 0, tzinfo=timezone.utc)
        self.since = self.now - timedelta(hours=2)
        self.requests = self.control / "automation/do_again/requests"
        self.receipts = self.control / "automation/do_again/receipts"
        self.requests.mkdir(parents=True)
        self.receipts.mkdir(parents=True)

    def write_request(self, rid, *, state=None, at=None, raw_output=None, matched=False):
        timestamp = at or self.now - timedelta(minutes=20)
        request = {
            "request_id": rid, "issued_at_utc": timestamp.isoformat(),
            "operation": "status",
            "args": {"contains_private_data": "DO_NOT_PRINT_THIS_SECRET"},
        }
        atomic_json(self.requests / f"{rid}.json", request)
        if state:
            receipt = {
                "request_id": rid, "state": state,
                "finished_at_utc": timestamp.isoformat(),
                "result": {"stdout": raw_output or "SHOULD_NOT_EXPOSE_PRIVATE_STDOUT"},
            }
            if matched:
                receipt["request_fingerprint"] = request_fingerprint(request)
            atomic_json(self.receipts / f"{rid}.json", receipt)

    def write_cancellation(self, rid, *, valid=True):
        request = json.loads((self.requests / f"{rid}.json").read_bytes())
        atomic_json(self.requests.parent / "cancellations" / f"{rid}.json", {
            "schema_version": 1, "state": "cancelled_before_execution", "request_id": rid,
            "request_fingerprint": request_fingerprint(request) if valid else "f" * 64,
            "cancelled_at_utc": request["issued_at_utc"], "reason": "PRIVATE_MARKER",
        })

    def test_digest_is_grounded_and_does_not_leak_request_output(self):
        self.write_request("jobpipe-p1-answer-fanout-test-01", state="succeeded")
        self.write_request("jobpipe-p1-failed-execution-02", state="failed")
        self.write_request("jobpipe-p1-unfinished-task-03")
        atomic_json(self.state / "liveness.json", {
            "state": "stalled", "issue_number": 21,
        })
        atomic_json(self.state / "browser_status.json", {
            "state": "submission_uncertain", "pending_receipts": 2,
        })
        report = build_summary(self.layout, since=self.since, now=self.now)
        self.assertEqual(report["totals"], {
            "succeeded": 1, "failed_or_blocked": 1, "cancelled": 0, "pending": 1,
        })
        body = render_summary(report)
        self.assertIn("Work recap", body)
        self.assertIn("Completed requests", body)
        self.assertIn("Remaining / needs attention", body)
        self.assertIn("Watchdog incident: #21", body)
        self.assertIn("2 receipts need delivery/reconciliation", body)
        self.assertNotIn("DO_NOT_PRINT_THIS_SECRET", body)
        self.assertNotIn("SHOULD_NOT_EXPOSE_PRIVATE_STDOUT", body)

    def test_only_period_receipts_count_but_old_pending_remains_visible(self):
        self.write_request("old-success-01", state="succeeded",
                           at=self.since - timedelta(days=1))
        self.write_request("old-pending-02", at=self.since - timedelta(days=1))
        report = build_summary(self.layout, since=self.since, now=self.now)
        self.assertEqual(report["totals"]["succeeded"], 0)
        self.assertEqual(report["totals"]["pending"], 1)
        self.assertEqual(report["recent_pending"][0]["request_id"], "old-pending-02")

    def test_unrelated_and_undated_receipts_are_excluded_without_raw_details(self):
        self.write_request("other-job", state="succeeded")
        self.write_request("missing-time", state="succeeded")
        self.write_request("unreadable", state="succeeded")
        self.write_request("legacy-job", state="succeeded")
        atomic_json(self.receipts / "other-job.json", {
            "request_id": "other-job", "request_fingerprint": "unrelated",
            "finished_at_utc": self.now.isoformat(), "state": "succeeded"})
        atomic_json(self.receipts / "missing-time.json", {"request_id": "missing-time", "state": "succeeded"})
        (self.receipts / "unreadable.json").write_text("{")
        atomic_json(self.state / "browser_status.json", {"state": "SECRET_PAYLOAD", "pending_receipts": True})
        atomic_json(self.state / "liveness.json", {"state": "SECRET_PAYLOAD", "issue_number": "SECRET_PAYLOAD"})
        atomic_json(self.state / "incidents" / "SECRET_PAYLOAD.json", {})
        report = build_summary(self.layout, since=self.since, now=self.now)
        self.assertEqual(report["totals"], dict(succeeded=1, failed_or_blocked=0, cancelled=0, pending=2))
        self.assertEqual(report["receipt_evidence"], {
            "matched": 0, "legacy": 1, "invalid": 2, "incomplete": 1, "repeated_blockers": 0,
        })
        self.assertNotIn("SECRET_PAYLOAD", json.dumps(report))
        self.assertIn("legacy, fingerprint unverified", render_summary(report))
        self.assertIn("without running or retrying", render_summary(report))

    def test_terminal_cancellations_count_once_in_window_with_or_without_marker(self):
        self.write_request("cancelled-one", state="cancelled", matched=True)
        self.write_cancellation("cancelled-one")
        self.write_request("cancelled-two", state="cancelled", matched=True)
        self.write_request("cancelled-old", state="cancelled", matched=True, at=self.since - timedelta(days=1))
        report = build_summary(self.layout, since=self.since, now=self.now)
        self.assertEqual(report["totals"], dict(succeeded=0, failed_or_blocked=0, cancelled=2, pending=0))
        self.assertEqual(report["cancellation_evidence"], {"requested": 0, "invalid": 0})
        self.assertEqual(report["receipt_evidence"]["matched"], 2)
        self.assertEqual(len(report["recent_cancelled"]), 2)
        self.assertEqual(report["recent_failed"], [])
        self.assertIn("2 cancelled", render_summary(report))
        self.assertNotIn("PRIVATE_MARKER", json.dumps(report))

    def test_marker_beyond_pending_display_limit_still_withholds_run_guidance(self):
        self.write_request("older-pending", at=self.since)
        self.write_request("pending-marker")
        self.write_cancellation("pending-marker")
        report = build_summary(self.layout, since=self.since, now=self.now, max_items=1)
        self.assertEqual(report["totals"]["pending"], 2)
        self.assertEqual(report["totals"]["cancelled"], 0)
        self.assertEqual(report["recent_pending"][0]["request_id"], "older-pending")
        self.assertEqual(report["cancellation_evidence"], {"requested": 1, "invalid": 0})
        body = render_summary(report)
        self.assertIn("without running or retrying", body)
        self.assertNotIn("Finish or inspect", body)
        self.assertNotIn("PRIVATE_MARKER", json.dumps(report))

    def test_conflict_or_invalid_marker_never_authorizes_completion_or_replay(self):
        self.write_request("conflict-success", state="succeeded", matched=True)
        self.write_cancellation("conflict-success")
        self.write_request("unknown-cancellation")
        self.write_cancellation("unknown-cancellation", valid=False)
        report = build_summary(self.layout, since=self.since, now=self.now)
        self.assertEqual(report["totals"], dict(succeeded=0, failed_or_blocked=0, cancelled=0, pending=1))
        self.assertEqual(report["cancellation_evidence"], {"requested": 0, "invalid": 2})
        self.assertEqual(report["receipt_evidence"]["invalid"], 2)
        self.assertEqual(report["recent_pending"][0]["state"], "cancellation_unverified")
        self.assertIn("without running or retrying", render_summary(report))
        self.assertNotIn("PRIVATE_MARKER", json.dumps(report))

    def test_durable_holds_and_uncertainty_remain_visible_even_with_empty_outbox(self):
        for status, hold in (("submission_uncertain", None), ("ready", "browser_submission_uncertain.json"),
                             ("ready", "browser_delivery_holds/hold.json")):
            atomic_json(self.state / "browser_status.json", {"state": status, "pending_receipts": 0})
            if hold:
                atomic_json(self.state / hold, {"error": "PRIVATE_MARKER"})
            report = build_summary(self.layout, since=self.since, now=self.now)
            self.assertTrue(report["browser_delivery_held"])
            self.assertNotEqual(report["browser_delivery_state"], "ready")
            self.assertNotIn("Browser delivery: ready", render_summary(report))
            self.assertIn("Browser delivery is unresolved", render_summary(report))
            self.assertNotIn("PRIVATE_MARKER", json.dumps(report))
            if hold:
                (self.state / hold).unlink()

    def test_outbox_overrides_ready_and_older_reports_still_render_safely(self):
        atomic_json(self.state / "browser_status.json", {"state": "ready", "pending_receipts": 0})
        atomic_json(self.state / "browser_outbox/receipt.json", {"error": "PRIVATE_MARKER"})
        report = build_summary(self.layout, since=self.since, now=self.now)
        self.assertEqual(report["browser_pending_receipts"], 1)
        self.assertEqual(report["browser_delivery_state"], "queued")
        self.assertTrue(report["browser_delivery_held"])
        self.assertNotIn("PRIVATE_MARKER", json.dumps(report))
        report["browser_delivery_state"] = "ready"
        del report["totals"]["cancelled"], report["cancellation_evidence"], report["recent_cancelled"]
        self.assertNotIn("Browser delivery: ready", render_summary(report))

    def test_matching_receipts_and_repeat_failures_do_not_imply_a_useful_decision(self):
        for rid in ("failed-job-1", "failed-job-2"):
            self.write_request(rid, state="failed", matched=True)
        report = build_summary(self.layout, since=self.since, now=self.now)
        self.assertEqual(report["receipt_evidence"]["matched"], 2)
        self.assertEqual(report["receipt_evidence"]["repeated_blockers"], 1)
        self.assertEqual(report["latest_review"], "none")

    def test_empty_defaults_count_as_the_same_failure_and_conflicting_operation_is_excluded(self):
        for rid in ("input-first", "input-second", "wrong-operation"):
            self.write_request(rid, state="failed", matched=True)
        request = json.loads((self.requests / "input-second.json").read_text())
        request.update(expected={}, limits={})
        receipt = json.loads((self.receipts / "input-second.json").read_text())
        atomic_json(self.requests / "input-second.json", request)
        atomic_json(self.receipts / "input-second.json", receipt | {"request_fingerprint": request_fingerprint(request)})
        wrong = json.loads((self.receipts / "wrong-operation.json").read_text())
        atomic_json(self.receipts / "wrong-operation.json", wrong | {"operation": "other", "state": "succeeded"})
        report = build_summary(self.layout, since=self.since, now=self.now)
        self.assertEqual(report["totals"]["succeeded"], 0)
        self.assertEqual(report["receipt_evidence"]["invalid"], 1)
        self.assertEqual(report["receipt_evidence"]["repeated_blockers"], 1)

    def test_route_evidence_distinguishes_project_pin_from_observation_and_rejects_drift(self):
        from do_again.service import wakes

        route = dict(surface="Chat", model="GPT-6.2", effort="High")
        project = str(self.repo.resolve())
        url = "https://chatgpt.com/c/private"
        for i, required in enumerate((route, None, route, route)):
            identity = dict(kind="idle", project=project, goal_revision="bound", event={"progress": str(i)})
            binding = dict(project=project, goal_revision="bound", branch="control", chat_url=url, route=required)
            proof = dict(chat_url=url, prior_matches=0, required_route=required, prompt_sha256="a" * 64,
                         observed_route=dict(route, effort="Low") if i == 2 else route)
            if i != 3:
                proof.update(target_id="bound", prior_user_turns=0, prior_assistant_turns=0, prior_user_id=None)
            row = dict(version=1, identity=identity, phase="uncertain", reserved_at=self.now.timestamp() - 5,
                       marker=wakes.marker_for(identity), binding=binding, dispatch=proof, prompt_sha256="a" * 64)
            atomic_json(self.state / "wake-history" / f"idle-{request_fingerprint(identity)}.json", row)
        report = build_summary(self.layout, since=self.since, now=self.now)
        self.assertEqual(report["wake_evidence"]["verified_routes"], 2)
        self.assertEqual(report["wake_evidence"]["invalid"], 2)
        self.assertEqual(report["chat_route_evidence"], [
            dict(model="GPT-6.2", effort="High", pinned=value, checks=1) for value in (False, True)
        ])
        rendered = render_summary(report)
        self.assertIn("matched the project pin", rendered)
        self.assertIn("no project pin", rendered)
        self.assertNotIn(url, json.dumps(report))
        self.assertNotIn("Low", rendered)
        self.assertNotIn("a" * 64, rendered)

    def test_no_receipt_never_claims_feature_shipped(self):
        self.write_request("feature-in-progress-01")
        report = build_summary(self.layout, since=self.since, now=self.now)
        digest = render_summary(report)
        self.assertEqual(report["totals"]["succeeded"], 0)
        self.assertIn("Pending request: feature-in-progress-01", digest)
        self.assertIn("Neither alone proves features deployed", digest)

    def test_session_start_uses_agent_status_and_falls_back(self):
        self.assertEqual(session_start(self.layout, now=self.now),
                         self.now - timedelta(hours=24))
        path = self.control / "automation/do_again/agent_status.json"
        atomic_json(path, {"started_at_utc": self.since.isoformat()})
        self.assertEqual(session_start(self.layout, now=self.now), self.since)
        atomic_json(path, {"started_at_utc": "not-a-timestamp"})
        self.assertEqual(session_start(self.layout, now=self.now),
                         self.now - timedelta(hours=24))

    def test_local_reports_are_written_as_markdown_and_machine_readable_json(self):
        self.write_request("done-thing-01", state="succeeded")
        report = build_summary(self.layout, since=self.since, now=self.now)
        rendered = render_summary(report)
        path = save_summary(self.layout, report, rendered)
        self.assertTrue(path.is_file())
        second = save_summary(self.layout, report, "Another report")
        self.assertNotEqual(path, second)
        self.assertEqual(path.read_text(encoding="utf-8"), rendered)
        self.assertEqual((self.state/"session_reports/latest.md").read_text(encoding="utf-8"), "Another report")
        self.assertEqual(json.loads((self.state/"session_reports/latest.json").read_text())["totals"]["succeeded"], 1)
        self.assertFalse((self.repo/"session_reports").exists())
        self.assertFalse((self.control/"session_reports").exists())

    def test_git_commits_are_labeled_without_claiming_agent_ownership(self):
        def git(*args):
            return subprocess.run(["git", "-C", str(self.repo), *args],
                                  check=True, capture_output=True, text=True)
        git("init", "-b", "main")
        git("config", "user.email", "test@example.invalid")
        git("config", "user.name", "Test")
        (self.repo/"app.txt").write_text("a")
        git("add", "app.txt")
        git("commit", "-m", "Fix audio playback")
        # Git stamps real wall-clock commit dates. Use a matching window,
        # not the frozen October 8 request-fixture clock.
        commit_now = datetime.now(timezone.utc)
        report = build_summary(self.layout, since=commit_now-timedelta(days=2),
                               now=commit_now+timedelta(days=2))
        self.assertIn("Fix audio playback", report["recent_project_commits"])
        self.assertIn("may include non-Do Again changes", render_summary(report))

    def test_stop_prints_and_saves_report_without_invoking_chatgpt(self):
        from do_again import cli
        self.write_request("done-local-request-01", state="succeeded")
        output = io.StringIO()
        self.layout.browser_enabled = False
        stopped = {"running": False, "stopped": True, "pid": None, "repo": str(self.repo)}
        with (patch.object(cli, "find_repo", return_value=self.repo),
              patch.object(cli, "runtime_layout", return_value=self.layout),
              patch.object(cli, "stop_service", return_value=stopped) as stop,
              redirect_stdout(output)):
            result = cli._service_action("stop", str(self.repo))
        self.assertEqual(result, 0)
        self.assertIn("Saved recap:", output.getvalue())
        self.assertIn("Work recap", output.getvalue())
        self.assertTrue((self.state/"session_reports/latest.md").is_file())
        stop.assert_called_once()

    def test_on_demand_cli_summary_json_does_not_stop_or_send_messages(self):
        from do_again import cli
        self.write_request("done-local-request-01", state="succeeded")
        output = io.StringIO()
        with patch.object(cli, "find_repo", return_value=self.repo),              patch.object(cli, "runtime_layout", return_value=self.layout),              patch.object(cli, "stop_service") as stop,              redirect_stdout(output):
            self.assertEqual(cli.project_summary(str(self.repo), hours=48.0, json_output=True), 0)
        parsed = json.loads(output.getvalue())
        self.assertIn("recent_completed", parsed)
        stop.assert_not_called()


if __name__ == "__main__":
    unittest.main()

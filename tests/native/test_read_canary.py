from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from canary_fixture import disconnected_broker, read_request
from receipt_fixture import ReceiptSurface
from do_again.browser import runtime as browser
from do_again.core import read_canary
from do_again.core.agent import Agent
from do_again.core.schema import OperatorError, atomic_json, request_fingerprint
from do_again.service import canary_agent, daemon


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True,
                          check=True, text=True).stdout.strip()


class ReadCanaryTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.repo = self.root / "fixture"
        self.repo.mkdir()
        self.remote = self.root / "private.git"
        git(self.root, "init", "--bare", str(self.remote))
        self.ui = ReceiptSurface(self, self.repo, home=self.root / "operator")
        self.init_git(self.repo, "main")
        (self.repo / ".git/info/exclude").write_text("/do-again.toml\n")
        (self.repo / "do-again.toml").write_text("[do_again]\nbrowser = true\n")
        (self.repo / read_canary.NAME).write_bytes(read_canary.DATA)
        git(self.repo, "add", read_canary.NAME)
        git(self.repo, "commit", "-m", "registered route")
        git(self.repo, "push", "origin", "main")
        self.head = git(self.repo, "rev-parse", "HEAD")
        self.layout = daemon.runtime_layout(self.repo)
        self.state = self.layout.state_dir
        self.history = self.state / "read-canary"
        self.control = self.layout.control_worktree
        self.control.mkdir(parents=True)
        self.init_git(self.control, self.layout.branch)
        self.request = read_request(self.head)
        self.rid = self.request["request_id"]
        self.path = self.control / "automation" / "do_again" / "requests" / (self.rid + ".json")
        self.write_request(self.request)
        self.initial_tip = self.tip()
        atomic_json(self.layout.policy_path, {"allowed_operations": ["read_file"], "max_request_ttl_seconds": 300})
        self.broker = disconnected_broker(self, self.root, self.repo, self.head)
        self.ui.admission.side_effect = lambda repo, **kw: self.broker.dispatch({"operation": "status"}, 501)
        self.issue = self.enterContext(patch.object(canary_agent, "broker_request", side_effect=self.issue_packet))
        self.ui.record.update(repo=str(self.repo), remote_url=str(self.remote))
        self.ui.answers.side_effect = self.observe
        self.enterContext(patch.object(browser, "browser_status", return_value={
            "running": True, "authenticated": True, "auth_required": False, "port": 9224,
        }))
        for module, name in ((Agent, "request_paths"), (daemon, "_pending_outbox"),
                             (daemon, "check_liveness"), (daemon, "_drain_browser_outbox"),
                             (browser, "_rollover_project_chat"), (browser, "_bootstrap_new_chat"),
                             (browser.cdp, "create_target"), (daemon, "activate_project"),
                             (daemon, "_start_probe"), (browser, "ensure_browser_running")):
            self.enterContext(patch.object(module, name, side_effect=AssertionError(name)))
        self.args = ["--repo", str(self.repo), "--control-worktree", str(self.control), "--branch", self.layout.branch,
                     "--state-dir", str(self.state), "--policy", str(self.layout.policy_path)]

    def init_git(self, repo, branch):
        git(repo, "init", "-b", branch)
        git(repo, "config", "user.name", "Fixture")
        git(repo, "config", "user.email", "fixture@example.invalid")
        git(repo, "config", "core.autocrlf", "false")
        git(repo, "remote", "add", "origin", str(self.remote))

    def write_request(self, request):
        atomic_json(self.path, request)
        git(self.control, "add", str(self.path.relative_to(self.control)))
        git(self.control, "commit", "-m", "request")
        git(self.control, "push", "origin", self.layout.branch)

    def tip(self):
        return git(self.remote, "rev-parse", self.layout.branch)

    def remote_record(self, section):
        return json.loads(git(self.remote, "show", f"{self.layout.branch}:automation/do_again/{section}/{self.rid}.json"))

    def issue_packet(self, repo, packet, **kw):
        self.assertEqual(repo, self.repo)
        self.assertEqual(kw["timeout"], 30)
        self.assertTrue((self.history / "started.json").exists())
        self.assertEqual(self.remote_record("claims")["request_fingerprint"], request_fingerprint(self.request))
        return self.broker.dispatch(packet, 501)

    def observe(self, *args):
        self.ui.receipts = [self.remote_record("receipts")]
        return self.ui.observe(*args)

    def invoke(self, expected, *, request=None, once=True, explicit=True, rid=None):
        args = list(self.args)
        if once:
            args.append("--once")
        if explicit:
            args.extend(["--reviewed-read-canary", rid or self.rid, request_fingerprint(request or self.request)])
        output = io.StringIO()
        with redirect_stdout(output), redirect_stderr(output):
            rc = daemon.main(args)
        self.assertEqual(rc, expected, output.getvalue())
        return output.getvalue()

    def test_clean_alternate_checkout_cannot_hide_a_dirty_read_fixture(self):
        other = self.root / "other"
        other.mkdir()
        self.init_git(other, "main")
        (other / read_canary.NAME).write_bytes(read_canary.DATA)
        git(other, "add", read_canary.NAME)
        git(other, "commit", "-qm", "other")
        self.assertEqual(canary_agent.fixture_head(self.repo), self.head)
        (self.repo / "unexpected").write_text("local edits")
        with patch.dict(os.environ, GIT_DIR=str(other / ".git"), GIT_WORK_TREE=str(other)):
            with self.assertRaisesRegex(OperatorError, "exact clean"):
                canary_agent.fixture_head(self.repo)
        self.issue.assert_not_called()

    def test_exact_remote_claim_terminal_ack_and_reopen_have_one_gesture_total(self):
        self.invoke(0)
        tip = self.tip()
        self.assertEqual(git(self.remote, "rev-list", "--count", self.initial_tip + ".." + tip), "2")
        self.assertEqual(self.remote_record("receipts")["result"]["result"]["sha256"], read_canary.SHA256)
        self.assertTrue((self.history / "confirmed.json").is_file())
        self.assertIn("READ-ONLY", self.ui.messages[0])
        self.assertNotIn(request_fingerprint(self.request), self.ui.messages[0])
        self.invoke(0)
        self.invoke(2, explicit=False)
        self.invoke(2, rid="another-request")
        self.assertEqual(self.tip(), tip)
        self.issue.assert_called_once()
        self.ui.enter.assert_called_once()
        self.ui.notify.assert_not_called()

    def test_shared_publisher_cannot_skip_the_canary_post_push_check(self):
        with patch.object(canary_agent.CanaryAgent, "_observe_publication",
                          side_effect=OperatorError("fixture publication unverified")) as verify:
            self.invoke(2)
        verify.assert_called_once()
        self.assertEqual(self.remote_record("claims")["request_id"], self.rid)
        self.issue.assert_not_called()
        self.ui.enter.assert_not_called()

    def test_changed_terminal_ledger_blocks_publication_until_exact_recovery(self):
        ledger = self.state / "ledger" / (self.rid + ".json")
        publish = Agent.publish_receipt
        original = []

        def change_ledger(agent, receipt):
            saved = json.loads(ledger.read_bytes())
            original.append(saved)
            atomic_json(ledger, dict(saved, receipt=dict(receipt, state="failed")))
            publish(agent, receipt)

        with patch.object(Agent, "publish_receipt", new=change_ledger):
            self.invoke(2)
        self.assertEqual(git(self.remote, "rev-list", "--count", self.initial_tip + ".." + self.tip()), "1")
        self.assertEqual(git(self.control, "status", "--porcelain"), "")
        self.issue.assert_called_once()
        self.ui.enter.assert_not_called()
        atomic_json(ledger, original[0])
        self.invoke(0)
        self.assertEqual(git(self.remote, "rev-list", "--count", self.initial_tip + ".." + self.tip()), "2")
        self.issue.assert_called_once()
        self.ui.enter.assert_called_once()

    def test_restart_rejects_incomplete_committed_turn_evidence(self):
        self.invoke(0)
        record = self.history / "confirmed.json"
        saved = json.loads(record.read_bytes())
        del saved["proof"]["turns_sha256"]
        atomic_json(record, saved)
        self.invoke(2)
        self.ui.enter.assert_called_once()
        self.issue.assert_called_once()

    def test_uncertain_enter_never_resends_during_reconciliation(self):
        self.ui.lost = True
        self.invoke(2)
        tip = self.tip()
        self.assertTrue((self.history / "gesture.json").exists())
        self.ui.reply = False
        self.invoke(2)
        self.ui.reply = {"latest": "unrelated"}
        self.invoke(2)
        self.ui.reply = None
        self.invoke(0)
        self.assertEqual(self.tip(), tip)
        self.issue.assert_called_once()
        self.ui.enter.assert_called_once()

    def test_crash_between_durable_reservation_and_gesture_never_spends_again(self):
        def interrupted(target):
            raise KeyboardInterrupt

        self.ui.enter.side_effect = interrupted
        with self.assertRaises(KeyboardInterrupt):
            self.invoke(2)
        self.ui.draft = ""
        self.invoke(2)
        self.assertFalse(self.ui.messages)
        self.ui.enter.assert_called_once()

    def test_epoch_change_after_notice_reservation_prevents_enter_and_preserves_original_claim(self):
        original = self.ui.admission.side_effect

        def changed(repo, **kwargs):
            status = original(repo, **kwargs)
            if (self.history / "gesture.json").exists():
                return status | {"epoch": status["epoch"] + 2}
            return status

        self.ui.admission.side_effect = changed
        self.invoke(2)
        saved = (self.history / "gesture.json").read_bytes()
        self.ui.admission.side_effect = original
        self.ui.draft = ""
        self.invoke(2)
        self.assertEqual((self.history / "gesture.json").read_bytes(), saved)
        self.ui.enter.assert_not_called()
        self.issue.assert_called_once()

    def test_route_drift_during_persistence_stops_before_enter_and_preserves_uncertainty(self):
        def composer(target, text, **kwargs):
            snapshot = self.ui.compose(target, text, **kwargs)
            if text and (self.history / "gesture.json").exists():
                snapshot["controls"] = ["GPT-6.2 Low"]
            return snapshot

        self.ui.composer.side_effect = composer
        self.invoke(2)
        self.assertTrue((self.history / "gesture.json").exists())
        self.ui.composer.side_effect = self.ui.compose
        self.ui.draft = ""
        self.invoke(2)
        self.ui.enter.assert_not_called()
        self.issue.assert_called_once()

    def test_mismatched_request_role_ttl_route_or_digest_cannot_claim(self):
        self.invoke(2, once=False)
        self.invoke(2, request=self.request | {"operation": "status"})
        self.assertEqual(self.tip(), self.initial_tip)
        for delta in ({"operation": "status"}, {"limits": {"timeout_seconds": 60}}, {"continuation": {}},
                      {"expires_at_utc": self.request["issued_at_utc"]},
                      {"expected": self.request["expected"] | {"repo_branch": "other"}}):
            request = self.request | delta
            self.write_request(request)
            self.invoke(2, request=request)
        self.write_request(self.request)
        (self.repo / read_canary.NAME).write_bytes(read_canary.DATA.replace(b"High", b"Low "))
        self.invoke(2)
        self.issue.assert_not_called()
        self.ui.enter.assert_not_called()
        self.assertFalse((self.control / "automation/do_again/claims").exists())

    def test_zero_exit_missing_ack_or_wrong_result_is_unresolved(self):
        with patch.object(Agent, "run", return_value=0) as scoped:
            self.invoke(2)
        scoped.assert_called_once_with(once=True, only_request=(self.rid, request_fingerprint(self.request)))
        self.issue.side_effect = None
        self.issue.return_value = read_canary.expected_result(read_canary.DATA) | {"size_bytes": 52}
        self.invoke(2)
        self.invoke(2)
        self.ui.enter.assert_not_called()
        self.issue.assert_called_once()

    def test_changed_project_and_foreign_local_commit_remain_unmodified(self):
        self.ui.record["control_branch"] = "foreign"
        self.invoke(2)
        self.ui.record["control_branch"] = self.layout.branch
        git(self.control, "commit", "--allow-empty", "-m", "other work")
        unrelated = git(self.control, "rev-parse", "HEAD")
        self.invoke(2)
        self.assertEqual(git(self.control, "rev-parse", "HEAD"), unrelated)
        self.assertEqual(self.tip(), self.initial_tip)
        self.issue.assert_not_called()
        self.ui.enter.assert_not_called()

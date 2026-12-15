from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

from do_again.core.agent import Agent
from do_again.core.control import single_path_commit
from do_again.core.schema import OperatorError, atomic_json, request_fingerprint, utc_now


def git(cwd: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(cwd), *args],
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


class AgentSyncTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.seed = root / "seed"
        self.seed.mkdir()
        git(self.seed, "init", "-b", "operator-control")
        git(self.seed, "config", "user.name", "Test")
        git(self.seed, "config", "user.email", "test@example.invalid")
        (self.seed / "README.md").write_text("initial\n", encoding="utf-8")
        git(self.seed, "add", "README.md")
        git(self.seed, "commit", "-m", "initial")
        self.bare = root / "remote.git"
        subprocess.run(["git", "init", "--bare", str(self.bare)], check=True, capture_output=True)
        git(self.seed, "remote", "add", "relay", str(self.bare))
        git(self.seed, "push", "relay", "operator-control")
        self.control = root / "control"
        subprocess.run(
            ["git", "clone", "-o", "relay", "--branch", "operator-control", str(self.bare), str(self.control)],
            check=True,
            capture_output=True,
        )
        git(self.control, "config", "user.name", "Test")
        git(self.control, "config", "user.email", "test@example.invalid")
        self.policy = root / "policy.json"
        atomic_json(self.policy, {"schema_version": 1})
        self.agent = Agent(
            repo=self.seed,
            control_worktree=self.control,
            branch="operator-control",
            remote="relay",
            policy_path=self.policy,
            state_dir=root / "state",
            executor=object(),
        )

    def commands(self, spy):
        return [call.args[0] for call in spy.call_args_list]

    def queued_status(self):
        now = utc_now()
        request = dict(schema_version=1, request_id="ordinary-claim-01", operation="status",
                       issued_at_utc=now.isoformat(), expires_at_utc=(now + timedelta(minutes=5)).isoformat())
        path = Path("automation/do_again/requests") / (request["request_id"] + ".json")
        atomic_json(self.seed / path, request)
        git(self.seed, "add", str(path))
        git(self.seed, "commit", "-qm", "queue status")
        git(self.seed, "push", "relay", "operator-control")
        self.agent.sync()
        return request, git(self.control, "rev-parse", "HEAD")

    def test_rejected_ordinary_claim_preserves_concurrent_commit_index_and_worktree(self):
        request, base = self.queued_status()
        run = self.agent.git
        local = []

        def race(*args, **kwargs):
            if args[0] != "push":
                return run(*args, **kwargs)
            self.assertFalse(local, "unexpected second claim push")
            (self.control / "local.txt").write_text("local only\n")
            git(self.control, "add", "local.txt")
            git(self.control, "commit", "-qm", "unrelated local commit")
            local.append(git(self.control, "rev-parse", "HEAD"))
            (self.control / "README.md").write_text("staged edit\n")
            git(self.control, "add", "README.md")
            (self.control / "README.md").write_text("unstaged edit\n")
            git(self.seed, "commit", "--allow-empty", "-qm", "concurrent remote progress")
            git(self.seed, "push", "relay", "operator-control")
            result = run(*args, **kwargs)
            self.assertNotEqual(result.returncode, 0)
            return result

        with patch.object(self.agent, "git", side_effect=race) as spy, self.assertRaises(OperatorError):
            self.agent.acquire_remote_claim(request)
        self.assertEqual(local, [git(self.control, "rev-parse", "HEAD")])
        self.assertEqual(git(self.control, "rev-parse", "HEAD^"), base)
        self.assertEqual(git(self.control, "show", ":README.md"), "staged edit")
        self.assertEqual((self.control / "README.md").read_text(), "unstaged edit\n")
        self.assertEqual(git(self.bare, "rev-parse", "operator-control"), git(self.seed, "rev-parse", "HEAD"))
        self.assertNotIn("reset", self.commands(spy))
        self.assertNotIn("rebase", self.commands(spy))

    def test_claim_cannot_restore_a_request_removed_by_a_remote_rewind(self):
        request, base = self.queued_status()
        previous = git(self.bare, "rev-parse", "operator-control^")
        ref = "refs/heads/operator-control"
        run = self.agent.git

        def rewind(*args, **kwargs):
            if args[0] == "push":
                git(self.bare, "update-ref", ref, previous, base)
            return run(*args, **kwargs)

        with patch.object(self.agent, "git", side_effect=rewind) as calls, self.assertRaises(OperatorError):
            self.agent.acquire_remote_claim(request)
        self.assertEqual(self.commands(calls).count("push"), 1)
        self.assertEqual(git(self.bare, "rev-parse", ref), previous)
        self.assertEqual(git(self.control, "rev-parse", "HEAD"), base)
        self.assertIsNone(self.agent.claim_payload(request["request_id"]))

    def test_conditional_publication_rejects_an_unrelated_parent_path_or_payload_before_transport(self):
        _, base = self.queued_status()
        path = Path("automation/do_again/agent_status.json")
        raw = b'{\n  "state": "ready"\n}\n'

        def build(relative, content):
            return single_path_commit(self.control, base, relative, content, "fixture", immutable=False)

        tree = git(self.control, "rev-parse", build(path, raw) + "^{tree}")
        orphan = git(self.control, "commit-tree", tree, "-m", "unrelated")
        for candidate in (orphan, build(path.with_name("other.json"), raw), build(path, raw.rstrip())):
            with (
                self.subTest(commit=candidate),
                patch("do_again.core.agent.single_path_commit", return_value=candidate),
                patch.object(self.agent, "git", wraps=self.agent.git) as calls,
            ):
                with self.assertRaisesRegex(OperatorError, "reservation"):
                    self.agent.publish_json(path, {"state": "ready"}, "status")
                self.assertNotIn("push", self.commands(calls))
        self.assertEqual(git(self.bare, "rev-parse", "operator-control"), base)

    def test_branch_switch_during_claim_does_not_advance_the_other_branch(self):
        request, base = self.queued_status()
        run = self.agent.git

        def switch(*args, **kwargs):
            result = run(*args, **kwargs)
            if args[0] == "push":
                self.assertEqual(result.returncode, 0)
                git(self.control, "switch", "-c", "different-local-branch")
            return result

        with patch.object(self.agent, "git", side_effect=switch) as spy:
            with self.assertRaisesRegex(OperatorError, "branch"):
                self.agent.acquire_remote_claim(request)
        self.assertEqual(git(self.control, "rev-parse", "HEAD"), base)
        self.assertEqual(git(self.control, "branch", "--show-current"), "different-local-branch")
        self.assertEqual(git(self.bare, "rev-parse", "operator-control^"), base)
        self.assertEqual(self.commands(spy).count("push"), 1)

    def test_ordinary_claim_confirms_a_lost_push_response_without_resending(self):
        request, base = self.queued_status()
        run = self.agent.git

        def lose_response(*args, **kwargs):
            result = run(*args, **kwargs)
            if args[0] == "push":
                self.assertEqual(result.returncode, 0)
                raise subprocess.TimeoutExpired("git push", timeout=90)
            return result

        with patch.object(self.agent, "git", side_effect=lose_response) as spy:
            self.assertTrue(self.agent.acquire_remote_claim(request))
        remote = git(self.bare, "rev-parse", "operator-control")
        pushes = [c.args for c in spy.call_args_list if c.args[0] == "push"]
        self.assertEqual(len(pushes), 1)
        self.assertNotIn("fetch", self.commands(spy))
        self.assertIn(f"{remote}^{{commit}}:refs/heads/operator-control", pushes[0])
        self.assertEqual(git(self.bare, "rev-parse", remote + "^"), base)
        path = self.agent.claim_relative(request["request_id"]).as_posix()
        self.assertEqual(git(self.bare, "diff", "--name-only", base, remote), path)
        owner = json.loads(git(self.bare, "show", f"{remote}:{path}"))
        self.assertEqual(owner["request_fingerprint"], request_fingerprint(request))
        self.assertEqual(owner["agent_instance_id"], self.agent.instance_id)
        self.assertEqual(self.agent.claim_payload(request["request_id"]), owner)

    def test_ordinary_claim_does_not_publish_a_preexisting_local_commit(self):
        request, base = self.queued_status()
        git(self.control, "commit", "--allow-empty", "-qm", "pending operator work")
        local = git(self.control, "rev-parse", "HEAD")
        with patch.object(self.agent, "git", wraps=self.agent.git) as spy:
            with self.assertRaisesRegex(OperatorError, "local-only"):
                self.agent.acquire_remote_claim(request)
            with self.assertRaisesRegex(OperatorError, "local-only"):
                self.agent._can_confirm_cancellation(request["request_id"], request_fingerprint(request))
        self.assertTrue({"push", "reset", "rebase"}.isdisjoint(self.commands(spy)))
        self.assertEqual(git(self.control, "rev-parse", "HEAD"), local)
        self.assertEqual(git(self.bare, "rev-parse", "operator-control"), base)

    def test_poll_status_and_conflict_cannot_publish_unrelated_local_work(self):
        request, remote = self.queued_status()
        (self.control / "local.txt").write_text("unrelated\n")
        git(self.control, "add", "local.txt")
        git(self.control, "commit", "-qm", "private draft")
        local = git(self.control, "rev-parse", "HEAD")
        with patch.object(self.agent, "git", wraps=self.agent.git) as spy, patch("sys.stderr"):
            with self.assertRaisesRegex(OperatorError, "local-only"):
                self.agent.publish_status("ready")
            with self.assertRaisesRegex(OperatorError, "local-only"):
                self.agent.publish_conflict(request=request, reason="test", existing_fingerprint=None)
            self.assertEqual(self.agent.run(once=True), 1)
        self.assertTrue({"push", "reset", "rebase", "add", "commit"}.isdisjoint(self.commands(spy)))
        self.assertEqual(git(self.control, "rev-parse", "HEAD"), local)
        self.assertEqual(git(self.bare, "rev-parse", "operator-control"), remote)

    def test_ignored_unpublished_request_cannot_be_claimed(self):
        request = dict(request_id="ignored-test", operation="status", schema_version=1)
        with (self.control / ".git/info/exclude").open("a") as rules:
            rules.write("\n/automation/do_again/requests/\n")
        atomic_json(self.agent.requests_dir / "ignored-test.json", request)
        self.assertEqual(git(self.control, "status", "--porcelain"), "")
        with patch.object(self.agent, "git", wraps=self.agent.git) as spy:
            with self.assertRaisesRegex(OperatorError, "exact committed request"):
                self.agent.acquire_remote_claim(request)
        self.assertNotIn("push", self.commands(spy))

    def test_user_status_settings_cannot_hide_untracked_control_edits(self):
        git(self.control, "config", "status.showUntrackedFiles", "no")
        draft = self.control / "operator-draft.txt"
        draft.write_text("keep me")
        with patch.object(self.agent, "git", wraps=self.agent.git) as spy:
            with self.assertRaisesRegex(OperatorError, "worktree changed"):
                self.agent.publish_status("ready")
        self.assertNotIn("push", self.commands(spy))
        self.assertEqual(draft.read_text(), "keep me")

    def test_new_publication_rebinds_poll_evidence_and_lost_push_withdraws_it(self):
        first = self.agent._pinned_head()
        self.agent.publish_status("ready")
        published = git(self.bare, "rev-parse", "operator-control")
        self.assertNotEqual(first, published)
        self.assertEqual(self.agent.synced_control_head(), published)
        with patch("do_again.core.agent.push_control", side_effect=OperatorError("lost push response")):
            with self.assertRaisesRegex(OperatorError, "lost push"):
                self.agent.publish_status("stopped")
        self.assertIsNone(self.agent.synced_control_head())
        self.assertEqual(self.agent._pinned_head(), published)

    def test_hidden_or_absent_tracked_request_invalidates_the_last_synchronized_tip(self):
        request, head = self.queued_status()
        self.assertEqual(self.agent.synced_control_head(), head)
        path = self.agent.requests_dir / (request["request_id"] + ".json")
        relative = path.relative_to(self.agent.control_worktree).as_posix()
        original = path.read_bytes()
        for flag in ("assume-unchanged", "skip-worktree"):
            with self.subTest(flag=flag):
                git(self.control, "update-index", "--" + flag, relative)
                if flag == "assume-unchanged":
                    path.write_bytes(b'{"request_id":"hidden"}')
                else:
                    path.unlink()
                self.assertEqual(git(self.control, "status", "--porcelain"), "")
                with self.assertRaisesRegex(OperatorError, "hidden or indirect"):
                    self.agent.sync()
                self.assertIsNone(self.agent.synced_control_head())
                self.assertEqual(git(self.bare, "rev-parse", "operator-control"), head)
                path.write_bytes(original)
                git(self.control, "update-index", "--no-" + flag, relative)
                self.agent.sync()
                self.assertEqual(self.agent.synced_control_head(), head)

    def test_ignored_receipt_cannot_clear_a_request_or_hide_behind_a_clean_status(self):
        request, head = self.queued_status()
        with (self.control / ".git/info/exclude").open("a") as rules:
            rules.write("\n/automation/do_again/receipts/\n/private-cache/\n")
        scratch = self.control / "private-cache/local.json"
        atomic_json(scratch, {"keep": True})
        self.agent.sync()
        self.assertEqual(self.agent.synced_control_head(), head)
        for suffix in (".json", ".JSON"):
            with self.subTest(suffix=suffix):
                receipt = self.agent.receipts_dir / (request["request_id"] + suffix)
                atomic_json(receipt, dict(request_id=request["request_id"], state="succeeded"))
                self.assertEqual(git(self.control, "status", "--porcelain"), "")
                with self.assertRaisesRegex(OperatorError, "untracked control"):
                    self.agent.sync()
                self.assertIsNone(self.agent.synced_control_head())
                self.assertTrue(receipt.exists())
                receipt.unlink()
        self.assertTrue(scratch.exists())

    def test_request_and_receipt_names_cannot_alias_by_case_across_platforms(self):
        request, _ = self.queued_status()
        rid = request["request_id"].upper()
        relative = Path("automation/do_again/receipts") / (rid + ".json")
        atomic_json(self.seed / relative, dict(request_id=rid, state="succeeded"))
        git(self.seed, "add", str(relative))
        git(self.seed, "commit", "-qm", "case alias")
        git(self.seed, "push", "relay", "operator-control")
        with self.assertRaisesRegex(OperatorError, "ambiguous control record casing"):
            self.agent.sync()
        self.assertIsNone(self.agent.synced_control_head())
        self.assertEqual(git(self.bare, "rev-parse", "operator-control"), git(self.seed, "rev-parse", "HEAD"))

    def test_isolated_observation_cannot_publish_a_local_only_commit(self):
        self.agent.policy["allowed_operations"] = ["isolated_patch"]
        git(self.seed, "commit", "--allow-empty", "-m", "remote progress")
        git(self.seed, "push", "relay", "operator-control")
        self.agent.sync()
        remote_head = git(self.seed, "rev-parse", "HEAD")
        self.assertEqual(git(self.control, "rev-parse", "HEAD"), remote_head)
        git(self.control, "commit", "--allow-empty", "-m", "unconfirmed local request")
        local_head = git(self.control, "rev-parse", "HEAD")
        with patch.object(self.agent, "git", wraps=self.agent.git) as spy:
            with self.assertRaisesRegex(OperatorError, "local-only"):
                self.agent.sync()
        self.assertNotIn("push", self.commands(spy))
        self.assertNotIn("rebase", self.commands(spy))
        self.assertEqual(git(self.control, "rev-parse", "HEAD"), local_head)
        self.assertEqual(git(self.bare, "rev-parse", "operator-control"), remote_head)

    def test_isolated_staging_after_sync_is_left_alone(self):
        self.agent.policy["allowed_operations"] = ["isolated_patch"]
        base = git(self.bare, "rev-parse", "operator-control")
        target = Path("automation/do_again/agent_status.json")
        sync = self.agent.sync

        def concurrent_staging():
            confirmed = sync()
            (self.control / "foreign.txt").write_text("other work\n")
            git(self.control, "add", "foreign.txt")
            return confirmed

        with patch.object(self.agent, "sync", side_effect=concurrent_staging), self.assertRaises(OperatorError):
            self.agent.publish_json(target, {"state": "ready"}, "isolated status")
        self.assertEqual(git(self.bare, "rev-parse", "operator-control"), base)
        self.assertEqual(git(self.control, "diff", "--cached", "--name-only"), "foreign.txt")
        self.assertFalse((self.control / target).exists())

    def test_isolated_push_cannot_publish_a_concurrent_local_commit(self):
        self.agent.policy["allowed_operations"] = ["isolated_patch"]
        self.check_status_publication_during_local_commit()

    def test_ordinary_status_preserves_a_concurrent_local_commit(self):
        self.check_status_publication_during_local_commit()

    def check_status_publication_during_local_commit(self):
        base = git(self.bare, "rev-parse", "operator-control")
        target = Path("automation/do_again/agent_status.json")
        run = self.agent.git

        def race(*args, **kwargs):
            if args[0] == "push":
                (self.control / "foreign.txt").write_text("local only\n")
                git(self.control, "add", "foreign.txt")
                git(self.control, "commit", "-qm", "unrelated commit")
            return run(*args, **kwargs)

        with patch.object(self.agent, "git", side_effect=race) as spy, self.assertRaises(OperatorError):
            self.agent.publish_json(target, {"state": "ready"}, "agent status")
        remote = git(self.bare, "rev-parse", "operator-control")
        self.assertEqual(git(self.bare, "rev-parse", remote + "^"), base)
        self.assertEqual(git(self.bare, "diff", "--name-only", base, remote), target.as_posix())
        self.assertEqual(json.loads(git(self.bare, "show", f"{remote}:{target.as_posix()}")), {"state": "ready"})
        self.assertEqual(git(self.control, "log", "-1", "--format=%s"), "unrelated commit")
        self.assertEqual((self.control / "foreign.txt").read_text(), "local only\n")
        self.assertNotIn("reset", self.commands(spy))
        self.assertEqual(self.commands(spy).count("push"), 1)

    def test_lost_isolated_push_response_is_proved_from_remote_without_second_push(self):
        self.agent.policy["allowed_operations"] = ["isolated_patch"]
        run = self.agent.git

        def lose_response(*args, **kwargs):
            result = run(*args, **kwargs)
            if args[0] == "push":
                raise subprocess.TimeoutExpired("git push", timeout=90)
            return result

        path = Path("automation/do_again/agent_status.json")
        with patch.object(self.agent, "git", side_effect=lose_response) as spy:
            self.agent.publish_json(path, {"state": "ready"}, "isolated status")
            self.agent.publish_json(path, {"state": "ready"}, "isolated status")
        self.assertEqual(self.commands(spy).count("push"), 1)
        self.assertEqual(git(self.control, "rev-parse", "HEAD"), git(self.bare, "rev-parse", "operator-control"))
        self.assertEqual(json.loads((self.control / path).read_bytes()), {"state": "ready"})

    def test_isolated_claim_loser_observes_winner_without_reset_or_retry(self):
        self.agent.policy["allowed_operations"] = ["isolated_patch"]
        rid = "isolated-" + "a" * 24
        request = dict(request_id=rid, operation="isolated_patch", schema_version=1, args={"manifest": {}})
        queued = Path("automation/do_again/requests") / (rid + ".json")
        atomic_json(self.seed / queued, request)
        git(self.seed, "add", str(queued))
        git(self.seed, "commit", "-qm", "queue request")
        git(self.seed, "push", "relay", "operator-control")
        claim = self.agent.claim_relative(rid)
        winner = dict(schema_version=1, request_id=rid, request_fingerprint=request_fingerprint(request),
                      agent_instance_id="winner", host="fixture", pid=123, claimed_at_utc=utc_now().isoformat())
        run = self.agent.git

        def race(*args, **kwargs):
            if args[0] == "push":
                atomic_json(self.seed / claim, winner)
                git(self.seed, "add", str(claim))
                git(self.seed, "commit", "-qm", "rival claim")
                git(self.seed, "push", "relay", "operator-control")
            return run(*args, **kwargs)

        with patch.object(self.agent, "git", side_effect=race) as spy:
            self.assertFalse(self.agent.acquire_remote_claim(request))
        self.assertEqual(self.agent.claim_payload(rid), winner)
        self.assertEqual(git(self.control, "rev-parse", "HEAD"), git(self.seed, "rev-parse", "HEAD"))
        self.assertNotIn("reset", self.commands(spy))
        self.assertEqual(self.commands(spy).count("push"), 1)

    def test_idle_sort_reuses_only_timestamps_and_execution_reopens_the_request(self):
        request, head = self.queued_status()
        path = self.agent.requests_dir / (request["request_id"] + ".json")
        with patch.object(self.agent, "_request_bytes", wraps=self.agent._request_bytes) as reads:
            self.assertEqual(self.agent.request_paths(), [path])
            self.assertEqual(self.agent.request_paths(), [path])
            reads.assert_called_once_with(path)
            git(self.seed, "commit", "--allow-empty", "-qm", "advance")
            git(self.seed, "push", "relay", "operator-control")
            self.agent.sync()
            self.assertNotEqual(self.agent.synced_control_head(), head)
            self.assertEqual(self.agent.request_paths(), [path])
            self.assertEqual(reads.call_count, 2)
            atomic_json(path, dict(request, issued_at_utc=utc_now().isoformat(), operation="changed"))
            self.assertEqual(self.agent.request_paths(), [path])
            self.assertEqual(reads.call_count, 3)
            with self.assertRaisesRegex(OperatorError, "scoped request fingerprint mismatch"):
                self.agent.process_path(path, expected_fingerprint=request_fingerprint(request))
            self.assertEqual(reads.call_count, 4)
        self.assertFalse(self.agent.ledger_path(request["request_id"]).exists())

    def test_idle_sync_skips_fetch_and_push(self):
        with patch.object(self.agent, "git", wraps=self.agent.git) as spy:
            self.agent.sync()
        commands = self.commands(spy)
        self.assertIn("ls-remote", commands)
        self.assertNotIn("fetch", commands)
        self.assertNotIn("push", commands)

    def test_remote_changes_fetch_without_noop_push(self):
        (self.seed / "update.txt").write_text("remote update\n", encoding="utf-8")
        git(self.seed, "add", "update.txt")
        git(self.seed, "commit", "-m", "remote update")
        git(self.seed, "push", "relay", "operator-control")
        with patch.object(self.agent, "git", wraps=self.agent.git) as spy:
            self.agent.sync()
        commands = self.commands(spy)
        self.assertIn("fetch", commands)
        self.assertNotIn("push", commands)
        self.assertEqual((self.control / "update.txt").read_text(), "remote update\n")

    def test_unpushed_local_commit_is_published(self):
        (self.control / "local.txt").write_text("local update\n", encoding="utf-8")
        git(self.control, "add", "local.txt")
        git(self.control, "commit", "-m", "local update")
        with patch.object(self.agent, "git", wraps=self.agent.git) as spy:
            self.agent.sync()
        self.assertIn("push", self.commands(spy))
        self.assertEqual(
            subprocess.run(
                ["git", f"--git-dir={self.bare}", "show", "operator-control:local.txt"],
                check=True,
                capture_output=True,
                text=True,
            ).stdout,
            "local update\n",
        )

    def test_explicit_sync_cannot_recreate_a_branch_deleted_during_publication(self):
        base = git(self.control, "rev-parse", "HEAD")
        git(self.control, "commit", "--allow-empty", "-qm", "local work")
        local = git(self.control, "rev-parse", "HEAD")
        ref = "refs/heads/operator-control"
        run = self.agent.git

        def remove_branch(*args, **kwargs):
            if args[0] == "push":
                git(self.bare, "update-ref", "-d", ref, base)
            return run(*args, **kwargs)

        with patch.object(self.agent, "git", side_effect=remove_branch) as calls, self.assertRaises(OperatorError):
            self.agent.sync()
        self.assertEqual(self.commands(calls).count("push"), 1)
        self.assertEqual(git(self.bare, "for-each-ref", ref), "")
        self.assertEqual(git(self.control, "rev-parse", "HEAD"), local)

    def test_explicit_sync_requires_reconciliation_on_divergence(self):
        git(self.control, "commit", "--allow-empty", "-qm", "local work")
        local = git(self.control, "rev-parse", "HEAD")
        git(self.seed, "commit", "--allow-empty", "-qm", "concurrent remote work")
        git(self.seed, "push", "relay", "operator-control")
        with patch.object(self.agent, "git", wraps=self.agent.git) as spy:
            with self.assertRaisesRegex(OperatorError, "local-only"):
                self.agent.sync()
        self.assertTrue({"push", "reset", "rebase"}.isdisjoint(self.commands(spy)))
        self.assertEqual(git(self.control, "rev-parse", "HEAD"), local)
        self.assertEqual(git(self.bare, "rev-parse", "operator-control"), git(self.seed, "rev-parse", "HEAD"))

    def test_explicit_sync_pushes_only_the_selected_commit_even_if_head_changes(self):
        git(self.control, "commit", "--allow-empty", "-qm", "first change")
        git(self.control, "commit", "--allow-empty", "-qm", "intended publication")
        selected = git(self.control, "rev-parse", "HEAD")
        run = self.agent.git

        def race(*args, **kwargs):
            if args[0] == "push":
                git(self.control, "commit", "--allow-empty", "-qm", "later work")
                git(self.control, "update-ref", "refs/heads/" + selected, "HEAD")
            return run(*args, **kwargs)

        with patch.object(self.agent, "git", side_effect=race) as spy, self.assertRaisesRegex(OperatorError, "changed"):
            self.agent.sync()
        self.assertEqual(self.commands(spy).count("push"), 1)
        self.assertEqual(git(self.control, "rev-parse", "HEAD^"), selected)
        self.assertEqual(git(self.bare, "rev-parse", "operator-control"), selected)

    def test_publish_uses_configured_remote(self):
        self.agent.publish_json(Path("automation/do_again/agent_status.json"), {"state": "ready"}, "ready")
        result = subprocess.run(
            ["git", f"--git-dir={self.bare}", "show", "operator-control:automation/do_again/agent_status.json"],
            check=True,
            capture_output=True,
            text=True,
        )
        self.assertIn('"state": "ready"', result.stdout)


if __name__ == "__main__":
    unittest.main()

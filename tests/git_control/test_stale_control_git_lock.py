from __future__ import annotations

from do_again.core.executor import LocalExecutor

import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from do_again.core.agent import Agent
from do_again.core.schema import OperatorError, atomic_json


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True).stdout.strip()


@unittest.skipUnless(sys.platform in {"darwin", "linux"}, "Linux/macOS guarded git lock recovery")
class StaleGitLockTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.repo = root / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-b", "main")
        git(self.repo, "config", "user.name", "Lock Test")
        git(self.repo, "config", "user.email", "lock@example.invalid")
        (self.repo / "a.txt").write_text("base\n")
        git(self.repo, "add", "a.txt")
        git(self.repo, "commit", "-m", "base")
        self.control = root / "control"
        git(self.repo, "worktree", "add", "-b", "operator-control", str(self.control))
        self.policy = root / "policy.json"
        atomic_json(self.policy, {"schema_version": 1})
        self.agent = Agent(repo=self.repo, control_worktree=self.control, branch="operator-control",
                           policy_path=self.policy, state_dir=root/"state", executor=LocalExecutor(repo=self.repo, policy_path=self.policy, state_dir=root/"state"), )
        self.lock = Path(git(self.control, "rev-parse", "--git-path", "index.lock")).resolve()
        (self.control / "pending.txt").write_text("pending\n")

    def make_lock(self, age=650, content=b""):
        self.lock.write_bytes(content)
        t = time.time() - age
        os.utime(self.lock, (t, t))

    def mocked_checks(self, *, owner=False, git_active=False, warning="", processes=None, change=None):
        original = subprocess.run
        def invoke(args, *a, **kw):
            if Path(args[0]).name == "lsof":
                self.assertEqual(args, ["/usr/sbin/lsof", "-n", "-P", "-Fp", "--", str(self.lock)])
                return subprocess.CompletedProcess(args, 0 if owner else 1, "p123\n" if owner else "", warning)
            if args[0] == "ps":
                self.assertEqual(args, ["ps", "-axo", "pid=,comm="])
                if change:
                    change()
                rows = f"{os.getpid()} /usr/bin/python3\n" if processes is None else processes
                if git_active:
                    rows += "123 /usr/bin/git\n"
                return subprocess.CompletedProcess(args, 0, rows, "")
            return original(args, *a, **kw)
        return patch("do_again.core.agent.subprocess.run", side_effect=invoke)

    def test_old_unowned_worktree_index_lock_is_removed_and_command_retried_once(self):
        self.make_lock()
        with patch("do_again.core.agent.shutil.which", return_value="/usr/sbin/lsof"), self.mocked_checks(), \
                patch.object(self.agent, "git", wraps=self.agent.git) as commands:
            self.agent.require_git("add", "pending.txt")
        self.assertEqual(sum(call.args == ("add", "pending.txt") for call in commands.call_args_list), 2)
        self.assertFalse(self.lock.exists())
        self.assertIn("pending.txt", git(self.control, "diff", "--cached", "--name-only"))
        evidence = self.agent.state_dir/"stale_git_lock_recovery.json"
        self.assertTrue(evidence.exists())
        self.assertIn("orphaned_control_index_lock", evidence.read_text())

    def test_new_lock_is_never_deleted(self):
        self.make_lock(age=20)
        with patch("do_again.core.agent.shutil.which", return_value="/usr/sbin/lsof"), self.mocked_checks():
            with self.assertRaises(OperatorError):
                self.agent.require_git("add", "pending.txt")
        self.assertTrue(self.lock.exists())

    def test_owned_lock_is_never_deleted(self):
        self.make_lock()
        with patch("do_again.core.agent.shutil.which", return_value="/usr/sbin/lsof"), self.mocked_checks(owner=True):
            with self.assertRaises(OperatorError):
                self.agent.require_git("add", "pending.txt")
        self.assertTrue(self.lock.exists())

    def test_git_activity_prevents_deletion_without_inspecting_arguments(self):
        self.make_lock()
        with patch("do_again.core.agent.shutil.which", return_value="/usr/sbin/lsof"), self.mocked_checks(git_active=True):
            with self.assertRaises(OperatorError):
                self.agent.require_git("add", "pending.txt")
        self.assertTrue(self.lock.exists())

    def assert_preserved(self, **options):
        with patch("do_again.core.agent.shutil.which", return_value="/usr/sbin/lsof"), self.mocked_checks(**options):
            self.assertFalse(self.agent._recover_stale_index_lock(f"'{self.lock}': File exists"))
        self.assertTrue(self.lock.exists())
        self.assertFalse((self.agent.state_dir / "stale_git_lock_recovery.json").exists())

    def test_partial_owner_and_process_observations_cannot_clear_lock(self):
        self.make_lock()
        self.assert_preserved(warning="ownership scan incomplete")
        for rows in ("", f"{os.getpid()+1} /usr/bin/sh\n", f"{os.getpid()} python\npartial\n",
                     f"{os.getpid()} python\n123 git-fetch\n"):
            with self.subTest(rows=rows):
                self.assert_preserved(processes=rows)

    def test_unowned_multi_link_and_symbolic_locks_are_preserved(self):
        self.make_lock()
        with patch("do_again.core.agent.os.geteuid", return_value=os.geteuid() + 1):
            self.assert_preserved()
        other = self.lock.with_name("other")
        os.link(self.lock, other)
        self.assert_preserved()
        self.lock.unlink()
        self.lock.symlink_to(other)
        self.assert_preserved()
        self.assertTrue(self.lock.is_symlink())

    def test_lock_identity_change_during_ownership_probe_is_not_recovered(self):
        self.make_lock()
        self.assert_preserved(change=lambda: self.lock.chmod(self.lock.stat().st_mode ^ 0o100))

        def substitute():
            original = self.lock.rename(self.lock.with_name("orphan"))
            self.lock.symlink_to(original)

        self.assert_preserved(change=substitute)
        self.assertTrue(self.lock.is_symlink())

    def test_nonempty_lock_is_never_deleted(self):
        self.make_lock(content=b"active data")
        with patch("do_again.core.agent.shutil.which", return_value="/usr/sbin/lsof"), self.mocked_checks():
            with self.assertRaises(OperatorError):
                self.agent.require_git("add", "pending.txt")
        self.assertTrue(self.lock.exists())

    def test_unrelated_git_errors_do_not_delete_lock(self):
        self.make_lock()
        with patch("do_again.core.agent.shutil.which", return_value="/usr/sbin/lsof"), self.mocked_checks():
            self.assertFalse(self.agent._recover_stale_index_lock("'/different/index.lock': File exists"))
            with self.assertRaises(OperatorError):
                self.agent.require_git("rev-parse", "ref-does-not-exist")
        self.assertTrue(self.lock.exists())

    def test_unknown_ownership_checker_fails_closed(self):
        self.make_lock()
        with patch("do_again.core.agent.shutil.which", return_value=None):
            with self.assertRaises(OperatorError):
                self.agent.require_git("add", "pending.txt")
        self.assertTrue(self.lock.exists())


if __name__ == "__main__":
    unittest.main()

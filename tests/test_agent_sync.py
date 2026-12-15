from __future__ import annotations

from do_again.core.executor import LocalExecutor

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from do_again.core.agent import Agent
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
            executor=LocalExecutor(repo=self.seed, policy_path=self.policy, state_dir=root / "state"),
        )

    def commands(self, spy):
        return [call.args[0] for call in spy.call_args_list]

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
            self.agent.publish_json(target, {"state": "ready"}, "isolated status")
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

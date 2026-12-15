from __future__ import annotations

from do_again.core.executor import LocalExecutor

import json
import subprocess
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch
from datetime import timedelta
from pathlib import Path

from do_again.core.agent import Agent
from do_again.core.schema import OperatorError, atomic_json, request_fingerprint, utc_now


def git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(cwd), *args],
        check=True,
        text=True,
        capture_output=True,
    )


class IsolatedControlEvidenceTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        policy = self.root / "policy.json"
        atomic_json(policy, {"allowed_operations": ["isolated_patch"]})
        self.agent = Agent(repo=self.root, control_worktree=self.root / "control",
                           branch="isolated", policy_path=policy, state_dir=self.root / "state", executor=Mock())
        self.agent.sync = Mock()
        self.agent.git = Mock(side_effect=AssertionError("no publication expected"))
        self.rid = "isolated-" + "a" * 24
        self.request = dict(schema_version=1, operation="isolated_patch", request_id=self.rid,
                            args={"manifest": {}}, issued_at_utc=utc_now().isoformat(),
                            expires_at_utc=(utc_now() + timedelta(minutes=5)).isoformat())
        self.request_path = self.agent.requests_dir / f"{self.rid}.json"
        self.claim_path = self.agent.claims_dir / self.request_path.name
        self.receipt_path = self.agent.receipts_dir / self.request_path.name
        atomic_json(self.request_path, self.request)
        self.receipt = self.agent.make_receipt(request=self.request, state="blocked",
                                                started_at=utc_now().isoformat(), error="fixture")

    def test_invalid_request_claim_or_receipt_never_means_absent(self):
        for path in (self.request_path, self.claim_path, self.receipt_path):
            path.parent.mkdir(exist_ok=True)
            for malformed in (b"", b"{", b"[]", b'{"state":"blocked","state":"succeeded"}',
                              b'{"bad": NaN}', b"{}", b'{"schema_version":1,"request_id":"unrelated"}'):
                with self.subTest(path=path.parent.name, malformed=malformed):
                    path.write_bytes(malformed)
                    with self.assertRaises(OperatorError):
                        self.agent.process_path(self.request_path)
                    self.assertEqual(path.read_bytes(), malformed)
            path.unlink()
            atomic_json(self.request_path, self.request)
        self.agent.executor.execute.assert_not_called()
        self.agent.git.assert_not_called()

    def test_indirect_or_oversized_evidence_never_allows_a_claim(self):
        self.receipt_path.parent.mkdir()
        with self.receipt_path.open("wb") as stream:
            stream.truncate(1_048_577)
        with self.assertRaises(OperatorError):
            self.agent.receipt_exists(self.rid)
        self.receipt_path.unlink()
        direct = self.root / "original"
        (self.agent.control_worktree / "automation").rename(direct)
        try:
            (self.agent.control_worktree / "automation").symlink_to(direct, target_is_directory=True)
        except OSError:
            self.skipTest("symlink creation unavailable")
        for read in (self.agent.receipt_payload, self.agent.claim_payload):
            with self.assertRaisesRegex(OperatorError, "indirect"):
                read(self.rid)
        with self.assertRaisesRegex(OperatorError, "indirect"):
            self.agent.process_path(self.request_path)
        self.agent.executor.execute.assert_not_called()

    def test_claim_refresh_rechecks_request_and_observes_late_receipt(self):
        self.agent.sync.side_effect = lambda: atomic_json(self.request_path, dict(self.request, expected={}))
        with self.assertRaisesRegex(OperatorError, "changed before claim"):
            self.agent.acquire_remote_claim(self.request)
        atomic_json(self.request_path, self.request)
        self.agent.sync.side_effect = lambda: atomic_json(self.receipt_path, self.receipt)
        self.assertFalse(self.agent.acquire_remote_claim(self.request))
        self.assertFalse(self.claim_path.exists())
        self.assertEqual(self.agent.receipt_payload(self.rid), self.receipt)

    def test_publication_cannot_overwrite_changed_or_malformed_evidence(self):
        atomic_json(self.receipt_path, self.receipt)
        self.agent.publish_receipt(self.receipt)
        with patch("do_again.core.agent.time.sleep"), self.assertRaises(OperatorError):
            self.agent.publish_receipt(dict(self.receipt, state="failed"))
        self.assertEqual(self.agent.receipt_payload(self.rid), self.receipt)
        self.receipt_path.write_bytes(b"{")
        with patch("do_again.core.agent.time.sleep"), self.assertRaises(OperatorError):
            self.agent.publish_receipt(self.receipt)
        self.assertEqual(self.receipt_path.read_bytes(), b"{")
        self.agent.git.assert_not_called()

    def test_malformed_claim_cannot_impersonate_current_agent(self):
        partial = dict(schema_version=1, request_id=self.rid, agent_instance_id=self.agent.instance_id,
                       request_fingerprint=request_fingerprint(self.request))
        atomic_json(self.claim_path, partial)
        with self.assertRaisesRegex(OperatorError, "invalid isolated claim"):
            self.agent.acquire_remote_claim(self.request)
        self.agent.policy["allowed_operations"] = ["status"]
        self.assertEqual(self.agent.claim_payload(self.rid), partial)


class DistributedClaimTests(unittest.TestCase):
    def test_two_control_worktrees_execute_one_request_once(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            repo.mkdir()
            git(repo, "init", "-b", "main")
            git(repo, "config", "user.name", "Test")
            git(repo, "config", "user.email", "test@example.invalid")
            (repo / "README.md").write_text("test\n", encoding="utf-8")
            git(repo, "add", "README.md")
            git(repo, "commit", "-m", "initial")

            bare = root / "control.git"
            subprocess.run(
                ["git", "init", "--bare", str(bare)],
                check=True,
                text=True,
                capture_output=True,
            )
            seed = root / "seed"
            seed.mkdir()
            git(seed, "init", "-b", "operator-control")
            git(seed, "config", "user.name", "Test")
            git(seed, "config", "user.email", "test@example.invalid")
            request_dir = seed / "automation/do_again/requests"
            request_dir.mkdir(parents=True)
            now = utc_now()
            request = {
                "schema_version": 1,
                "request_id": "distributed-claim-0001",
                "operation": "status",
                "issued_at_utc": now.isoformat(),
                "expires_at_utc": (now + timedelta(minutes=20)).isoformat(),
                "args": {},
                "expected": {},
                "limits": {},
            }
            request_path = request_dir / "distributed-claim-0001.json"
            atomic_json(request_path, request)
            git(seed, "add", ".")
            git(seed, "commit", "-m", "request")
            git(seed, "remote", "add", "origin", str(bare))
            git(seed, "push", "-u", "origin", "operator-control")

            controls = []
            for name in ("a", "b"):
                control = root / f"control-{name}"
                subprocess.run(
                    [
                        "git",
                        "clone",
                        "--branch",
                        "operator-control",
                        str(bare),
                        str(control),
                    ],
                    check=True,
                    text=True,
                    capture_output=True,
                )
                git(control, "config", "user.name", "Test")
                git(control, "config", "user.email", "test@example.invalid")
                controls.append(control)

            policy = root / "policy.json"
            atomic_json(
                policy,
                {
                    "schema_version": 1,
                    "max_request_ttl_seconds": 3600,
                    "max_future_skew_seconds": 300,
                    "allowed_operations": ["status"],
                    "approved_cwd_roots": [str(repo)],
                    "read_roots": [str(repo)],
                },
            )
            agents = [
                Agent(
                    repo=repo,
                    control_worktree=control,
                    branch="operator-control",
                    remote="origin",
                    policy_path=policy,
                    state_dir=root / f"state-{index}",
                    executor=LocalExecutor(repo=repo, policy_path=policy, state_dir=root / f"state-{index}"),
                )
                for index, control in enumerate(controls)
            ]

            executions: list[int] = []
            execution_lock = threading.Lock()

            def execute(_request):
                with execution_lock:
                    executions.append(1)
                time.sleep(0.25)
                return {"result": {"returncode": 0}}

            for agent in agents:
                agent.executor.execute = execute
                agent.publish_receipt = lambda receipt: None
                agent.publish_status = lambda *args, **kwargs: None

            threads = [
                threading.Thread(
                    target=agent.process_path,
                    args=(
                        control
                        / "automation/do_again/requests/distributed-claim-0001.json",
                    ),
                )
                for agent, control in zip(agents, controls)
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()

            self.assertEqual(executions, [1])
            claim = subprocess.run(
                [
                    "git",
                    f"--git-dir={bare}",
                    "show",
                    "operator-control:automation/do_again/claims/distributed-claim-0001.json",
                ],
                check=True,
                text=True,
                capture_output=True,
            ).stdout
            value = json.loads(claim)
            self.assertEqual(
                value["request_fingerprint"],
                agents[0].claim_payload("distributed-claim-0001")[
                    "request_fingerprint"
                ]
                if agents[0].claim_payload("distributed-claim-0001")
                else agents[1].claim_payload("distributed-claim-0001")[
                    "request_fingerprint"
                ],
            )


if __name__ == "__main__":
    unittest.main()

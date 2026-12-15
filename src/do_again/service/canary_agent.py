"""Only the reviewed request may be claimed. A disconnected or divergent tip is unresolved."""
from __future__ import annotations

import json
from pathlib import Path

from ..core import read_canary
from ..core.agent import Agent
from ..core.broker_executor import BrokerExecutor
from ..core.control import _git_lines
from ..core.persistence import reserve_bytes
from ..core.schema import OperatorError, canonical_json, request_fingerprint
from ..supervisor import admission
from ..supervisor.macos_client import broker_request


def ordinary_file(path: Path, limit: int = 16384) -> bytes:
    if path.is_symlink() or path.parent.is_symlink() or not path.is_file() or path.stat().st_nlink != 1:
        raise OperatorError("unsafe canary evidence path")
    with path.open("rb") as stream:
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise OperatorError("oversize canary evidence")
    return data


def exact_json(path: Path, row: dict) -> None:
    if path.exists() or path.is_symlink():
        if ordinary_file(path) != canonical_json(row) + b"\n":
            raise OperatorError("canary evidence conflicts with the original record")
    else:
        reserve_bytes(path, canonical_json(row) + b"\n")


def fixture_head(repo: Path) -> str:
    read_canary.expected_result(ordinary_file(repo / read_canary.NAME, len(read_canary.DATA)))
    rows = _git_lines(repo, "rev-parse", "--show-toplevel", "HEAD")
    if (len(rows) != 2 or Path(rows[0]).resolve() != repo.resolve()
            or _git_lines(repo, "rev-parse", f"{rows[1]}^{{tree}}") != [read_canary.TREE]
            or _git_lines(repo, "branch", "--show-current") != ["main"]
            or _git_lines(repo, "--no-optional-locks", "-c", "core.fsmonitor=false", "status",
                          "--porcelain", "--untracked-files=normal", "--ignore-submodules=none")):
        raise OperatorError("canary requires the exact clean one-file main tree")
    return rows[1]


class CanaryExecutor(BrokerExecutor):
    def __init__(self, layout, scope: tuple[str, str], status: dict):
        super().__init__(repo=layout.repo, policy_path=layout.policy_path, state_dir=layout.state_dir)
        self.scope = scope
        self.status = status

    def check_authority(self) -> None:
        if admission.require_active(self.repo, timeout=3.0, canary=self.scope) != self.status:
            raise OperatorError("canary execution authority changed")

    def reserve_notice(self, reservation: str) -> None:
        self.check_authority()
        packet = {"operation": "reserve_canary_notice", "request_fingerprint": self.scope[1],
                  "goal_revision": self.status["goal_revision"], "reservation_sha256": reservation}
        if broker_request(self.repo, packet, timeout=3.0) != {"reserved": reservation}:
            raise OperatorError("missing durable canary reservation")

    def execute(self, request: dict) -> dict:
        read_canary.validate(request, *self.scope)
        self.check_authority()
        if "read_file" not in self.policy.get("allowed_operations", []):
            raise OperatorError("policy does not allow the read-only fixture")
        packet = {
            "operation": "canary_read", "request": request, "request_fingerprint": self.scope[1],
            "expected_epoch": self.status["epoch"], "goal_revision": self.status["goal_revision"],
        }
        result = broker_request(self.repo, packet, timeout=30.0)
        self.check_authority()
        if result != read_canary.expected_result(read_canary.DATA):
            raise OperatorError("unexpected canary result")
        return {"operation": "read_file", "request_fingerprint": self.scope[1], "result": result,
                "authority_before": self.status["authority"], "authority_after": self.status["authority"]}


class CanaryAgent(Agent):
    def __init__(self, layout, scope: tuple[str, str], status: dict):
        super().__init__(repo=layout.repo, control_worktree=layout.control_worktree, branch=layout.branch,
                         remote=layout.remote, policy_path=layout.policy_path, state_dir=layout.state_dir,
                         executor=CanaryExecutor(layout, scope, status))
        self.scope = scope
        self.history = self.state_dir / "read-canary"
        self.request_path = self.requests_dir / (scope[0] + ".json")
        self.request = json.loads(ordinary_file(self.request_path))
        read_canary.validate(self.request, *scope, fresh=False)
        if ("read_file" not in self.policy.get("allowed_operations", [])
                or self.policy.get("max_request_ttl_seconds", 3600) < 300
                or self.policy.get("absolute_timeout_seconds", 3600) < 30):
            raise OperatorError("the existing policy does not admit this fixture")

    def _committed(self, path: Path) -> dict:
        ref = "HEAD:" + path.relative_to(self.control_worktree).as_posix()
        if int(self.require_git("cat-file", "-s", ref)) > 16384:
            raise OperatorError("oversize control evidence")
        saved = json.loads(self.require_git("show", ref))
        if canonical_json(saved) != canonical_json(json.loads(ordinary_file(path))):
            raise OperatorError("canary evidence differs from the committed branch")
        return saved

    def _check_control_branch(self) -> None:
        if ("fixture" in self.executor.status
                and self.require_git("branch", "--show-current").strip() != self.branch):
            raise OperatorError("fixture control branch differs")

    def _require_remote_tip(self, head: str) -> None:
        ref = "refs/heads/" + self.branch
        if self.require_git("ls-remote", "--heads", self.remote, ref, timeout=10).strip() != head + "\t" + ref:
            raise OperatorError("canary requires the independently verified remote tip")

    def sync(self) -> None:
        self._pinned_head()

    def _pinned_head(self) -> str:
        self.executor.check_authority()
        if self.require_git("status", "--porcelain").strip():
            raise OperatorError("canary control checkout is dirty")
        head = self.require_git("rev-parse", "HEAD").strip()
        self._require_remote_tip(head)
        rid, fingerprint = self.scope
        if "fixture" in self.executor.status:
            approved = self.executor.status["fixture"]["control_tip"]
            self._check_control_branch()
            if self.require_git("ls-remote", "--heads", self.remote, "refs/heads/main", timeout=10).strip() != (
                    read_canary.HEAD + "\trefs/heads/main"):
                raise OperatorError("fixture main changed")
            self.require_git("merge-base", "--is-ancestor", approved, head)
            paths = [self.claim_relative(rid), self.receipt_relative(rid)]
            commits = self.require_git("rev-list", "--reverse", "--parents", approved+".."+head).splitlines()
            if (len(commits) > 2 or self.require_git("rev-list", "--parents", "-n", "1", approved).strip() != approved
                    or self.require_git("ls-tree", "-r", "--name-only", approved).splitlines()
                    != [self.request_path.relative_to(self.control_worktree).as_posix()]
                    or ordinary_file(self.request_path) != canonical_json(self.request) + b"\n"):
                raise OperatorError("fixture control history diverged")
            prior = approved
            for index, line in enumerate(commits):
                sha, *parents = line.split()
                diff = self.require_git("diff", "--no-renames", "--name-status", prior, sha).splitlines()
                if parents != [prior] or diff != ["A\t" + paths[index].as_posix()]:
                    raise OperatorError("expected a single claim then a single receipt")
                prior = sha
        cancellation = self.control_worktree / self.cancellation_relative(rid)
        if (cancellation.exists() or cancellation.is_symlink()
                or request_fingerprint(self._committed(self.request_path)) != fingerprint):
            raise OperatorError("canary was cancelled or its request changed")
        return head

    def _check_publication(self, base: str, relative: Path, value: dict) -> None:
        if ((value.get("request_id"), value.get("request_fingerprint")) != self.scope
                or self._pinned_head() != base):
            raise OperatorError("canary publication differs from its approved request")
        if relative == self.receipt_relative(self.scope[0]):
            self._checked_terminal(value)
        elif relative != self.claim_relative(self.scope[0]) or value.get("agent_instance_id") != self.instance_id:
            raise OperatorError("canary can only publish its exact claim and terminal receipt")
        self._require_clean_head(base)

    def _observe_publication(self, base: str, commit: str, relative: Path) -> str:
        self.executor.check_authority()
        self._require_remote_tip(commit)
        if (relative not in (self.claim_relative(self.scope[0]), self.receipt_relative(self.scope[0]))
                or self.require_git("rev-list", "--parents", "-1", commit).split() != [commit, base]
                or self.require_git("diff", "--no-renames", "--name-status", base, commit).splitlines()
                != ["A\t" + relative.as_posix()]):
            raise OperatorError("canary publication history diverged")
        self._check_control_branch()
        self._fast_forward(base, commit)
        if self._pinned_head() != commit:
            raise OperatorError("canary publication tip changed")
        return commit

    def publish_status(self, state: str, **extra) -> None:
        return

    def publish_json(self, relative: Path, value: dict, message: str) -> None:
        if relative != self.receipt_relative(self.scope[0]):
            raise OperatorError("canary cannot publish unrelated state")
        super().publish_json(relative, value, message)

    def write_ledger(self, request_id: str, value: dict) -> None:
        if (request_id, value.get("request_fingerprint")) != self.scope:
            raise OperatorError("canary ledger identity mismatch")
        if value.get("state") == "started":
            reserve_bytes(self.history / "started.json", canonical_json(value) + b"\n")
        super().write_ledger(request_id, value)

    def terminal(self) -> dict:
        self.sync()
        return self._checked_terminal(self._committed(self.control_worktree / self.receipt_relative(self.scope[0])))

    def _checked_terminal(self, receipt: dict) -> dict:
        rid, fingerprint = self.scope
        claim = self._committed(self.control_worktree / self.claim_relative(rid))
        started = json.loads(ordinary_file(self.history / "started.json"))
        ledger = json.loads(ordinary_file(self.ledger_path(rid)))
        payload = receipt.get("result")
        actor = started.get("agent_instance_id")
        if (not actor or started.get("state") != "started" or ledger.get("state") != "terminal"
                or canonical_json(ledger.get("receipt")) != canonical_json(receipt)
                or any(row.get("request_id") != rid or row.get("agent_instance_id") != actor
                       for row in (claim, receipt))
                or receipt.get("started_at_utc") != started.get("started_at_utc")
                or receipt.get("state") != "succeeded" or receipt.get("operation") != "read_file"
                or not isinstance(payload, dict) or payload.get("operation") != "read_file"
                or any(row.get("request_fingerprint") != fingerprint
                       for row in (claim, started, ledger, receipt, payload))
                or any(payload.get(k) != self.executor.status["authority"]
                       for k in ("authority_before", "authority_after"))
                or payload.get("result") != read_canary.expected_result(read_canary.DATA)):
            raise OperatorError("incomplete canary terminal evidence")
        return receipt

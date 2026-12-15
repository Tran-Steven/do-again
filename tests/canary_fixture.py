from contextlib import nullcontext
from datetime import timedelta
from pathlib import Path
import threading
from types import SimpleNamespace
from unittest.mock import Mock, patch

from do_again.core import read_canary
from do_again.core.schema import request_fingerprint, utc_now
from do_again.supervisor.macos_execution import ExecutionLedger
from do_again.supervisor.macos_server import ProjectBroker


def read_request(head, rid="fixture-read-0001"):
    now = utc_now()
    return {"schema_version": 1, "request_id": rid, "operation": "read_file",
            "issued_at_utc": now.isoformat(), "expires_at_utc": (now + timedelta(minutes=5)).isoformat(),
            "args": {"path": "$REPO/do-again-chat-route.json", "mode": "head", "max_bytes": 53},
            "expected": {"repo_head": head, "repo_branch": "main", "repo_dirty": False},
            "limits": {"timeout_seconds": 30}}


def read_packet(request):
    return {"operation": "canary_read", "request": request, "request_fingerprint": request_fingerprint(request),
            "expected_epoch": 8, "goal_revision": "reviewed"}


def disconnected_broker(test, root: Path, repo: Path, head: str):
    worktree = root / "assigned"
    git = worktree / ".git"
    (git / "refs" / "heads").mkdir(parents=True)
    (git / "HEAD").write_text("ref: refs/heads/main\n")
    (git / "refs" / "heads" / "main").write_text(head + "\n")
    (worktree / read_canary.NAME).write_bytes(read_canary.DATA)
    broker = ProjectBroker.__new__(ProjectBroker)
    broker.config = {"operator_uid": 501, "production_ready": True, "source_sha": "c"*40}
    broker.project = SimpleNamespace(repo=repo, worktree=worktree, key="fixture", uid=802, executables=[])
    broker.registry = Mock()
    broker.registry.status.return_value = {"intent": "active", "epoch": 8, "goal_revision": "reviewed"}
    broker.lock = threading.Lock()
    broker.admission = nullcontext
    broker._verified = Mock(return_value=True)
    broker._probe_blocker = Mock(return_value=None)
    broker.ledger = ExecutionLedger(root / "isolated.sqlite")
    test.enterContext(patch("do_again.supervisor.macos_server.verify_installation"))
    return broker

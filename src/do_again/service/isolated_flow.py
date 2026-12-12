from __future__ import annotations

import json
from pathlib import Path

from ..browser import runtime
from ..core.schema import OperatorError, atomic_json, request_fingerprint, utc_now
from .isolated_cycle import TEST_COMMANDS, _git
from .isolated_planner import (
    _ack_matches_plan, _digest, _execution_context, _pre_dispatch_retry_attempts,
    _read_source, plan_isolated_request,
)
from .isolated_receipts import _load_verified_receipt, _receipt_digest, report_isolated_receipt
from .isolated_worker import create_isolated_worker


def _published_identity(*, repo: Path, state_dir: Path, goal: str, context: str,
                        files: list[str], test_command: list[str]) -> tuple[str, str] | None:
    head, sources = _read_source(repo, files)
    basis = {
        "project": str(repo),
        "head": head,
        "goal": goal.strip(),
        "files": [
            {key: item[key] for key in ("path", "before_sha256")}
            for item in sources
        ],
        "test_command": test_command,
    }
    digest = _digest(basis)
    request_id = "isolated-" + digest[:24]
    journal = state_dir / "planning-intents" / (request_id + ".json")
    if not journal.exists() and not journal.is_symlink():
        return None
    if journal.parent.is_symlink() or journal.is_symlink() or not journal.is_file():
        raise OperatorError("existing planning identity is not an ordinary file")
    try:
        record = json.loads(journal.read_text(encoding="utf-8"))
    except (ValueError, OSError) as exc:
        raise OperatorError("existing planning identity is unreadable") from exc
    if (not isinstance(record, dict) or record.get("request_id") != request_id
            or record.get("execution_context_sha256") != context
            or record.get("source_head") != head
            or record.get("goal_sha256") != digest):
        raise OperatorError("existing planning attempt is incomplete or uncertain")
    if _pre_dispatch_retry_attempts(record) is not None:
        return None
    if record.get("state") not in {"reply_received", "published", "goal_complete"}:
        raise OperatorError("existing planning attempt is incomplete or uncertain")
    return request_id, record["state"]


def _publication(agent, request_id: str, context: str) -> dict:
    """Never use sync() to prove a lost push. It can publish local-only commits."""
    with runtime._file_lock(agent.state_dir / "isolated-planner.lock", timeout=5.0):
        path = agent.state_dir / "planning-intents" / (request_id + ".json")
        if path.is_symlink() or not path.is_file():
            raise OperatorError("planning publication journal is missing or unsafe")
        record = json.loads(path.read_bytes())
        if (record.get("request_id") != request_id or record.get("execution_context_sha256") != context
                or record.get("state") not in {"published", "reply_received"}
                or not record.get("conversation_id") or not record.get("request_fingerprint")):
            raise OperatorError("planning publication is not bound to this execution")
        if record["state"] == "reply_received":
            control = agent.control_worktree
            if _git(control, "status", "--porcelain").stdout.strip():
                raise OperatorError("cannot reconcile dirty control worktree")
            _git(control, "fetch", "--no-tags", agent.remote, "refs/heads/" + agent.branch)
            head = _git(control, "rev-parse", "FETCH_HEAD").stdout.decode().strip()
            _git(control, "merge-base", "--is-ancestor", "HEAD", head)
            ref = head + ":automation/do_again/requests/" + request_id + ".json"
            remote = json.loads(_git(control, "show", ref).stdout)
            if (remote.get("request_id") != request_id or remote.get("operation") != "isolated_patch"
                    or request_fingerprint(remote) != record["request_fingerprint"]):
                raise OperatorError("published request differs from the reserved response")
            record.update(state="published", recovered_publication_head=head,
                          reconciled_at_utc=utc_now().isoformat())
            atomic_json(path, record)
        return record


def run_isolated_once(*, repo: Path, control_worktree: Path,
                      state_dir: Path, branch: str, image: str,
                      goal: str, files: list[str],
                      test_command: list[str],
                      chat_repo: Path | None = None) -> dict:
    if (not isinstance(goal, str) or not 1 <= len(goal.strip()) <= 2000
            or not isinstance(test_command, list)
            or tuple(test_command) not in TEST_COMMANDS):
        raise OperatorError("isolated flow requires an approved goal and fixed test suite")
    repo = Path(repo).resolve()
    state_dir = Path(state_dir).resolve()
    context = _execution_context(control_worktree, branch, image, chat_repo or repo)
    existing = _published_identity(
        repo=repo, state_dir=state_dir, goal=goal, context=context,
        files=files, test_command=test_command)
    if existing is not None and existing[1] == "goal_complete":
        return {
            "state": "model_declared_complete", "request_id": existing[0],
            "chatgpt_acknowledged": False, "production_deployed": False,
            "automatic_merge": False,
        }
    if existing is None:
        planned = plan_isolated_request(
            repo=repo, control_worktree=control_worktree,
            state_dir=state_dir, branch=branch, image=image,
            goal=goal, files=files, test_command=test_command,
            chat_repo=chat_repo)
        request_id = planned["request_id"]
        if planned["state"] == "model_declared_complete":
            return {
                "state": "model_declared_complete", "request_id": request_id,
                "chatgpt_acknowledged": False, "production_deployed": False,
                "automatic_merge": False,
            }
    else:
        request_id = existing[0]
    agent = create_isolated_worker(
        repo=repo, control_worktree=control_worktree,
        state_dir=state_dir, branch=branch, image=image)
    planned = _publication(agent, request_id, context)
    if agent.run(once=True, only_request=(request_id, planned["request_fingerprint"])) != 0:
        raise OperatorError("isolated worker scan failed; do not retry the model send")
    receipt = _load_verified_receipt(agent, request_id)
    if receipt is None:
        return {
            "state": "awaiting_receipt", "request_id": request_id,
            "planning_reused": existing is not None,
            "chatgpt_acknowledged": False, "production_deployed": False,
        }
    if receipt["request_fingerprint"] != planned["request_fingerprint"]:
        raise OperatorError("receipt differs from the reserved response")
    acknowledged = agent.state_dir / "receipt-reports" / (request_id + ".json")
    if acknowledged.parent.is_symlink():
        raise OperatorError("unsafe receipt-report directory")
    if acknowledged.exists() or acknowledged.is_symlink():
        if acknowledged.is_symlink() or not acknowledged.is_file():
            raise OperatorError("existing receipt acknowledgment is unsafe")
        try:
            record = json.loads(acknowledged.read_text(encoding="utf-8"))
        except (ValueError, OSError) as exc:
            raise OperatorError("existing receipt acknowledgment is unreadable") from exc
        if (not isinstance(record, dict)
                or record.get("request_id") != request_id
                or record.get("conversation_id") != planned["conversation_id"]
                or record.get("receipt_sha256") != _receipt_digest(receipt)):
            raise OperatorError("previous receipt delivery outcome is uncertain")
        if record.get("state") == "acknowledged":
            if not _ack_matches_plan(record, planned, receipt):
                raise OperatorError("previous receipt acknowledgment binding is uncertain")
            return {
                "state": "completed" if receipt["state"] == "succeeded" else "failed",
                "request_id": request_id, "receipt_state": receipt["state"],
                "planning_reused": True, "chatgpt_acknowledged": True,
                "production_deployed": False, "automatic_merge": False,
            }
        if _pre_dispatch_retry_attempts(record) is None:
            raise OperatorError("previous receipt delivery outcome is uncertain")
    feedback = report_isolated_receipt(
        repo=repo, control_worktree=control_worktree,
        state_dir=state_dir, branch=branch, image=image,
        request_id=request_id, chat_repo=chat_repo)
    if feedback["state"] != "acknowledged":
        return {
            "state": "awaiting_receipt", "request_id": request_id,
            "planning_reused": existing is not None,
            "chatgpt_acknowledged": False, "production_deployed": False,
        }
    return {
        "state": "completed" if receipt["state"] == "succeeded" else "failed",
        "request_id": request_id, "receipt_state": receipt["state"],
        "planning_reused": existing is not None,
        "chatgpt_acknowledged": True,
        "production_deployed": False, "automatic_merge": False,
    }

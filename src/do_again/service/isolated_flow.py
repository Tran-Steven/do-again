from __future__ import annotations

import json
from pathlib import Path

from ..browser import runtime
from ..core.schema import OperatorError, atomic_json, request_fingerprint, unique_object, utc_now
from .isolated_cycle import _git
from .isolated_planner import (
    _ack_matches_plan, _dispatch_matches, _execution_context, _pre_dispatch_retry_attempts,
    _receipt_digest, plan_isolated_request,
)
from .isolated_receipts import report_isolated_receipt
from ..core.control import read_journal
from .isolated_worker import _load_verified_receipt, create_isolated_worker


def _publication(agent, request_id: str, context: str) -> dict:
    """Never use sync() to prove a lost push. It can publish local-only commits."""
    with runtime._file_lock(agent.state_dir / "isolated-planner.lock", timeout=5.0):
        path = agent.state_dir / "planning-intents" / (request_id + ".json")
        if path.is_symlink() or not path.is_file():
            raise OperatorError("planning publication journal is missing or unsafe")
        record = read_journal(path, "planning publication")
        if (record.get("request_id") != request_id or record.get("execution_context_sha256") != context
                or not _dispatch_matches(record) or record.get("state") not in {"published", "reply_received"}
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
            remote = json.loads(_git(control, "show", ref, limit=1_048_576).stdout, object_pairs_hook=unique_object)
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
                      chat_repo: Path | None = None, _guard=None) -> dict:
    plan = plan_isolated_request(
        repo=repo, control_worktree=control_worktree, state_dir=state_dir,
        branch=branch, image=image, goal=goal, files=files, test_command=test_command,
        chat_repo=chat_repo, _resume=True, _guard=_guard)
    request_id = plan["request_id"]
    reused = plan.get("planning_reused", False)
    if plan["state"] == "model_declared_complete":
        return {
            "state": "model_declared_complete", "request_id": request_id, "planning_reused": reused,
            "chatgpt_acknowledged": False, "production_deployed": False, "automatic_merge": False,
        }
    context = _execution_context(control_worktree, branch, image, chat_repo or repo)
    agent = create_isolated_worker(
        repo=repo, control_worktree=control_worktree,
        state_dir=state_dir, branch=branch, image=image)
    if _guard is not None:
        _guard()
    planned = _publication(agent, request_id, context)
    receipt = _load_verified_receipt(agent, request_id) if reused else None
    acknowledged = agent.state_dir / "receipt-reports" / (request_id + ".json")
    if acknowledged.parent.is_symlink():
        raise OperatorError("unsafe receipt-report directory")
    if receipt is None:
        if acknowledged.exists() or acknowledged.is_symlink():
            raise OperatorError("previous receipt delivery outcome is uncertain")
        if _guard is not None:
            _guard()
        if agent.run(once=True, only_request=(request_id, planned["request_fingerprint"])) != 0:
            raise OperatorError("isolated worker scan failed; do not retry the model send")
        receipt = _load_verified_receipt(agent, request_id)
    if receipt is None:
        return {
            "state": "awaiting_receipt", "request_id": request_id,
            "planning_reused": reused,
            "chatgpt_acknowledged": False, "production_deployed": False,
        }
    if receipt["request_fingerprint"] != planned["request_fingerprint"]:
        raise OperatorError("receipt differs from the reserved response")
    if acknowledged.exists() or acknowledged.is_symlink():
        if acknowledged.is_symlink() or not acknowledged.is_file():
            raise OperatorError("existing receipt acknowledgment is unsafe")
        record = read_journal(acknowledged, "existing receipt acknowledgment")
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
        request_id=request_id, chat_repo=chat_repo, _guard=_guard)
    if feedback["state"] != "acknowledged":
        return {
            "state": "awaiting_receipt", "request_id": request_id,
            "planning_reused": reused,
            "chatgpt_acknowledged": False, "production_deployed": False,
        }
    return {
        "state": "completed" if receipt["state"] == "succeeded" else "failed",
        "request_id": request_id, "receipt_state": receipt["state"],
        "planning_reused": reused,
        "chatgpt_acknowledged": True,
        "production_deployed": False, "automatic_merge": False,
    }

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re

from ..browser import runtime
from ..core.control import read_journal
from ..core.schema import OperatorError, atomic_json, request_fingerprint, unique_object, utc_now
from .isolated_cycle import _git
from .isolated_planner import (
    _ack_matches_plan, _dispatch_matches, _dispatch_once, _execution_context, _pre_dispatch_retry_attempts,
    _receipt_digest, plan_isolated_request,
)
from .isolated_worker import _load_verified_receipt, _worker_paths, create_isolated_worker


def _bound_plan(agent, request_id: str, context: str, *, recovering=False) -> tuple[Path, dict]:
    path = agent.state_dir / "planning-intents" / (request_id + ".json")
    if path.parent.is_symlink() or path.is_symlink() or not path.is_file():
        raise OperatorError("planning publication journal is missing or unsafe")
    record = read_journal(path, "planning intent")
    if record.get("execution_context_sha256") != context or not record.get("request_fingerprint"):
        raise OperatorError("receipt delivery lacks the original execution binding")
    if (record.get("request_id") != request_id or not _dispatch_matches(record)
            or (record.get("state") != "published" and not (recovering and record.get("state") == "reply_received"))):
        raise OperatorError("planning publication is not bound to this execution")
    return path, record


def _publication(agent, request_id: str, context: str) -> dict:
    """Recover only from a fetched commit containing the exact reserved request."""
    with runtime._file_lock(agent.state_dir / "isolated-planner.lock", timeout=5.0):
        path, record = _bound_plan(agent, request_id, context, recovering=True)
        if record["state"] == "reply_received":
            control = agent.control_worktree
            if _git(control, "status", "--porcelain").stdout.strip():
                raise OperatorError("cannot reconcile dirty control worktree")
            _git(control, "fetch", "--no-tags", agent.remote, "refs/heads/" + agent.branch)
            head = _git(control, "rev-parse", "FETCH_HEAD").stdout.decode().strip()
            _git(control, "merge-base", "--is-ancestor", "HEAD", head)
            remote = agent._records_at(head, request_id, ("requests",)).get("requests")
            if (not remote or remote.get("request_id") != request_id or remote.get("operation") != "isolated_patch"
                    or request_fingerprint(remote) != record["request_fingerprint"]
                    or request_fingerprint(read_journal(path, "planning intent")) != request_fingerprint(record)):
                raise OperatorError("published request differs from the reserved response")
            record.update(state="published", recovered_publication_head=head,
                          reconciled_at_utc=utc_now().isoformat())
            atomic_json(path, record)
        return record


_REQUEST_RE = re.compile(r"isolated-[a-f0-9]{24}")


def _failure_category(receipt):
    error = receipt.get("error")
    if isinstance(error, str):
        for fragment, code in (("isolated coding test failed", "offline_test_not_verified"),
                               ("HEAD changed", "source_changed"), ("workspace is dirty", "dirty_source"),
                               ("test image is not installed", "image_unavailable")):
            if fragment in error:
                return code
    return "unclassified"


def report_isolated_receipt(*, repo: Path, control_worktree: Path,
                            state_dir: Path, branch: str, image: str,
                            request_id: str,
                            chat_repo: Path | None = None, _guard=None) -> dict:
    if not isinstance(request_id, str) or not _REQUEST_RE.fullmatch(request_id):
        raise OperatorError("receipt delivery requires a bounded isolated request ID")
    agent = create_isolated_worker(
        repo=repo, control_worktree=control_worktree,
        state_dir=state_dir, branch=branch, image=image)
    with runtime._file_lock(agent.state_dir / "isolated-planner.lock", timeout=5.0):
        chat = Path(chat_repo or repo).resolve()
        context = _execution_context(control_worktree, branch, image, chat)
        return _report_with_agent(agent, chat_repo=chat, request_id=request_id, context=context, guard=_guard)


def _report_with_agent(agent, *, chat_repo: Path, request_id: str, context: str,
                       guard=None, expected: tuple[str, str] | None = None) -> dict:
    intent, planned = _bound_plan(agent, request_id, context)
    report_path = agent.state_dir / "receipt-reports" / (request_id + ".json")
    previous, retry = _report_history(report_path)
    if previous and expected is None:
        raise OperatorError("this receipt was already delivered or attempted")
    receipt = _load_verified_receipt(agent, request_id)
    observed = request_fingerprint(planned), _receipt_digest(receipt) if receipt is not None else None
    if expected is not None and observed != expected:
        raise OperatorError("verified plan or receipt changed before acknowledgment")
    if receipt is None:
        return {"state": "awaiting_receipt", "request_id": request_id, "sent": False}
    if planned["request_fingerprint"] != receipt["request_fingerprint"]:
        raise OperatorError("receipt differs from the published planning identity")

    def recheck():
        if guard is not None:
            guard()
        current = _load_verified_receipt(agent, request_id, refresh=False)
        if (current is None or _receipt_digest(current) != observed[1]
                or request_fingerprint(read_journal(intent, "planning intent")) != observed[0]):
            raise OperatorError("isolated receipt or planning evidence changed before acknowledgment")

    sent = previous is None
    if sent:
        previous = _send_report(chat_repo, planned, receipt, report_path, retry, recheck)
    recheck()
    saved = read_journal(report_path, "receipt acknowledgment")
    if request_fingerprint(saved) != request_fingerprint(previous) or not _ack_matches_plan(saved, planned, receipt):
        raise OperatorError("previous receipt acknowledgment binding is uncertain")
    return dict(state="acknowledged", request_id=request_id, receipt_state=receipt["state"], sent=sent,
                production_deployed=False, automatic_merge=False)


def _report_history(report_path: Path) -> tuple[dict | None, dict | None]:
    directory = report_path.parent
    if directory.is_symlink() or report_path.is_symlink():
        raise OperatorError("unsafe receipt-report directory")
    previous = retry = None
    for path in directory.glob("isolated-*.json"):
        entry = read_journal(path, "receipt-report journal")
        attempts = _pre_dispatch_retry_attempts(entry)
        if path == report_path and attempts is not None:
            if attempts >= 3:
                raise OperatorError("receipt pre-dispatch retry budget exhausted")
            retry = entry
        elif (entry.get("state") != "acknowledged" or path.stem != entry.get("request_id")
              or not _dispatch_matches(entry)):
            raise OperatorError("previous receipt delivery outcome is uncertain; no further sends")
        elif path == report_path:
            previous = entry
    if report_path.exists() and previous is None and retry is None:
        raise OperatorError("this receipt was already delivered or attempted")
    return previous, retry


def _send_report(chat_repo: Path, planned: dict, receipt: dict, report_path: Path, retry: dict | None, recheck) -> dict:
    request_id = planned["request_id"]
    digest = _receipt_digest(receipt)
    record = runtime.project_record(chat_repo)
    bound = str(record.get("chat_url") or "")
    conversation = runtime._chat_id(bound)
    if (not bound.startswith("https://chatgpt.com/c/")
            or not conversation or conversation != planned.get("conversation_id")):
        raise OperatorError("bound ChatGPT conversation changed since planning")
    patch = {}
    if receipt["state"] == "succeeded":
        patch = receipt["result"]["result"]["isolated_patch"]
        if patch["source_head"] != planned.get("source_head"):
            raise OperatorError("receipt source differs from the plan")
    body = {
        "task": "Acknowledge only receipt of this offline outcome. Return one JSON object with request_id, receipt_sha256 and acknowledged=true. This does not establish improvement.",
        "receipt_sha256": digest,
        "request_id": request_id,
        "receipt_state": receipt["state"],
        "source_head": planned.get("source_head"),
        "patch_sha256": patch.get("patch_sha256"),
        "changed_files": patch.get("files", []),
        "tested_offline": bool(patch.get("tested_offline", False)),
        "production_deployed": False,
        "automatic_merge": False,
        "test_report": patch.get("test_report"), "image_sha256": patch.get("image_sha256"),
        "failure_category": None if patch else _failure_category(receipt),
        "restrictions": "Do not run commands, deploy, merge, submit applications, or initiate another task in this reply.",
    }
    prompt = json.dumps(body, separators=(",", ":"), sort_keys=True)
    if len(prompt.encode()) > 16384:
        raise OperatorError("receipt exceeds the allowed context budget")
    journal = {
        "prompt_bytes": len(prompt.encode()),
        "schema_version": 1,
        "request_id": request_id,
        "state": "reserved",
        "conversation_id": conversation,
        "receipt_sha256": digest,
        "prompt_sha256": hashlib.sha256(prompt.encode()).hexdigest(),
        "recorded_at_utc": utc_now().isoformat(),
    }
    required_route = runtime.project_route(chat_repo)
    if planned.get("required_chat_route") != required_route:
        raise OperatorError("project Chat route changed since planning")
    journal.update(dispatch_hook_version=1, pre_dispatch_attempts=1,
                   execution_context_sha256=planned["execution_context_sha256"], required_chat_route=required_route,
                   request_fingerprint=receipt["request_fingerprint"])
    if retry is not None:
        keys = ("request_id", "conversation_id", "receipt_sha256", "prompt_sha256",
                "execution_context_sha256", "required_chat_route", "request_fingerprint")
        if any(key not in retry or retry[key] != journal[key] for key in keys):
            raise OperatorError("receipt pre-dispatch retry identity changed")
        journal["pre_dispatch_attempts"] = retry["pre_dispatch_attempts"] + 1

    answer = _dispatch_once(chat_repo, bound, prompt, report_path, journal, retry=retry,
                            before_send=recheck)
    try:
        ack = json.loads(answer, object_pairs_hook=unique_object)
    except (TypeError, ValueError, RecursionError) as exc:
        raise OperatorError("receipt acknowledgment was not a JSON object") from exc
    if (not isinstance(ack, dict)
            or set(ack) != {"request_id", "receipt_sha256", "acknowledged"}
            or ack.get("receipt_sha256") != journal["receipt_sha256"]
            or ack.get("request_id") != request_id
            or ack.get("acknowledged") is not True):
        raise OperatorError("ChatGPT did not acknowledge this exact receipt")
    recheck()
    journal["state"] = "acknowledged"
    journal["acknowledged_at_utc"] = utc_now().isoformat()
    atomic_json(report_path, journal)
    return journal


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
    chat = Path(chat_repo or repo).resolve()
    context = _execution_context(control_worktree, branch, image, chat)
    agent = create_isolated_worker(
        repo=repo, control_worktree=control_worktree,
        state_dir=state_dir, branch=branch, image=image)

    def check_worker():
        if _guard is not None:
            _guard()
        if (_worker_paths(repo, control_worktree, state_dir, branch)
                != (agent.repo, agent.control_worktree, agent.state_dir, agent.policy_path)):
            raise OperatorError("isolated worker paths changed during the cycle")

    check_worker()
    planned = _publication(agent, request_id, context)
    receipt = _load_verified_receipt(agent, request_id) if reused else None
    acknowledged = agent.state_dir / "receipt-reports" / (request_id + ".json")
    if acknowledged.parent.is_symlink():
        raise OperatorError("unsafe receipt-report directory")
    if receipt is None:
        if acknowledged.exists() or acknowledged.is_symlink():
            raise OperatorError("previous receipt delivery outcome is uncertain")
        check_worker()
        if agent.run(once=True, only_request=(request_id, planned["request_fingerprint"])) != 0:
            raise OperatorError("isolated worker scan failed; do not retry the model send")
        receipt = _load_verified_receipt(agent, request_id, refresh=False)
        if receipt is None:
            receipt = _load_verified_receipt(agent, request_id)
    if receipt is None:
        return dict(state="awaiting_receipt", request_id=request_id, planning_reused=reused,
                    chatgpt_acknowledged=False, production_deployed=False)
    if receipt["request_fingerprint"] != planned["request_fingerprint"]:
        raise OperatorError("receipt differs from the reserved response")
    expected = request_fingerprint(planned), _receipt_digest(receipt)
    with runtime._file_lock(agent.state_dir / "isolated-planner.lock", timeout=5.0):
        check_worker()
        feedback = _report_with_agent(agent, chat_repo=chat, request_id=request_id, context=context,
                                      guard=check_worker, expected=expected)
    outcome = feedback["receipt_state"]
    return dict(state="completed" if outcome == "succeeded" else "failed", request_id=request_id,
                receipt_state=outcome, planning_reused=reused or not feedback["sent"],
                chatgpt_acknowledged=True, production_deployed=False, automatic_merge=False)

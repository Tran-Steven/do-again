from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re

from ..browser import runtime
from ..core.schema import OperatorError, atomic_json, request_fingerprint, unique_object, utc_now
from .isolated_planner import (
    _dispatch_matches, _dispatch_once, _execution_context, _pre_dispatch_retry_attempts, _receipt_digest,
)
from ..core.control import read_journal
from .isolated_worker import _load_verified_receipt, create_isolated_worker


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
    repo = Path(repo).resolve()
    agent = create_isolated_worker(
        repo=repo, control_worktree=control_worktree,
        state_dir=state_dir, branch=branch, image=image)
    with runtime._file_lock(agent.state_dir / "isolated-planner.lock", timeout=5.0):
        chat = Path(chat_repo).resolve() if chat_repo is not None else repo
        context = _execution_context(control_worktree, branch, image, chat)
        return _report_with_agent(agent, chat_repo=chat, request_id=request_id, context=context, guard=_guard)


def _report_with_agent(agent, *, chat_repo: Path, request_id: str, context: str, guard=None) -> dict:
    intent = agent.state_dir / "planning-intents" / (request_id + ".json")
    if intent.parent.is_symlink() or not intent.is_file() or intent.is_symlink():
        raise OperatorError("receipt has no durable ChatGPT planning identity")
    planned = read_journal(intent, "planning intent")
    if (not isinstance(planned, dict) or planned.get("state") != "published"
            or planned.get("request_id") != request_id):
        raise OperatorError("planning request has not been safely published")
    if planned.get("execution_context_sha256") != context or not planned.get("request_fingerprint"):
        raise OperatorError("receipt delivery lacks the original execution binding")
    if not _dispatch_matches(planned):
        raise OperatorError("planning lacks the required Conversation and Chat proof")
    report_dir = agent.state_dir / "receipt-reports"
    report_path = report_dir / (request_id + ".json")
    retry = None
    if report_dir.is_symlink():
        raise OperatorError("unsafe receipt-report directory")
    if report_dir.exists():
        for prior in report_dir.glob("isolated-*.json"):
            if prior.is_symlink():
                raise OperatorError("receipt-report journal is not an ordinary file")
            entry = read_journal(prior, "receipt-report journal")
            attempts = _pre_dispatch_retry_attempts(entry)
            if prior == report_path and attempts is not None and not entry.get("dispatch"):
                if attempts >= 3:
                    raise OperatorError("receipt pre-dispatch retry budget exhausted")
                retry = entry
            elif (entry.get("state") != "acknowledged" or prior.stem != entry.get("request_id")
                  or not _dispatch_matches(entry)):
                raise OperatorError("previous receipt delivery is uncertain; no further sends")
    if report_path.is_symlink() or (report_path.exists() and retry is None):
        raise OperatorError("this receipt was already delivered or attempted")
    receipt = _load_verified_receipt(agent, request_id)
    if receipt is None:
        return {"state": "awaiting_receipt", "request_id": request_id, "sent": False}
    if planned["request_fingerprint"] != receipt["request_fingerprint"]:
        raise OperatorError("receipt differs from the published planning identity")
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
        "receipt_sha256": _receipt_digest(receipt),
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
        "receipt_sha256": _receipt_digest(receipt),
        "prompt_sha256": hashlib.sha256(prompt.encode()).hexdigest(),
        "recorded_at_utc": utc_now().isoformat(),
    }
    required_route = runtime.project_route(chat_repo)
    if planned.get("required_chat_route") != required_route:
        raise OperatorError("project Chat route changed since planning")
    journal.update(dispatch_hook_version=1, pre_dispatch_attempts=1,
                   execution_context_sha256=context, required_chat_route=required_route,
                   request_fingerprint=receipt["request_fingerprint"])
    if retry is not None:
        keys = ("request_id", "conversation_id", "receipt_sha256", "prompt_sha256",
                "execution_context_sha256", "required_chat_route", "request_fingerprint")
        if any(key not in retry or retry[key] != journal[key] for key in keys):
            raise OperatorError("receipt pre-dispatch retry identity changed")
        journal["pre_dispatch_attempts"] = retry["pre_dispatch_attempts"] + 1

    def recheck_receipt():
        if guard is not None:
            guard()
        current = _load_verified_receipt(agent, request_id, refresh=False)
        if (current is None or _receipt_digest(current) != journal["receipt_sha256"]
                or request_fingerprint(read_journal(intent, "planning intent")) != request_fingerprint(planned)):
            raise OperatorError("isolated receipt or planning evidence changed before acknowledgment")

    answer = _dispatch_once(chat_repo, bound, prompt, report_path, journal, retry=retry,
                            before_send=recheck_receipt)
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
    journal["state"] = "acknowledged"
    journal["acknowledged_at_utc"] = utc_now().isoformat()
    atomic_json(report_path, journal)
    return {
        "state": "acknowledged", "request_id": request_id,
        "receipt_state": receipt["state"], "sent": True,
        "production_deployed": False, "automatic_merge": False,
    }

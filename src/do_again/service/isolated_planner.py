"""Attended, single-send ChatGPT -> isolated Git patch request adapter.

An existing authorized project conversation plans only fenced source changes.
The model never chooses a command, target repository, control branch, or
execution policy. All sends are durably reserved; uncertain outcomes are never
automatically replayed. This is NOT an unattended continuation service.
"""
from __future__ import annotations

import hashlib
import json
import os
from datetime import timedelta
from pathlib import Path
import re

from ..browser import runtime
from ..browser.errors import BrowserError, BrowserSubmissionUncertain
from ..core.persistence import reserve_bytes, sync_directory
from ..core.schema import OperatorError, atomic_json, request_fingerprint, utc_now
from .isolated_cycle import _git, _path, TEST_COMMANDS
from .isolated_worker import create_isolated_worker


def _digest(value: object) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    ).hexdigest()


def _planning_identity(repo: Path, head: str, goal: str, sources: list[dict],
                       test_command: list[str]) -> tuple[str, str]:
    digest = _digest({
        "project": str(repo), "head": head, "goal": goal.strip(),
        "files": [{key: row[key] for key in ("path", "before_sha256")} for row in sources],
        "test_command": test_command,
    })
    return "isolated-" + digest[:24], digest


def _receipt_digest(receipt: dict) -> str:
    # Preserve the existing receipt-report serialization, including ASCII escaping.
    return hashlib.sha256(json.dumps(receipt, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _ack_matches_plan(entry: dict, planned: dict, receipt: dict) -> bool:
    # A valid digest alone does not bind the acknowledgment to this dispatch.
    return (
        isinstance(entry, dict) and isinstance(receipt, dict)
        and entry.get("state") == "acknowledged"
        and bool(entry.get("dispatched_at_utc")) and bool(entry.get("acknowledged_at_utc"))
        and bool(planned.get("conversation_id")) and bool(planned.get("request_fingerprint"))
        and bool(planned.get("execution_context_sha256"))
        and all(key in entry and key in planned and entry[key] == planned[key] for key in (
            "request_id", "request_fingerprint", "conversation_id",
            "execution_context_sha256", "required_chat_route"))
        and receipt.get("request_id") == planned["request_id"]
        and receipt.get("request_fingerprint") == planned["request_fingerprint"]
        and entry.get("receipt_sha256") == _receipt_digest(receipt)
    )


def _require_prior_ack(agent, previous: dict) -> None:
    request_id = previous["request_id"]
    path = agent.state_dir / "receipt-reports" / (request_id + ".json")
    if path.parent.is_symlink() or path.is_symlink() or not path.is_file():
        raise OperatorError("previous isolated receipt awaits acknowledgment")
    try:
        entry = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise OperatorError("unreadable prior receipt acknowledgment") from exc
    receipt = agent.receipt_payload(request_id)
    if not _ack_matches_plan(entry, previous, receipt):
        raise OperatorError("previous isolated receipt is unacknowledged or changed")


def _execution_context(control: Path, branch: str, image: str, chat_repo: Path) -> str:
    return _digest({
        "control": str(Path(control).resolve()), "branch": branch,
        "image": image, "chat_repo": str(Path(chat_repo).resolve()),
    })


def _pre_dispatch_retry_attempts(record: object) -> int | None:
    if not isinstance(record, dict):
        return None
    attempts = record.get("pre_dispatch_attempts")
    if (type(record.get("schema_version")) is not int or record["schema_version"] != 1
            or record.get("state") != "pre_dispatch_failed"
            or type(record.get("dispatch_hook_version")) is not int or record["dispatch_hook_version"] != 1
            or record.get("pre_dispatch_error") not in ("BrowserError", "BrowserAuthRequired")
            or record.get("dispatch", {}) != {}
            or any(key in record for key in ("dispatched_at_utc", "response_sha256",
                                             "acknowledged_at_utc", "completed_at_utc"))
            or type(attempts) is not int
            or not 1 <= attempts <= 3):
        return None
    return attempts


def _private_exclusive_json(path: Path, payload: dict) -> None:
    """Claim a planning identity durably; never overwrite a previous attempt."""
    if not path.parent.exists():
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        sync_directory(path.parent.parent)
    directory = path.parent.stat()
    if hasattr(os, "getuid") and (
        directory.st_uid != os.getuid() or directory.st_mode & 0o077
    ):
        raise OperatorError("planning intents must be user-private")
    try:
        reserve_bytes(path, json.dumps(payload, sort_keys=True).encode() + b"\n")
    except FileExistsError as exc:
        raise OperatorError("planning identity already reserved; never resend it") from exc


def _read_source(repo: Path, paths: list[str]) -> tuple[str, list[dict]]:
    if (not isinstance(paths, list) or not 1 <= len(paths) <= 5
            or len(set(paths)) != len(paths)):
        raise OperatorError("planning requires 1 to 5 distinct explicit source files")
    head = _git(repo, "rev-parse", "HEAD").stdout.decode().strip()
    if _git(repo, "status", "--porcelain", "--untracked-files=all").stdout.strip():
        raise OperatorError("planning requires a clean isolated source checkout")
    sources = []
    total_bytes = 0
    for value in paths:
        relative = _path(value)
        if any(segment.startswith(".") for segment in relative.parts):
            raise OperatorError("hidden source files are not eligible for planning")
        _git(repo, "ls-files", "--error-unmatch", "--", relative.as_posix())
        file = repo.joinpath(*relative.parts)
        if file.is_symlink() or not file.is_file():
            raise OperatorError("planning file must be tracked, ordinary and non-aliased")
        raw = file.read_bytes()
        total_bytes += len(raw)
        if len(raw) > 10000 or total_bytes > 25000:
            raise OperatorError("planning source context exceeds private-code budget")
        try:
            content = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise OperatorError("planning only accepts UTF-8 text") from exc
        sources.append({
            "path": relative.as_posix(),
            "before_sha256": hashlib.sha256(raw).hexdigest(),
            "content": content,
        })
    return head, sources


def _validate_plan(answer: str, *, call_id: str, head: str,
                   source: list[dict], command: list[str]) -> dict | None:
    if not isinstance(answer, str) or len(answer.encode()) > 65536:
        raise OperatorError("ChatGPT planner response is missing or oversized")
    try:
        result = json.loads(answer)
    except (ValueError, TypeError) as exc:
        raise OperatorError("ChatGPT planner response is not exactly one JSON object") from exc
    if not isinstance(result, dict) or result.get("call_id") != call_id:
        raise OperatorError("planner response is not bound to the reserved call identity")
    if set(result) == {"call_id", "status"} and result["status"] == "goal_complete":
        return None
    if set(result) != {"call_id", "manifest"}:
        raise OperatorError("planner response is not a bounded change or completion")
    manifest = result["manifest"]
    if (not isinstance(manifest, dict)
            or set(manifest) != {"expected_head", "changes", "test_command"}
            or manifest["expected_head"] != head
            or manifest["test_command"] != command):
        raise OperatorError("planner manifest changed source HEAD or fixed test command")
    changes = manifest["changes"]
    authorized = {row["path"]: row["before_sha256"] for row in source}
    if not isinstance(changes, list) or not 1 <= len(changes) <= len(source):
        raise OperatorError("planner changes exceed permitted file count")
    seen: set[str] = set()
    for row in changes:
        if (not isinstance(row, dict)
                or set(row) != {"path", "before_sha256", "content"}
                or row["path"] not in authorized
                or row["path"] in seen
                or row["before_sha256"] != authorized[row["path"]]
                or not isinstance(row["content"], str)
                or len(row["content"].encode()) > 128000):
            raise OperatorError("planner returned an unapproved source modification")
        seen.add(row["path"])
    return manifest


def plan_isolated_request(*, repo: Path, control_worktree: Path, state_dir: Path,
                          branch: str, image: str, goal: str,
                          files: list[str], test_command: list[str],
                          chat_repo: Path | None = None) -> dict:
    """Send once and publish a request, not an execution or source branch merge."""
    if (not isinstance(goal, str) or not 1 <= len(goal.strip()) <= 2000
            or not isinstance(test_command, list)
            or tuple(test_command) not in TEST_COMMANDS):
        raise OperatorError("planning goal or fixed test command is invalid")
    repo = Path(repo).resolve()
    agent = create_isolated_worker(
        repo=repo, control_worktree=control_worktree, state_dir=state_dir,
        branch=branch, image=image)
    # Serialize planning for this one project. Another project has its own
    # private lock and can proceed independently; the lock does not grant
    # permission to replay a prior uncertain browser send.
    with runtime._file_lock(agent.state_dir / "isolated-planner.lock", timeout=5.0):
        return _plan_with_agent(
            agent, repo=repo, branch=branch, goal=goal,
            execution_context=_execution_context(control_worktree, branch, image, chat_repo or repo),
            files=files, test_command=test_command,
            chat_repo=Path(chat_repo).resolve() if chat_repo is not None else repo)


def _plan_with_agent(agent, *, repo: Path, branch: str, goal: str, execution_context: str,
                     files: list[str], test_command: list[str],
                     chat_repo: Path) -> dict:
    head, context = _read_source(repo, files)
    call_id, digest = _planning_identity(repo, head, goal, context, test_command)
    intent_dir = agent.state_dir / "planning-intents"
    retry_intent = None
    if intent_dir.is_symlink():
        raise OperatorError("unsafe planning directory")
    if intent_dir.exists():
        # A previous request with an unknown send/publish outcome cannot be
        # bypassed by changing the user's goal text.
        for file in intent_dir.glob("isolated-*.json"):
            try:
                previous = json.loads(file.read_text())
            except (OSError, ValueError) as exc:
                raise OperatorError("unreadable prior planning intent") from exc
            if (file.is_symlink() or not isinstance(previous, dict)
                    or previous.get("request_id") != file.stem):
                raise OperatorError("invalid prior planning identity")
            state = previous.get("state")
            if state == "pre_dispatch_failed":
                attempts = _pre_dispatch_retry_attempts(previous)
                if (file.name != call_id + ".json" or file.is_symlink()
                        or attempts is None):
                    raise OperatorError("previous browser planning outcome uncertain; no new sends")
                if attempts >= 3:
                    raise OperatorError("planning pre-dispatch retry budget exhausted")
                retry_intent = previous
                continue
            if state not in {"published", "goal_complete"}:
                raise OperatorError("previous browser planning outcome uncertain; no new sends")
            if state == "published":
                agent.sync()
                if not agent.receipt_exists(str(previous.get("request_id") or "")):
                    raise OperatorError("previous isolated plan is still awaiting its execution receipt")
                if previous["request_id"] != call_id:
                    _require_prior_ack(agent, previous)
    intent = intent_dir / (call_id + ".json")
    if intent.is_symlink() or (intent.exists() and retry_intent is None):
        raise OperatorError("same planning request already attempted; no duplicate send")

    record = runtime.project_record(chat_repo)
    bound = str(record.get("chat_url") or "")
    conversation = runtime._chat_id(bound)
    if not bound.startswith("https://chatgpt.com/c/") or not conversation:
        raise OperatorError("project needs an existing bound ChatGPT conversation")
    status = runtime.ensure_browser_running(verify_auth=True)
    port = int(status["port"])
    target = runtime._find_chatgpt_target(port, bound)
    if target is None:
        # Open only the already-bound conversation before reserving any send.
        target = runtime.cdp.create_target(port, bound, background=True)
    target, _ = runtime.wait_for_authenticated(
        port, chat_url=bound, target=target, timeout=30.0)
    if runtime._chat_id(target.url) != conversation:
        raise OperatorError("authenticated tab differs from bound project conversation")

    envelope = {
        "call_id": call_id,
        "task": "Return one JSON object: either {call_id,manifest} for needed changes or {call_id,status:'goal_complete'} only if the goal is already satisfied by the provided sources.",
        "goal": goal.strip(), "source_head": head, "files": context,
        "manifest_contract": {
            "expected_head": head, "allowed_paths": [row["path"] for row in context],
            "fixed_test_command": test_command,
            "changes": "1-5 complete UTF-8 file replacements with original before_sha256",
        },
        "restrictions": "Do not create GitHub requests, run commands, submit applications, merge, or deploy. Only return JSON.",
    }
    prompt = json.dumps(envelope, separators=(",", ":"), ensure_ascii=False)
    if len(prompt.encode()) > 32768:
        raise OperatorError("bounded planning prompt is too large")

    intent_info = {
        "schema_version": 1, "request_id": call_id,
        "state": "reserved", "conversation_id": conversation,
        "execution_context_sha256": execution_context,
        "required_chat_route": runtime.project_route(chat_repo),
        "source_head": head, "goal_sha256": digest,
        "prompt_sha256": hashlib.sha256(prompt.encode()).hexdigest(),
        "recorded_at_utc": utc_now().isoformat(),
        "dispatch_hook_version": 1, "pre_dispatch_attempts": 1,
    }
    if retry_intent is None:
        _private_exclusive_json(intent, intent_info)
    else:
        identity_fields = (
            "schema_version", "request_id", "conversation_id", "source_head",
            "goal_sha256", "prompt_sha256", "dispatch_hook_version", "execution_context_sha256", "required_chat_route",
        )
        if any(retry_intent.get(key) != intent_info[key] for key in identity_fields):
            raise OperatorError("planning pre-dispatch retry identity changed")
        intent_info["pre_dispatch_attempts"] = retry_intent["pre_dispatch_attempts"] + 1
        atomic_json(intent, intent_info)

    dispatch = {}

    def before_dispatch() -> None:
        runtime.check_project_target(chat_repo, bound, intent_info["required_chat_route"])
        intent_info["dispatch"] = dispatch
        intent_info["state"] = "dispatch_started"
        intent_info["dispatched_at_utc"] = utc_now().isoformat()
        atomic_json(intent, intent_info)

    # Never catch and retry; a browser failure after Enter is uncertain.
    try:
        result = runtime.send_message(
            target, prompt, timeout=120.0, wait_for_response=True,
            before_dispatch=before_dispatch, expected_chat_url=bound,
            required_route=intent_info["required_chat_route"], evidence=dispatch, verify_reservation=True)
    except BrowserError as exc:
        if (intent_info["state"] == "reserved" and not dispatch
                and not isinstance(exc, BrowserSubmissionUncertain)):
            intent_info["state"] = "pre_dispatch_failed"
            intent_info["pre_dispatch_error"] = type(exc).__name__
            atomic_json(intent, intent_info)
        raise
    if intent_info["state"] != "dispatch_started":
        raise OperatorError("planner response lacks the dispatch boundary")
    if runtime._chat_id(str(result.get("chat_url") or "")) != conversation:
        raise OperatorError("ChatGPT answered in another conversation")
    manifest = _validate_plan(
        result.get("response"), call_id=call_id,
        head=head, source=context, command=test_command)
    intent_info["response_sha256"] = hashlib.sha256(
        result["response"].encode()).hexdigest()
    if manifest is None:
        intent_info["state"] = "goal_complete"
        intent_info["completed_at_utc"] = utc_now().isoformat()
        atomic_json(intent, intent_info)
        return {
            "state": "model_declared_complete", "request_id": call_id,
            "source_head": head, "branch": branch,
            "application_submissions": False, "production_deployed": False,
            "executed": False,
        }
    now = utc_now()
    request = {
        "schema_version": 1, "request_id": call_id, "operation": "isolated_patch",
        "issued_at_utc": now.isoformat(),
        "expires_at_utc": (now + timedelta(minutes=30)).isoformat(),
        "args": {"manifest": manifest}, "expected": {},
        "limits": {"timeout_seconds": 300},
    }
    # Persist identity before Git. Recovery may adopt only this exact remote object.
    intent_info["state"] = "reply_received"
    intent_info["request_fingerprint"] = request_fingerprint(request)
    atomic_json(intent, intent_info)
    # A failure to push is uncertain. Never automatically reissue the model
    # call or create another request ID to hide an ambiguous Git publication.
    agent.publish_json(
        Path("automation/do_again/requests") / (call_id + ".json"),
        request, "Do Again isolated plan " + call_id)
    intent_info["state"] = "published"
    intent_info["published_at_utc"] = utc_now().isoformat()
    atomic_json(intent, intent_info)
    return {
        "state": "published", "request_id": call_id,
        "source_head": head, "branch": branch,
        "application_submissions": False, "production_deployed": False,
        "executed": False,
    }

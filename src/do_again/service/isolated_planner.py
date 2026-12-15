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
from ..browser.dispatch import verified_dispatch
from ..browser.errors import BrowserError, BrowserSubmissionUncertain
from ..core.persistence import reserve_bytes, sync_directory
from ..core.schema import OperatorError, atomic_json, parse_utc, request_fingerprint, unique_object, utc_now
from .wakes import reserve_target
from .isolated_cycle import MAX_SOURCE_FILES, TEST_COMMANDS, _git, _path
from ..core.control import git_blob_id, read_journal
from .isolated_worker import _load_verified_receipt, create_isolated_worker


_digest = request_fingerprint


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


def _chronological(entry: dict) -> bool:
    try:
        at = parse_utc(entry.get("dispatched_at_utc"))
        field = {"acknowledged": "acknowledged_at_utc", "goal_complete": "completed_at_utc",
                 "published": "published_at_utc" if "published_at_utc" in entry else "reconciled_at_utc"}
        finished = parse_utc(entry.get(field.get(entry.get("state"), "dispatched_at_utc")))
        return parse_utc(entry.get("recorded_at_utc")) <= at <= finished <= utc_now() + timedelta(minutes=5)
    except (OperatorError, ValueError, TypeError, OverflowError):
        return False


def _dispatch_matches(entry: dict, *, answered: bool = True) -> bool:
    proof = entry.get("dispatch")
    digest = entry.get("prompt_sha256")
    if ("required_chat_route" not in entry or not isinstance(digest, str)
            or not re.fullmatch("[0-9a-f]{64}", digest)
            or not verified_dispatch(proof, entry["required_chat_route"], digest)):
        return False
    url = proof.get("chat_url")
    if (not isinstance(url, str) or not url.startswith("https://chatgpt.com/c/")
            or not entry.get("conversation_id") or runtime._chat_id(url) != entry["conversation_id"]):
        return False
    prior = proof["prior_user_turns"]
    return not answered or (
        type(proof.get("accepted_user_turns")) is int and proof["accepted_user_turns"] == prior + 1
        and isinstance(entry.get("response_sha256"), str)
        and re.fullmatch("[0-9a-f]{64}", entry["response_sha256"]) is not None
        and proof.get("reply_sha256") == entry["response_sha256"]
        and _chronological(entry))


def _dispatch_once(repo: Path, bound: str, prompt: str, path: Path, entry: dict,
                   *, retry: dict | None, before_send=None) -> str:
    route = entry["required_chat_route"]
    if retry is None:
        _private_exclusive_json(path, entry)
    else:
        if _digest(read_journal(path, "pre-dispatch retry")) != _digest(retry):
            raise OperatorError("pre-dispatch evidence changed during browser preparation")
        atomic_json(path, entry)
    dispatch = {}
    preparing = True
    approved = False

    def check_current():
        if before_send is not None:
            before_send()
        runtime.check_project_target(repo, bound, route)
        if _digest(read_journal(path, "dispatch reservation")) != _digest(entry):
            raise OperatorError("dispatch evidence changed during browser preparation")

    def reserve():
        check_current()
        if (entry["state"] != "reserved" or dispatch.get("target_id") != tab_id
                or not _dispatch_matches(dict(entry, dispatch=dispatch), answered=False)):
            raise BrowserSubmissionUncertain("missing or changed Chat dispatch reservation")
        entry.update(dispatch=dispatch.copy(), state="dispatch_started", dispatched_at_utc=utc_now().isoformat())
        atomic_json(path, entry)

    def authorize():
        nonlocal approved
        check_current()
        if approved or entry["state"] != "dispatch_started" or _digest(dispatch) != _digest(entry["dispatch"]):
            raise BrowserSubmissionUncertain("missing or changed Chat dispatch reservation")
        approved = True
        return True

    try:
        check_current()
        port = int(runtime.ensure_browser_running(verify_auth=True)["port"])
        target = runtime._find_chatgpt_target(port, bound)
        if target is None:
            check_current()
            revision = _digest([entry["execution_context_sha256"], entry["request_id"]])
            reserve_target(path.parent.parent, str(repo.resolve()), revision,
                           "https://chatgpt.com/c/" + entry["conversation_id"])
            target = runtime.cdp.create_target(port, bound, background=True)
        tab_id = target.id
        target, _ = runtime.wait_for_authenticated(port, chat_url=bound, target=target, timeout=30.0)
        if target.id != tab_id:
            raise BrowserError("isolated Chat tab changed during authentication")
        runtime.check_destination(bound, target.url)
        check_current()
        preparing = False
        result = runtime.send_message(
            target, prompt, timeout=120.0, wait_for_response=True, before_dispatch=reserve,
            before_press=authorize, expected_chat_url=bound, required_route=route,
            evidence=dispatch, verify_reservation=True)
    except BrowserError as exc:
        if (entry["state"] == "reserved" and not dispatch and not isinstance(exc, BrowserSubmissionUncertain)
                and _digest(read_journal(path, "dispatch reservation")) == _digest(entry)):
            entry.update(state="pre_dispatch_failed", pre_dispatch_error=type(exc).__name__)
            if preparing and isinstance(exc, runtime.cdp.CdpError):
                entry["preflight_only"] = True
            atomic_json(path, entry)
        raise
    if not approved or entry["state"] != "dispatch_started":
        raise OperatorError("response lacks the dispatch boundary")
    runtime.check_destination(bound, result.get("chat_url") or "")
    check_current()
    answer = result.get("response")
    if (not isinstance(answer, str) or len(answer.encode()) > 65536
            or any(dispatch.get(key) != value for key, value in entry["dispatch"].items())):
        raise OperatorError("missing or altered Chat reply evidence")
    entry.update(dispatch=dispatch.copy(), response_sha256=hashlib.sha256(answer.encode()).hexdigest())
    if not _dispatch_matches(entry):
        raise OperatorError("reply does not match the reserved Chat turn")
    return answer


def _ack_matches_plan(entry: dict, planned: dict, receipt: dict) -> bool:
    # A valid digest alone does not bind the acknowledgment to this dispatch.
    return (
        isinstance(entry, dict) and isinstance(receipt, dict)
        and entry.get("state") == "acknowledged" and planned.get("state") == "published"
        and _dispatch_matches(entry) and _dispatch_matches(planned)
        and parse_utc(planned["dispatched_at_utc"]) <= parse_utc(entry["dispatched_at_utc"])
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
    entry = read_journal(path, "prior receipt acknowledgment")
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
            or (record.get("pre_dispatch_error") not in ("BrowserError", "BrowserAuthRequired")
                and not (record.get("preflight_only") is True
                         and record.get("pre_dispatch_error") in ("CdpError", "CdpTimeoutError")))
            or record.get("dispatch", {}) != {}
            or any(key in record for key in ("dispatched_at_utc", "response_sha256", "published_at_utc",
                                             "recovered_publication_head", "reconciled_at_utc",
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


def _snapshot_head(repo: Path) -> str:
    head = _git(repo, "rev-parse", "HEAD", limit=66).stdout.strip()
    if not re.fullmatch(rb"[a-f0-9]{40}(?:[a-f0-9]{24})?", head):
        raise OperatorError("invalid source HEAD")
    return head.decode("ascii")


def _clean_head(repo: Path) -> str:
    head = _snapshot_head(repo)
    if _git(repo, "status", "--porcelain", "--untracked-files=normal", limit=1_048_576).stdout.strip():
        raise OperatorError("planning requires a clean isolated source checkout")
    return head


def _read_source(repo: Path, paths: list[str]) -> tuple[str, list[dict]]:
    head = _clean_head(repo)
    return head, _committed_sources(repo, head, paths)


def _committed_sources(repo: Path, head: str, paths: list[str]) -> list[dict]:
    if (not isinstance(paths, list) or not 1 <= len(paths) <= MAX_SOURCE_FILES
            or not all(isinstance(s, str) and len(s) <= 1024 for s in paths)
            or len(set(paths)) != len(paths)):
        raise OperatorError("planning requires 1 to 5 distinct explicit source files")
    for path in paths:
        relative = _path(path)
        if relative.as_posix() != path or any(part.startswith(".") for part in relative.parts):
            raise OperatorError("hidden or noncanonical files are not eligible for planning")
    tree = _git(repo, "--literal-pathspecs", "ls-tree", "-l", "-z", head, "--", *paths, limit=65536).stdout
    if not tree.endswith(b"\0") or tree.count(b"\0") != len(paths):
        raise OperatorError("planning requires exact tracked file names in the committed tree")
    objects, total = {}, 0
    for line in tree[:-1].split(b"\0"):
        try:
            meta, name = line.split(b"\t", 1)
            mode, kind, oid, size = meta.split()
            path = name.decode("utf-8")
        except ValueError as exc:
            raise OperatorError("invalid committed tree entry") from exc
        if (path not in paths or path in objects or mode not in {b"100644", b"100755"} or kind != b"blob"
                or len(oid) != len(head) or not re.fullmatch(rb"[a-f0-9]+", oid)):
            raise OperatorError("planning file must be tracked, ordinary and non-aliased")
        length = int(size) if size.isdigit() and len(size) <= 5 else -1
        total += length
        if not 0 <= length <= 10_000 or total > 25_000:
            raise OperatorError("planning source context exceeds private-code budget")
        objects[path] = oid, length, oid + b" blob " + str(length).encode()
    batch = b"".join(objects[path][0] + b"\n" for path in paths)
    limit = total + sum(len(header) + 2 for _, _, header in objects.values())
    blobs = _git(repo, "cat-file", "--batch", stdin=batch, limit=limit).stdout
    sources = []
    for path in paths:
        oid, size, expected = objects[path]
        header, _, data = blobs.partition(b"\n")
        if header != expected or data[size:size+1] != b"\n":
            raise OperatorError("unexpected committed planning content")
        raw, blobs = data[:size], data[size+1:]
        if git_blob_id(raw, head).encode("ascii") != oid:
            raise OperatorError("unexpected committed planning content for pinned Git blob")
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise OperatorError("planning only accepts UTF-8 text") from exc
        sources.append({"path": path, "before_sha256": hashlib.sha256(raw).hexdigest(), "content": text})
    if blobs:
        raise OperatorError("unexpected trailing committed planning content")
    return sources


def _validate_plan(answer: str, *, call_id: str, head: str,
                   source: list[dict], command: list[str]) -> dict | None:
    if not isinstance(answer, str) or len(answer.encode()) > 65536:
        raise OperatorError("ChatGPT planner response is missing or oversized")
    try:
        result = json.loads(answer, object_pairs_hook=unique_object)
    except (ValueError, TypeError, RecursionError) as exc:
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
                or not isinstance(row["path"], str) or row["path"] not in authorized
                or row["path"] in seen
                or row["before_sha256"] != authorized[row["path"]]
                or not isinstance(row["content"], str)
                or len(row["content"].encode()) > 128000
                or hashlib.sha256(row["content"].encode()).hexdigest() == row["before_sha256"]):
            raise OperatorError("planner returned an unapproved source modification")
        seen.add(row["path"])
    return manifest


def _history(agent, call_id: str, context: str, *, resume: bool):
    directory = agent.state_dir / "planning-intents"
    if directory.is_symlink():
        raise OperatorError("unsafe planning directory")
    published, retry, existing = [], None, None
    for file in sorted(directory.glob("isolated-*.json")):
        previous = read_journal(file, "prior planning intent")
        if (not re.fullmatch(r"isolated-[a-f0-9]{24}", file.stem)
                or previous.get("request_id") != file.stem):
            raise OperatorError("invalid prior planning identity")
        state = previous.get("state")
        if state == "pre_dispatch_failed":
            attempts = _pre_dispatch_retry_attempts(previous)
            if (file.stem != call_id or attempts is None or "request_fingerprint" in previous
                    or "receipt_sha256" in previous):
                raise OperatorError("previous browser planning outcome uncertain; no new sends")
            if attempts >= 3:
                raise OperatorError("planning pre-dispatch retry budget exhausted")
            retry = previous
            continue
        if (state not in {"published", "goal_complete", "reply_received"}
                or not _dispatch_matches(previous)
                or (state == "reply_received" and (not resume or file.stem != call_id))):
            raise OperatorError("previous browser planning outcome uncertain; incomplete or uncertain reservation")
        if previous.get("execution_context_sha256") != context:
            raise OperatorError("planning history belongs to a different execution binding")
        if file.stem == call_id and resume:
            existing = previous
        elif state == "published":
            published.append(previous)
        elif file.stem == call_id:
            raise OperatorError("same planning request already attempted; no duplicate send")
    if existing:
        return existing, None, []
    if published:
        agent.sync()
    for previous in published:
        if not agent.receipt_exists(previous["request_id"]):
            raise OperatorError("previous isolated plan is still awaiting its execution receipt")
        if previous["request_id"] == call_id:
            raise OperatorError("same planning request already attempted; no duplicate send")
        _require_prior_ack(agent, previous)
    return None, retry, published


def _prior_result(agent, published, head, goal, conversation):
    directory = agent.state_dir / "isolated-advances"
    previous = None
    for item in published:
        if item.get("task_sha256") != _digest(goal.strip()) or item["conversation_id"] != conversation:
            continue
        rid = item["request_id"]
        path = directory / (rid + ".json")
        if not path.exists() and not path.is_symlink():
            continue
        advance = read_journal(path, "prior isolated advancement")
        if advance.get("sandbox_commit") != head:
            continue
        receipt = _load_verified_receipt(agent, rid, refresh=False)
        if (previous or not isinstance(receipt, dict) or receipt.get("state") != "succeeded"
                or advance.get("request_id") != rid or advance.get("state") != "completed"
                or advance.get("source_head") != item.get("source_head")
                or advance.get("receipt_sha256") != _receipt_digest(receipt)):
            raise OperatorError("unverified predecessor for current planning source")
        patch = receipt["result"]["result"]["isolated_patch"]
        if (patch.get("patch_sha256") != advance.get("patch_sha256") or not patch.get("test_report")
                or patch.get("source_head") != advance.get("source_head")):
            raise OperatorError("predecessor evidence changed")
        previous = {"request_id": rid, "source_head": advance["source_head"],
                    "applied_head": head, "patch_sha256": advance["patch_sha256"],
                    "receipt_sha256": advance["receipt_sha256"],
                    "test_report": patch["test_report"], "scope": "offline_patch_only"}
    return previous


def plan_isolated_request(*, repo: Path, control_worktree: Path, state_dir: Path,
                          branch: str, image: str, goal: str,
                          files: list[str], test_command: list[str],
                          chat_repo: Path | None = None, _resume: bool = False,
                          _guard=None) -> dict:
    """Send once and publish a request, not an execution or source branch merge."""
    if (not isinstance(goal, str) or not 1 <= len(goal.strip()) <= 2000
            or not isinstance(test_command, list)
            or not all(isinstance(arg, str) for arg in test_command) or tuple(test_command) not in TEST_COMMANDS):
        raise OperatorError("planning goal or fixed test command is invalid")
    if Path(repo).is_symlink() or (chat_repo is not None and Path(chat_repo).is_symlink()):
        raise OperatorError("isolated planning paths must not be aliases")
    repo = Path(repo).resolve()
    agent = create_isolated_worker(
        repo=repo, control_worktree=control_worktree, state_dir=state_dir,
        branch=branch, image=image)
    # Serialize planning for this one project. Another project has its own
    # private lock and can proceed independently; the lock does not grant
    # permission to replay a prior uncertain browser send.
    with runtime._file_lock(agent.state_dir / "isolated-planner.lock", timeout=5.0):
        return _plan_with_agent(
            agent, repo=repo, branch=branch, goal=goal, resume=_resume, guard=_guard,
            execution_context=_execution_context(control_worktree, branch, image, chat_repo or repo),
            files=files, test_command=test_command,
            chat_repo=Path(chat_repo).resolve() if chat_repo is not None else repo)


def _plan_with_agent(agent, *, repo: Path, branch: str, goal: str, execution_context: str,
                     files: list[str], test_command: list[str],
                     chat_repo: Path, resume: bool, guard=None) -> dict:
    head, context = _read_source(repo, files)
    call_id, digest = _planning_identity(repo, head, goal, context, test_command)
    existing, retry_intent, published = _history(agent, call_id, execution_context, resume=resume)
    intent = agent.state_dir / "planning-intents" / (call_id + ".json")
    record = runtime.project_record(chat_repo)
    bound = str(record.get("chat_url") or "")
    conversation = runtime._chat_id(bound)
    if not bound.startswith("https://chatgpt.com/c/") or not conversation:
        raise OperatorError("project needs an existing bound ChatGPT conversation")
    route = runtime.project_route(chat_repo)
    if existing:
        if (existing.get("source_head") != head or existing.get("goal_sha256") != digest
                or existing.get("conversation_id") != conversation or existing.get("required_chat_route") != route):
            raise OperatorError("existing planning attempt is incomplete or uncertain")
        return {"state": "model_declared_complete" if existing["state"] == "goal_complete" else existing["state"],
                "planning_reused": True, "request_id": call_id, "source_head": head}
    prior = _prior_result(agent, published, head, goal, conversation)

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
    if prior:
        envelope["verified_predecessor"] = prior
    prompt = json.dumps(envelope, separators=(",", ":"), ensure_ascii=False)
    if len(prompt.encode()) > 32768:
        raise OperatorError("bounded planning prompt is too large")

    intent_info = {
        "schema_version": 1, "request_id": call_id,
        "state": "reserved", "conversation_id": conversation,
        "execution_context_sha256": execution_context,
        "required_chat_route": route, "task_sha256": _digest(goal.strip()), "prompt_bytes": len(prompt.encode()),
        "source_head": head, "goal_sha256": digest,
        "prompt_sha256": hashlib.sha256(prompt.encode()).hexdigest(),
        "recorded_at_utc": utc_now().isoformat(),
        "dispatch_hook_version": 1, "pre_dispatch_attempts": 1,
    }
    if retry_intent is not None:
        identity_fields = (
            "schema_version", "request_id", "conversation_id", "source_head",
            "goal_sha256", "prompt_sha256", "dispatch_hook_version", "execution_context_sha256", "required_chat_route",
        )
        if any(key not in retry_intent or retry_intent[key] != intent_info[key] for key in identity_fields):
            raise OperatorError("planning pre-dispatch retry identity changed")
        intent_info["pre_dispatch_attempts"] = retry_intent["pre_dispatch_attempts"] + 1

    def recheck_source():
        if guard is not None:
            guard()
        if _clean_head(repo) != head:
            raise OperatorError("source HEAD changed before planning dispatch")

    answer = _dispatch_once(chat_repo, bound, prompt, intent, intent_info, retry=retry_intent,
                            before_send=recheck_source)
    manifest = _validate_plan(answer, call_id=call_id, head=head, source=context, command=test_command)
    recheck_source()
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
    recheck_source()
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

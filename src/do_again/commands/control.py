"""Verify, cancel and retry against the exact request and terminal Git evidence."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from functools import partial
import hashlib
import json
import math
from pathlib import Path
import re
import subprocess
import sys
import time
import uuid

from ..browser import BrowserError, cdp, ensure_browser_running, project_record, runtime as browser_runtime
from ..browser.dispatch import verified_chat_route
from ..browser.errors import BrowserSubmissionUncertain
from ..browser.runtime import _assistant_snapshot, _find_chatgpt_target, send_message
from ..core import read_canary
from ..core.persistence import reserve_bytes, sync_directory
from ..core.control import (
    CANCELLATION_BYTES, CONTROL_RECORD_BYTES, LEDGER_RECORD_BYTES, cancellation_status, clean_control_head,
    control_git, control_records_at, control_stat, push_control, read_record, single_path_commit, valid_cancellation,
    verified_control_address,
)
from ..core.progress import STOP_STATES, queue_snapshot, receipt_status
from ..core.schema import OperatorError, REQUEST_ID_RE, canonical_json, parse_utc, request_fingerprint, validate_request
from ..service import wakes
from ..supervisor import admission
from ..service.runtime import ServiceError, _default_policy, find_repo, runtime_layout, service_status


def _verification_git(layout, *args, timeout=10.0):
    return control_git(layout.control_worktree, *args, timeout=timeout)


def _verification_binding(layout) -> dict:
    record = project_record(layout.repo)
    url = str(record.get("chat_url") or "")
    if not browser_runtime._chat_id(url):
        raise ServiceError("project has no bound automation chat; run do-again setup")
    address = verified_control_address(layout.repo, layout.control_worktree, layout.remote)
    if (record.get("remote_url") != address
            or record.get("control_branch") != layout.branch or record.get("repo") != str(layout.repo)):
        raise ServiceError("verification project, remote or control branch differs from the bound chat")
    return dict(project=str(layout.repo), control=str(layout.control_worktree), branch=layout.branch,
                remote=record["remote_url"], chat_url=url, route=browser_runtime.project_route(layout.repo))


def _verification_request(rid: str, issued: datetime) -> dict:
    return dict(schema_version=1, request_id=rid, operation="status", issued_at_utc=issued.isoformat(),
                expires_at_utc=(issued + timedelta(minutes=5)).isoformat(), args={}, expected={},
                limits={"timeout_seconds": 30})


def _verification_prompt(request: dict, branch: str) -> str:
    return (
        "Do Again setup verification. Create exactly one control request at "
        f"automation/do_again/requests/{request['request_id']}.json on {branch} "
        "with this exact JSON, then do not create any other request for this verification: "
        + json.dumps(request, sort_keys=True)
    )


def _verification_target(chat_url: str, timeout: float, open_target):
    browser = ensure_browser_running(verify_auth=True)
    port = int(browser.get("port") or 0)
    if not port:
        raise BrowserError("automation browser did not report a CDP port")
    target = _find_chatgpt_target(port, chat_url)
    if target is None:
        target = open_target(port)
    context_deadline = time.monotonic() + 20
    while True:
        try:
            ready = cdp.evaluate(target, "document.readyState", timeout=5.0)
            if ready in {"interactive", "complete"}:
                break
        except BrowserError as exc:
            if not any(part in str(exc) for part in (
                "Cannot find default execution context", "Execution context was destroyed",
            )):
                raise
        if time.monotonic() >= context_deadline:
            raise BrowserError("ChatGPT tab did not become ready. No verification prompt was sent.")
        time.sleep(0.4)
    idle_deadline = time.monotonic() + min(timeout, 45.0)
    while True:
        snapshot = _assistant_snapshot(target)
        if not isinstance(snapshot, dict) or type(snapshot.get("busy")) is not bool:
            raise BrowserError("ChatGPT activity is unknown. No verification prompt was sent.")
        if not snapshot["busy"]:
            return target
        if time.monotonic() >= idle_deadline:
            raise BrowserError("ChatGPT is still generating. No verification prompt was sent.")
        time.sleep(1.0)


def _verification_authority(layout) -> str:
    if service_status(layout.repo).get("running") is not True:
        raise ServiceError("a new verification requires the approved background service to be running")
    try:
        status = admission.require_active(layout.repo, timeout=3.0)
        wakes.generation(status)
        return request_fingerprint(status)
    except OperatorError as exc:
        raise ServiceError("verification requires active project admission") from exc


_SAVED_ROUTE_FIELDS = ("observed_route", "required_route", "prior_matches", "prompt_sha256")


def _opening_scope(root: Path, binding: dict) -> tuple[Path, str, str, str]:
    return root, binding["project"], "verify", browser_runtime._chat_id(binding["chat_url"])


def _opening_digest(path: Path) -> str | None:
    if control_stat(path.parent.parent, path) is None:
        return None
    claim = read_record(path)
    if (set(claim) != {"opened_for", "reserved_at"} or claim["opened_for"] != path.stem
            or type(claim["reserved_at"]) not in (int, float) or not math.isfinite(claim["reserved_at"])
            or claim["reserved_at"] <= 0):
        raise ServiceError("verification tab opening lacks exact evidence")
    return request_fingerprint(claim)


def _send_verification(layout, binding: dict, pending: Path, timeout: float) -> None:
    authority = _verification_authority(layout)
    scope = _opening_scope(pending.parent, binding)
    opening = wakes.target_path(*scope)
    opened = _opening_digest(opening)

    def guard() -> None:
        _control_guard(layout)
        if (runtime_layout(layout.repo) != layout or _verification_binding(layout) != binding
                or _verification_authority(layout) != authority or _opening_digest(opening) != opened):
            raise ServiceError("verification destination or service changed before dispatch")

    def open_target(port: int):
        nonlocal opened
        guard()
        wakes.reserve_target(*scope)
        opened = _opening_digest(opening)
        if opened is None:
            raise ServiceError("missing verification tab reservation")
        created = cdp.create_target(port, binding["chat_url"], background=True)
        guard()
        return created

    target = _verification_target(binding["chat_url"], timeout, open_target)
    request = _verification_request("verify-" + uuid.uuid4().hex[:16], datetime.now(timezone.utc))
    prompt = _verification_prompt(request, layout.branch)
    identity = dict(schema_version=1, request=request, binding_sha256=request_fingerprint(binding),
                    authority_sha256=authority, prompt_sha256=hashlib.sha256(prompt.encode()).hexdigest(),
                    opening_sha256=opened)
    evidence = {}

    def reserve() -> None:
        guard()
        if (not wakes.verified_dispatch(dict(identity, binding=binding), evidence)
                or not evidence.get("target_id") or evidence["target_id"] != target.id):
            raise BrowserError("verification lacks exact Chat route, tab or prompt evidence")
        proof = {key: evidence[key] for key in _SAVED_ROUTE_FIELDS}
        row = dict(identity, dispatch=proof, dispatch_sha256=request_fingerprint(evidence))
        reserve_bytes(pending, canonical_json(dict(row, reservation_sha256=request_fingerprint(row))) + b"\n")

    def before_press() -> bool:
        saved = read_record(pending)
        if (saved.get("dispatch_sha256") != request_fingerprint(evidence)
                or saved.get("authority_sha256") != authority or _pending_request(saved, binding) != request
                or saved.get("opening_sha256") != opened):
            return False
        guard()
        return True

    try:
        send_message(target, prompt, timeout=180.0, wait_for_response=False, expected_chat_url=binding["chat_url"],
                     required_route=binding["route"], evidence=evidence, before_dispatch=reserve,
                     before_press=before_press, verify_reservation=True)
        if not pending.exists():
            raise BrowserSubmissionUncertain("missing verification reservation")
    except (BrowserSubmissionUncertain, TimeoutError, OSError) as exc:
        if not pending.exists():
            reserve_bytes(pending, canonical_json(identity) + b"\n")
        raise ServiceError("verification submission is uncertain. Re-run verify to reconcile without sending.") from exc


def _pending_request(row: dict, binding: dict) -> dict:
    request = row.get("request")
    rid = request.get("request_id") if isinstance(request, dict) else None
    if (not isinstance(rid, str) or not re.fullmatch(r"verify-[0-9a-f]{16}", rid)
            or type(row.get("schema_version")) is not int or row["schema_version"] != 1
            or not re.fullmatch(r"[a-f0-9]{64}", str(row.get("authority_sha256")))
            or not re.fullmatch(r"[a-f0-9]{64}", str(row.get("dispatch_sha256")))
            or row.get("binding_sha256") != request_fingerprint(binding)
            or row.get("reservation_sha256") != request_fingerprint({k: v for k, v in row.items() if k != "reservation_sha256"})
            or not isinstance(row.get("dispatch"), dict)):
        raise ServiceError("unresolved or changed setup verification. Inspect the private verification journal.")
    expected = _verification_request(rid, parse_utc(request.get("issued_at_utc")))
    prompt = _verification_prompt(expected, binding["branch"])
    proof = row["dispatch"]
    if (request_fingerprint(request) != request_fingerprint(expected)
            or hashlib.sha256(prompt.encode()).hexdigest() != row.get("prompt_sha256")
            or set(proof) != set(_SAVED_ROUTE_FIELDS) or not verified_chat_route(proof, binding["route"])
            or type(proof["prior_matches"]) is not int or proof["prior_matches"] != 0
            or proof["prompt_sha256"] != row["prompt_sha256"]):
        raise ServiceError("verification reservation does not match this request, prompt or Chat route")
    return expected


def _verification_records(layout, rid: str, remaining: float, *, kinds=("requests", "receipts")) -> tuple[str, dict]:
    ref = f"refs/remotes/{layout.remote}/{layout.branch}"
    fetched = _verification_git(layout, "fetch", "--quiet", "--no-tags", "--no-write-fetch-head", layout.remote,
                                f"refs/heads/{layout.branch}:{ref}", timeout=min(30.0, remaining))
    if fetched.returncode:
        return "", {}
    rev = _verification_git(layout, "rev-parse", "--verify", ref + "^{commit}")
    head = rev.stdout.strip().decode()
    if rev.returncode or not re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", head):
        raise ServiceError("verification fetch returned an invalid control commit")
    return head, _control_records_at(layout, head, rid, kinds)


def _control_records_at(layout, head: str, rid: str, kinds) -> dict:
    try:
        return control_records_at(lambda *args: _verification_git(layout, *args), head, rid, kinds)
    except OperatorError as exc:
        raise ServiceError(str(exc)) from exc


def _verification_receipt(layout, request: dict, timeout: float) -> tuple[str, dict]:
    rid = request["request_id"]
    fingerprint = request_fingerprint(request)
    deadline = time.monotonic() + timeout
    seen = False
    while (remaining := deadline - time.monotonic()) > 0:
        head, records = _verification_records(layout, rid, remaining)
        if records and request_fingerprint(records.get("requests")) != fingerprint:
            raise ServiceError("verification needs the exact original request in the same commit as its receipt")
        seen = seen or "requests" in records
        if "receipts" in records:
            receipt = records["receipts"]
            ledger = read_record(layout.state_dir / "ledger" / f"{rid}.json", limit=LEDGER_RECORD_BYTES)
            result = receipt.get("result") if isinstance(receipt, dict) else None
            if (not isinstance(receipt, dict) or receipt_status(rid, request, receipt) != "matched"
                    or receipt.get("operation") != "status" or ledger.get("state") != "terminal"
                    or ledger.get("request_fingerprint") != fingerprint
                    or request_fingerprint(ledger.get("receipt")) != request_fingerprint(receipt)):
                raise ServiceError("verification requires a matching execution ledger and Git receipt")
            if receipt["state"] == "succeeded" and (
                    not isinstance(result, dict) or result.get("operation") != "status"
                    or result.get("request_fingerprint") != fingerprint or receipt.get("error")
                    or not isinstance(result.get("result"), dict)):
                raise ServiceError("verification success lacks a bound status result")
            if receipt["state"] == "succeeded":
                started = parse_utc(receipt.get("started_at_utc"))
                finished = parse_utc(receipt.get("finished_at_utc"))
                if (not parse_utc(request["issued_at_utc"]) <= started <= parse_utc(request["expires_at_utc"])
                        or not started <= finished <= datetime.now(timezone.utc) + timedelta(minutes=5)):
                    raise ServiceError("verification status execution times do not match the request")
            return head, receipt
        time.sleep(max(0, min(1.0, deadline - time.monotonic())))
    missing = "receipt" if seen else "control request"
    raise ServiceError(f"verification timed out awaiting the {missing}. Re-run verify to check {rid} without sending.")


def verify_project(path: str = ".", *, timeout_seconds: float = 90.0) -> int:
    try:
        repo = find_repo(path)
        layout = runtime_layout(repo)
        if layout.embedded_chat:
            raise ServiceError("embedded Chat cannot send an ordinary verification")
        if not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
            raise ServiceError("verification timeout must be finite and positive")
        root = layout.state_dir / "verification"
        if layout.state_dir.is_symlink() or root.is_symlink():
            raise ServiceError("indirect verification state")
        pending = root / "pending.json"
        if not layout.browser_enabled and not pending.exists():
            raise ServiceError("end-to-end verification requires browser automation; enable it with do-again setup")
        with browser_runtime._file_lock(root / "verify.lock", timeout=0):
            binding = _verification_binding(layout)
            if not pending.exists() and not pending.is_symlink():
                if not layout.browser_enabled:
                    raise ServiceError("verification requires browser automation")
                _send_verification(layout, binding, pending, timeout_seconds)
            row = read_record(pending)
            request = _pending_request(row, binding)
            rid = request["request_id"]
            head, receipt = _verification_receipt(layout, request, timeout_seconds)
            if (_verification_binding(layout) != binding or runtime_layout(repo) != layout
                    or request_fingerprint(read_record(pending)) != request_fingerprint(row)):
                raise ServiceError("verification binding or journal changed during reconciliation")
            result = dict(row, receipt_sha256=request_fingerprint(receipt), state=receipt["state"])
            history = root / f"{rid}.json"
            try:
                reserve_bytes(history, canonical_json(dict(result, control_head=head)) + b"\n")
            except FileExistsError:
                pass
            previous = read_record(history)
            saved_head = previous.pop("control_head", None)
            if (not isinstance(saved_head, str) or not re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", saved_head)
                    or request_fingerprint(previous) != request_fingerprint(result)
                    or request_fingerprint(read_record(pending)) != request_fingerprint(row)):
                raise ServiceError("verification conflicts with existing completion evidence")
            if row.get("opening_sha256"):
                opening = wakes.target_path(*_opening_scope(root, binding))
                digest = _opening_digest(opening)
                if digest is not None:
                    if digest != row["opening_sha256"]:
                        raise ServiceError("verification tab reservation changed during reconciliation")
                    opening.unlink()
                    sync_directory(opening.parent)
            pending.unlink()
            sync_directory(root)
            if receipt["state"] != "succeeded":
                raise ServiceError("verification request completed with state " + receipt["state"])
        print("SETUP_OK")
        print("verification=end_to_end")
        print(f"verification_request_id={rid}")
        print(f"automation_chat={binding['chat_url']}")
        return 0
    except (ServiceError, BrowserError) as exc:
        print(f"do-again: verify failed: {exc}", file=sys.stderr)
    except (OperatorError, subprocess.TimeoutExpired, OSError, ValueError, RecursionError, OverflowError) as exc:
        print(f"do-again: verify failed: {type(exc).__name__}. Inspect local verification evidence.", file=sys.stderr)
    return 1


def _control_guard(layout, head: str | None = None) -> None:
    try:
        clean_control_head(layout.control_worktree, layout.branch, head)
    except OperatorError as exc:
        raise ServiceError(str(exc)) from exc


def _operator_address(layout, expected: str | None = None) -> str:
    address = verified_control_address(layout.repo, layout.control_worktree, layout.remote)
    if expected is not None and (address != expected or runtime_layout(layout.repo) != layout):
        raise ServiceError("operator control destination changed")
    return address


def _operator_snapshot(layout, rid: str, address: str) -> tuple[str, dict]:
    control = layout.control_worktree
    if control.is_symlink() or layout.state_dir.is_symlink():
        raise ServiceError("indirect control or local state")
    head, records = _verification_records(layout, rid, 30, kinds=("requests", "claims", "receipts", "cancellations"))
    _operator_address(layout, address)
    request = records.get("requests")
    if not head or not isinstance(request, dict) or request.get("request_id") != rid:
        raise ServiceError("could not verify the exact remote request")
    return head, records


def _advance_control(layout, head: str, request: dict) -> None:
    control, rid = layout.control_worktree, request["request_id"]
    _control_guard(layout)
    if _verification_git(layout, "merge", "--ff-only", "--no-edit", "--no-autostash",
                         "--no-overwrite-ignore", f"{head}^{{commit}}").returncode:
        raise ServiceError("control checkout needs reconciliation")
    _control_guard(layout, head)
    path = control / "automation/do_again/requests" / f"{rid}.json"
    if control_stat(control, path) is None or request_fingerprint(read_record(path)) != request_fingerprint(request):
        raise ServiceError("local request differs from remote control evidence")


def _publish_operator_record(layout, head: str, relative: Path, value: dict, message: str, check, address: str) -> None:
    raw = canonical_json(value)
    if len(raw) > CONTROL_RECORD_BYTES:
        raise ServiceError("control record is too large to verify")
    commit = single_path_commit(layout.control_worktree, head, relative, raw, message, immutable=True)
    _control_guard(layout, head)
    check()
    _operator_address(layout, address)
    push_control(layout.control_worktree, layout.remote, layout.branch, head, commit,
                 record=(relative, raw), git=partial(_verification_git, layout), timeout=30, expected_address=address)


def _cancel_guard(layout, rid: str) -> None:
    control = layout.control_worktree
    root = control / "automation/do_again"
    paths = ((control, root / "claims"), (control, root / "receipts"), (layout.state_dir, layout.state_dir / "ledger"))
    for base, directory in paths:
        if control_stat(base, directory / f"{rid}.json") is not None:
            raise ServiceError("request has a claim, receipt or local execution evidence")


def _cancel_snapshot(layout, rid: str, address: str) -> tuple[str, dict, dict | None]:
    head, records = _operator_snapshot(layout, rid, address)
    request = records["requests"]
    if "claims" in records or "receipts" in records:
        raise ServiceError("request is already claimed or terminal")
    marker = records.get("cancellations")
    if "cancellations" in records and not valid_cancellation(rid, request, marker):
        raise ServiceError("invalid or unrelated cancellation marker")
    _advance_control(layout, head, request)
    _cancel_guard(layout, rid)
    expected = "requested" if marker is not None else "absent"
    if cancellation_status(layout.control_worktree, rid, request) != expected:
        raise ServiceError("local cancellation evidence conflicts with the remote request")
    return head, request, marker


def cancel_request(request_id: str, path: str = ".", *, reason: str | None = None) -> int:
    try:
        if not REQUEST_ID_RE.fullmatch(request_id):
            raise ServiceError("invalid request id")
        layout = runtime_layout(find_repo(path))
        address = _operator_address(layout)
        head, request, existing = _cancel_snapshot(layout, request_id, address)
        marker = existing
        if marker is None:
            marker = dict(schema_version=1, request_id=request_id, request_fingerprint=request_fingerprint(request),
                          state="cancelled_before_execution", reason=reason or "cancelled by operator",
                          cancelled_at_utc=datetime.now(timezone.utc).isoformat())
            if len(canonical_json(marker)) > CANCELLATION_BYTES or not valid_cancellation(request_id, request, marker):
                raise ServiceError("invalid or oversized cancellation")
            relative = Path("automation/do_again/cancellations") / f"{request_id}.json"
            _publish_operator_record(layout, head, relative, marker, f"Do Again cancel {request_id}",
                                     lambda: _cancel_guard(layout, request_id), address)
            _, _, confirmed = _cancel_snapshot(layout, request_id, address)
            if confirmed != marker:
                raise ServiceError("cancellation publication could not be confirmed")
        public = {k: marker[k] for k in ("schema_version", "request_id", "request_fingerprint", "state")}
        public.update(cancelled_at_utc=parse_utc(marker["cancelled_at_utc"]).isoformat(),
                      already_requested=existing is not None)
        print(json.dumps(public, indent=2, sort_keys=True))
        return 0
    except ServiceError as exc:
        print(f"do-again: cancel: {exc}", file=sys.stderr)
        return 1
    except (OSError, OperatorError, ValueError, OverflowError, RecursionError, subprocess.SubprocessError):
        print("do-again: cancel: could not verify cancellation evidence", file=sys.stderr)
        return 1


def _retry_guard(layout, request: dict, receipt: dict) -> None:
    rid = request["request_id"]
    if cancellation_status(layout.control_worktree, rid, request) != "absent":
        raise ServiceError("reconcile cancellation evidence before considering further work")
    path = layout.state_dir / "ledger" / f"{rid}.json"
    if control_stat(layout.state_dir, path) is None:
        return
    ledger = read_record(path, limit=LEDGER_RECORD_BYTES)
    if (ledger.get("state") != "terminal" or ledger.get("request_fingerprint") != request_fingerprint(request)
            or not isinstance(ledger.get("receipt"), dict)
            or request_fingerprint(ledger["receipt"]) != request_fingerprint(receipt)):
        raise ServiceError("local execution and terminal receipt do not match")


def _retry_parent(layout, rid: str, address: str) -> tuple[str, dict, dict]:
    head, records = _operator_snapshot(layout, rid, address)
    request, receipt = records["requests"], records.get("receipts")
    if (not isinstance(receipt, dict) or receipt_status(rid, request, receipt) != "matched"
            or receipt.get("state") not in ("failed", "blocked")
            or receipt.get("operation") != request.get("operation")
            or "cancellations" in records):
        raise ServiceError("retry requires a matching failed or blocked receipt without cancellation")
    claim = records.get("claims")
    if "claims" in records and (not isinstance(claim, dict) or claim.get("request_id") != rid
                                 or claim.get("request_fingerprint") != receipt["request_fingerprint"]):
        raise ServiceError("the claim does not match the failed request")
    started = parse_utc(receipt.get("started_at_utc"))
    finished = parse_utc(receipt.get("finished_at_utc"))
    if not parse_utc(request.get("issued_at_utc")) <= started <= finished <= datetime.now(timezone.utc):
        raise ServiceError("could not verify execution order")
    progress = request.get("continuation")
    stopped = ("paused", "completed", "validated_complete", "cancelled")
    if ((progress is not None and (not isinstance(progress, dict) or progress.get("goal_state") in stopped))
            or request.get("operation") == "isolated_patch"):
        raise ServiceError("this operation requires a new scoped request")
    if request.get("operation") == "read_file":
        try:
            read_canary.validate(request, rid, receipt["request_fingerprint"], fresh=False)
        except OperatorError:
            pass
        else:
            raise ServiceError("a one-request read fixture cannot be retried")
    _advance_control(layout, head, request)
    _retry_guard(layout, request, receipt)
    return head, request, receipt


def _retry_body(request: dict, receipt: dict, new_id: str, issued: datetime) -> dict:
    rid = request["request_id"]
    duration = parse_utc(request.get("expires_at_utc")) - parse_utc(request["issued_at_utc"])
    if issued < parse_utc(receipt["finished_at_utc"]) or not timedelta(0) < duration <= timedelta(hours=24):
        raise ServiceError("could not preserve the original retry interval")
    progress = dict(request.get("continuation") or {})
    progress.pop("ci", None)
    acknowledged = progress.get("acknowledged_receipts", [])
    if not isinstance(acknowledged, list):
        raise ServiceError("invalid original acknowledgments")
    if rid not in acknowledged:
        acknowledged = [*acknowledged, rid]
    progress.update(acknowledged_receipts=acknowledged, goal_state="in_progress")
    if "review_notice" not in progress and "summary" not in progress:
        progress["summary"] = f"Retry of {rid} after terminal state {receipt['state']}."
    link = dict(request_id=rid, request_fingerprint=receipt["request_fingerprint"],
                receipt_sha256=request_fingerprint(receipt))
    return dict(request, request_id=new_id, issued_at_utc=issued.isoformat(),
                expires_at_utc=(issued + duration).isoformat(), continuation=progress, retry_of=link)


def _existing_retry(layout, head: str, request: dict, receipt: dict, new_id: str) -> dict | None:
    entries = _control_records_at(layout, head, new_id, ("requests", "claims", "receipts", "cancellations"))
    if not entries:
        return None
    child = entries.get("requests")
    if not isinstance(child, dict):
        raise ServiceError("retry history lacks its request")
    expected = _retry_body(request, receipt, new_id, parse_utc(child.get("issued_at_utc")))
    if request_fingerprint(child) != request_fingerprint(expected):
        raise ServiceError("the existing retry differs from its original request or receipt")
    return child


def _check_retry_history(layout, request: dict) -> None:
    control = layout.control_worktree
    goal_id = (request.get("continuation") or {}).get("goal_id")
    queue = queue_snapshot(control, time.time(), goal_id=goal_id)
    if request["request_id"] not in queue.receipts:
        raise ServiceError("cannot verify the parent in local history")
    if queue.goal.get("request_id") != request["request_id"] and queue.goal.get("goal_state") in STOP_STATES:
        raise ServiceError("a later stop supersedes this attempt. Inspect the latest goal before issuing work")
    directory = control / "automation/do_again/requests"
    for path in directory.glob("retry-????????????????.json"):
        if not re.fullmatch("retry-[0-9a-f]{16}", path.stem):
            continue
        info = control_stat(control, path)
        if info is None or not path.is_file() or info.st_size > CONTROL_RECORD_BYTES:
            raise ServiceError("cannot verify previous retry history")
        prior = read_record(path)
        progress = prior.get("continuation") or {}
        if (isinstance(progress, dict) and request["request_id"] in progress.get("acknowledged_receipts", [])
                and prior.get("operation") == request.get("operation")):
            raise ServiceError(f"inspect the earlier retry {path.stem} before issuing further work")


def retry_request(request_id: str, path: str = ".") -> int:
    try:
        if not REQUEST_ID_RE.fullmatch(request_id):
            raise ServiceError("invalid request id")
        layout = runtime_layout(find_repo(path))
        if layout.embedded_chat:
            raise ServiceError("embedded Chat cannot publish an ordinary retry")
        address = _operator_address(layout)
        head, request, receipt = _retry_parent(layout, request_id, address)
        new_id = "retry-" + request_fingerprint({"retry_parent": request_id})[:32]
        existing = _existing_retry(layout, head, request, receipt, new_id)
        if existing is None:
            _check_retry_history(layout, request)
            child = _retry_body(request, receipt, new_id, datetime.now(timezone.utc))
            policy = read_record(layout.policy_path) if layout.policy_path.exists() else _default_policy()
            validate_request(child, max_ttl_seconds=int(policy.get("max_request_ttl_seconds", 3600)))
            relative = Path("automation/do_again/requests") / f"{new_id}.json"
            _publish_operator_record(layout, head, relative, child, f"Do Again retry {request_id} as {new_id}",
                                     lambda: _retry_guard(layout, request, receipt), address)
            tip, original, terminal = _retry_parent(layout, request_id, address)
            confirmed = _existing_retry(layout, tip, original, terminal, new_id)
            if not confirmed or request_fingerprint(confirmed) != request_fingerprint(child):
                raise ServiceError("retry could not be confirmed. Reconcile the original ID before proceeding")
        print(json.dumps(dict(original_request_id=request_id, new_request_id=new_id, previous_state=receipt["state"],
                              already_requested=existing is not None), indent=2, sort_keys=True))
        return 0
    except ServiceError as exc:
        print(f"do-again: retry: {exc}", file=sys.stderr)
        return 1
    except (OSError, OperatorError, ValueError, TypeError, OverflowError, RecursionError, subprocess.SubprocessError):
        print("do-again: retry: could not verify the request and its terminal evidence", file=sys.stderr)
        return 1

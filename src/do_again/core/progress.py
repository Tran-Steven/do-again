"""Shared interpretation of durable request order for liveness and browser handoff."""
from __future__ import annotations

from dataclasses import dataclass
from itertools import product
from pathlib import Path
import re
from typing import Any

from .control import LEDGER_RECORD_BYTES, cancellation_status, control_stat, read_record
from .schema import OperatorError, REQUEST_ID_RE, parse_utc, request_fingerprint


TERMINAL_STATES = ("succeeded", "failed", "blocked", "blocked_ambiguous_replay", "error", "cancelled")
STOP_STATES = {"completed", "validated_complete", "paused", "cancelled", "blocked"}


def receipt_time(path: Path, payload: dict, issued: float | None, now: float) -> float:
    """Use explicit timestamps for chronology and fall back only when absent."""
    if "finished_at_utc" not in payload:
        return path.stat().st_mtime
    at = parse_utc(payload["finished_at_utc"]).timestamp()
    if at > now + 300 or (issued is not None and at < issued):
        raise OperatorError("inconsistent receipt time")
    return at


def ordered_requests(control: Path, now: float, *, invalid: list[str] | None = None) -> list[tuple[float, str, dict[str, Any]]]:
    """Oldest first. Legacy requests missing the timestamp retain the mtime fallback."""
    rows = []
    for path in (control / "automation/do_again/requests").glob("*.json"):
        try:
            if not re.fullmatch("[A-Za-z0-9_.-]{1,160}", path.stem) or path.stem in {".", ".."}:
                raise OperatorError("invalid request filename")
            payload = read_record(path)
            if payload.get("request_id", path.stem) != path.stem:
                raise OperatorError("unrelated request")
            if "issued_at_utc" in payload:
                issued = parse_utc(payload["issued_at_utc"]).timestamp()
                if issued > now + 300:
                    raise OperatorError("future request")
            else:
                issued = path.stat().st_mtime
        except (OSError, ValueError, OperatorError, OverflowError, RecursionError):
            if invalid is not None:
                invalid.append(path.stem)
            continue
        rows.append((issued, path.stem, payload))
    return sorted(rows, key=lambda row: row[:2])


def receipt_status(rid: str, request: dict | None, receipt: dict) -> str:
    """Classify a receipt against its request, including unbound historical records."""
    if receipt.get("request_id") != rid or "state" in receipt and receipt["state"] not in TERMINAL_STATES:
        return "conflict"
    if request is None:
        return "conflict" if "request_fingerprint" in receipt else "orphan"
    if ("state" not in receipt or request.get("request_id", rid) != rid
            or "operation" in request and receipt.get("operation", request["operation"]) != request["operation"]):
        return "conflict"
    if "request_fingerprint" not in receipt:
        return "legacy"
    if request.get("request_id") != rid:
        return "conflict"
    if receipt["request_fingerprint"] == request_fingerprint(request):
        return "matched"
    legacy = {"args": {}, "expected": {}, "limits": {}} | request
    return "legacy" if receipt["request_fingerprint"] == request_fingerprint(legacy) else "conflict"


def latest_goal(requests: dict[str, dict], receipts: dict[str, dict], cancellations: dict[str, str],
                *, issued: dict[str, float] | None = None) -> dict:
    """The newest continuation governs. A tied stop wins regardless of request IDs."""
    selected = {}
    selected_at = None
    for rid, request in reversed(requests.items()):
        if "continuation" not in request or request["continuation"] is None:
            continue
        at = issued.get(rid) if issued is not None else None
        if at is None and "issued_at_utc" in request:
            at = parse_utc(request["issued_at_utc"]).timestamp()
        if selected and (at is None or at != selected_at):
            break
        continuation = request["continuation"]
        if not isinstance(continuation, dict):
            continuation = {"goal_state": "blocked"}
        state = continuation.get("goal_state", "in_progress")
        goal_id = continuation.get("goal_id")
        if (not isinstance(state, str) or state not in STOP_STATES | {
                "in_progress", "waiting_for_execution", "waiting_for_ci"}):
            state = "blocked"
        if goal_id is not None and (not isinstance(goal_id, str) or goal_id in {".", ".."}
                                    or not re.fullmatch(r"[A-Za-z0-9._-]{1,160}", goal_id)):
            state, goal_id = "blocked", None
        receipt = receipts.get(rid)
        status = receipt_status(rid, request, receipt) if receipt is not None else "pending"
        accepted = status == "matched" and receipt.get("state") == "succeeded"
        if rid in cancellations or (receipt or {}).get("state") == "cancelled":
            state, accepted = "cancelled", False
        elif state not in STOP_STATES and (
                status == "conflict" or (receipt or {}).get("state") in ("blocked", "blocked_ambiguous_replay", "error")
                or state == "waiting_for_ci" and receipt is not None and not accepted):
            state = "blocked"
        result = {"request_id": rid, "request_fingerprint": request_fingerprint(request),
                  "goal_state": state, "goal_id": goal_id, "accepted": accepted}
        if rid in cancellations:
            result["cancellation_status"] = cancellations[rid]
        if state == "waiting_for_ci" and isinstance(continuation.get("ci"), dict):
            result["ci"] = dict(continuation["ci"])
        if state in STOP_STATES or at is None:
            return result
        if not selected:
            selected, selected_at = result, at
    return selected


def cancellation_records(control: Path, requests: dict, receipts: dict, now: float) -> dict[str, str]:
    root = control / "automation/do_again"
    directory = root / "cancellations"
    try:
        if control_stat(control, directory) is None:
            return {}
        names = {p.stem for p in directory.iterdir() if p.suffix == ".json" and p.stem in requests}
    except (OSError, OperatorError):
        return dict.fromkeys(requests, "invalid")
    records = {}
    for rid in names:
        status = cancellation_status(control, rid, requests[rid], now=now)
        if status == "absent" or rid in receipts and receipts[rid].get("state") != "cancelled":
            status = "invalid"
        records[rid] = status
    return records


_INPUT_FIELDS = ("args", "expected", "limits")


def inputs_digest(request: dict) -> str:
    """Use the same empty defaults as validation, without changing the original request hash."""
    return request_fingerprint({"operation": request.get("operation"),
                                **{k: request.get(k, {}) for k in _INPUT_FIELDS}})


def _historical_keys(request: dict, decision: str) -> frozenset[str]:
    """Older reservations hashed omitted fields as null. All eight spellings share one budget."""
    choices = [(None, {}) if request.get(k, {}) == {} else (request[k],) for k in _INPUT_FIELDS]
    keys = set()
    for values in product(*choices):
        digest = request_fingerprint({"operation": request["operation"], **dict(zip(_INPUT_FIELDS, values))})
        keys.add(request_fingerprint({"inputs": digest, "decision": decision}))
    return frozenset(keys)


def _blocker(request: dict, receipt: dict) -> str | None:
    decision = receipt.get("state")
    if (decision not in ("failed", "blocked", "error", "blocked_ambiguous_replay")
            or receipt["binding"] != "matched"):
        return None
    continuation = request.get("continuation")
    return request_fingerprint({"inputs": inputs_digest(request), "decision": decision,
                                "goal": continuation.get("goal_id") if isinstance(continuation, dict) else None})


@dataclass(frozen=True)
class QueueSnapshot:
    goal: dict
    pending: dict[str, float]
    finished: dict[str, float]
    receipts: dict[str, dict]
    invalid: int
    latest: tuple[float, str]
    cancellations: dict[str, str]

    @property
    def latest_bound(self) -> dict:
        receipt = self.receipts.get(self.latest[1], {})
        return receipt if receipt.get("binding") == "matched" and receipt.get("same_goal") else {}

    @property
    def latest_blocker(self) -> str | None:
        return self.latest_bound.get("blocker")

    def stale(self, now: float, timeout: float = 7200.0) -> bool:
        return bool(self.pending) and now - min(self.pending.values()) > timeout


def queue_snapshot(control: Path, now: float, *, goal_id: str | None = None) -> QueueSnapshot:
    """Read the queue once. Retain identifiers and dispositions, never command output."""
    invalid = []
    issued, requests, finished, receipts = {}, {}, {}, {}
    for at, rid, request in ordered_requests(control, now, invalid=invalid):
        issued[rid], requests[rid] = at, request
    for path in (control / "automation/do_again/receipts").glob("*.json"):
        rid = path.stem
        try:
            raw = read_record(path)
            status = receipt_status(rid, requests.get(rid), raw)
            if status == "conflict":
                raise OperatorError("unrelated or incomplete receipt")
            explicit_issue = issued[rid] if "issued_at_utc" in requests.get(rid, {}) else None
            at = receipt_time(path, raw, explicit_issue, now)
            if status != "orphan":
                finished[rid] = at
            receipts[rid] = {key: raw[key] for key in ("request_id", "state", "request_fingerprint", "finished_at_utc")
                             if key in raw}
            receipts[rid]["binding"] = status
            receipts[rid]["blocker"] = _blocker(requests.get(rid, {}), receipts[rid])
        except (OSError, ValueError, OperatorError, OverflowError, RecursionError):
            invalid.append(rid)
    latest = max(((at, rid) for rid, at in finished.items()), default=(0.0, ""))
    pending = {rid: at for rid, at in issued.items() if rid not in receipts}
    cancellations = cancellation_records(control, requests, receipts, now)
    invalid.extend(rid for rid, status in cancellations.items() if status == "invalid")
    for rid in cancellations.keys() & receipts.keys():
        receipts[rid]["blocker"] = None
    relevant = requests if goal_id is None else {
        rid: row for rid, row in requests.items() if isinstance(row.get("continuation"), dict)
        and row["continuation"].get("goal_id") == goal_id
    }
    goal = latest_goal(relevant, receipts, cancellations, issued=issued)
    for rid, receipt in receipts.items():
        continuation = requests.get(rid, {}).get("continuation")
        identifier = continuation.get("goal_id") if isinstance(continuation, dict) else None
        receipt["same_goal"] = identifier == goal.get("goal_id")
    return QueueSnapshot(goal, pending, finished, receipts, len(invalid), latest, cancellations)


def _hypotheses(values: list) -> set[str]:
    if (not isinstance(values, list) or not 1 <= len(values) <= 64
            or not all(isinstance(item, str) and re.fullmatch("[0-9a-f]{64}", item) for item in values)
            or len(set(values)) != len(values)):
        raise OperatorError("invalid reviewed alternatives")
    return set(values)


@dataclass(frozen=True)
class ReviewedProgress:
    key: str
    finished_at: float
    kind: str
    equivalent_keys: frozenset[str]

    def matches(self, key: object) -> bool:
        return isinstance(key, str) and key in self.equivalent_keys


def reviewed_progress(control: Path, state: Path, goal: dict, revision: str, now: float) -> ReviewedProgress | None:
    """Use only operator-owned assessments bound to the executed and published record."""
    try:
        review = read_record(state / "progress_review.json")
    except FileNotFoundError:
        return None
    if review.get("goal_revision") != revision or review.get("goal_id") != goal.get("goal_id"):
        return None
    rid = review.get("request_id")
    decision = review.get("decision_sha256")
    if (type(review.get("schema_version")) is not int or review["schema_version"] != 1
            or not isinstance(rid, str) or not REQUEST_ID_RE.fullmatch(rid)
            or not goal.get("goal_id") or not isinstance(decision, str) or not re.fullmatch("[0-9a-f]{64}", decision)):
        raise OperatorError("review lacks a goal-bound decision identity")
    root = control / "automation/do_again"
    request = read_record(root / "requests" / (rid + ".json"))
    receipt = read_record(root / "receipts" / (rid + ".json"))
    ledger = read_record(state / "ledger" / (rid + ".json"), limit=LEDGER_RECORD_BYTES)
    fingerprint = request_fingerprint(request)
    result = receipt.get("result")
    finished = parse_utc(receipt.get("finished_at_utc")).timestamp()
    started = parse_utc(receipt["started_at_utc"]).timestamp() if "started_at_utc" in receipt else finished
    issued = parse_utc(request["issued_at_utc"]).timestamp() if "issued_at_utc" in request else started
    inputs = inputs_digest(request)
    original = request_fingerprint({k: request.get(k) for k in ("operation", *_INPUT_FIELDS)})
    operation = request.get("operation")
    if (not issued <= started <= finished <= now or receipt_status(rid, request, receipt) != "matched"
            or not isinstance(operation, str) or not operation
            or any(not isinstance(request.get(k, {}), dict) for k in _INPUT_FIELDS)
            or not isinstance(request.get("continuation"), dict)
            or request["continuation"].get("goal_id") != goal["goal_id"]
            or ledger.get("state") != "terminal" or not isinstance(ledger.get("receipt"), dict)
            or request_fingerprint(ledger["receipt"]) != request_fingerprint(receipt)
            or not isinstance(result, dict) or not isinstance(result.get("result"), dict)
            or result.get("operation", operation) != operation
            or any(row.get("request_id", rid) != rid for row in (ledger, result))
            or any(row.get("request_fingerprint") != fingerprint for row in (ledger, receipt, review, result))
            or review.get("receipt_sha256") != request_fingerprint(receipt)
            or review.get("inputs_sha256") not in (inputs, original)
            or review.get("observation_sha256") != request_fingerprint(result)
            or (root / "cancellations" / (rid + ".json")).exists()
            or (root / "cancellations" / (rid + ".json")).is_symlink()):
        raise OperatorError("progress review does not match execution evidence")
    observation = result["result"]
    kind = review.get("kind")
    expected = request.get("expected", {})
    authority = result.get("authority_before", {})
    if not isinstance(authority, dict):
        raise OperatorError("invalid review authority")
    for field in ("repo_head", "repo_branch"):
        if field in expected:
            value = expected[field]
            if (not isinstance(value, str) or not value.strip() or authority.get(field) != value
                    or field == "repo_head" and not re.fullmatch("[0-9a-f]{40}(?:[0-9a-f]{24})?", value)):
                raise OperatorError("review execution differs from the requested source")
    if kind == "correction_applied":
        if (not isinstance(result.get("authority_after"), dict)
                or not isinstance(observation.get("authority"), dict)):
            raise OperatorError("missing correction authority")
        before = authority.get("repo_head")
        after = result["authority_after"].get("repo_head")
        branch = authority.get("repo_branch")
        if (operation != "git_commit" or receipt.get("state") != "succeeded"
                or not isinstance(branch, str) or not branch.strip()
                or result["authority_after"].get("repo_branch") != branch
                or observation["authority"].get("repo_branch") != branch
                or observation.get("state") != "succeeded" or type(observation.get("returncode")) is not int
                or observation["returncode"] != 0 or observation.get("timed_out", False) is not False
                or observation.get("base_sha") != before or observation.get("authority", {}).get("repo_head") != after
                or not isinstance(before, str) or not isinstance(after, str)
                or not re.fullmatch("[0-9a-f]{40}", before) or not re.fullmatch("[0-9a-f]{40}", after)
                or before == after):
            raise OperatorError("no verified correction")
    elif kind == "uncertainty_reduced":
        observed = {}
        for source in (authority, result.get("authority_after", {}), observation.get("authority", {})):
            if not isinstance(source, dict):
                raise OperatorError("review observation changed source")
            for key in ("repo_head", "repo_branch"):
                if key not in source:
                    continue
                value = source[key]
                if (not isinstance(value, str) or not value.strip() or observed.setdefault(key, value) != value
                        or key == "repo_head" and not re.fullmatch("[0-9a-f]{40}(?:[0-9a-f]{24})?", value)):
                    raise OperatorError("review observation changed source")
        rc = observation.get("returncode")
        if (type(rc) is not int or rc < 0 or observation.get("timed_out") is not False
                or receipt.get("state") != ("succeeded" if rc == 0 else "failed")
                or observation.get("state", receipt["state"]) != receipt["state"]
                or not _hypotheses(review.get("after")) < _hypotheses(review.get("before"))):
            raise OperatorError("no reviewed reduction in uncertainty")
    else:
        raise OperatorError("no consequential progress")
    key = request_fingerprint({"inputs": inputs, "decision": decision})
    return ReviewedProgress(key, finished, kind, _historical_keys(request, decision))

"""Shared interpretation of durable request order for liveness and browser handoff."""
from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
import re
import stat
import time
from typing import Any

from .schema import OperatorError, REQUEST_ID_RE, parse_utc, request_fingerprint, unique_object


CANCELLATION_BYTES = 65536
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


def receipt_status(rid: str, request: dict, receipt: dict) -> str:
    """Classify a receipt against its request, including unbound historical records."""
    if (request.get("request_id", rid) != rid or receipt.get("request_id", rid) != rid
            or "state" in receipt and receipt["state"] not in TERMINAL_STATES):
        return "conflict"
    if "request_fingerprint" not in receipt:
        return "legacy"
    if request.get("request_id") != rid or receipt.get("request_id") != rid or "state" not in receipt:
        return "conflict"
    if receipt["request_fingerprint"] == request_fingerprint(request):
        return "matched"
    legacy = {"args": {}, "expected": {}, "limits": {}} | request
    return "legacy" if receipt["request_fingerprint"] == request_fingerprint(legacy) else "conflict"


def latest_goal(requests: dict[str, dict], receipts: dict[str, dict], cancellations: dict[str, str]) -> dict:
    """Use the same ordered inputs for wake decisions and successor context."""
    for rid, request in reversed(requests.items()):
        if "continuation" not in request or request["continuation"] is None:
            continue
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
        return result
    return {}


def read_record(path: Path) -> dict:
    if path.is_symlink() or path.parent.is_symlink():
        raise OperatorError("indirect progress evidence")
    value = json.loads(path.read_bytes(), object_pairs_hook=unique_object)
    if not isinstance(value, dict):
        raise OperatorError("invalid progress evidence")
    return value


def control_stat(control: Path, path: Path) -> os.stat_result | None:
    root = control
    if path == root or not path.is_relative_to(root) or ".." in path.parts:
        raise OperatorError("unsafe isolated control path")
    current = root
    try:
        for name in (".", *path.relative_to(root).parts):
            current /= name
            info = current.lstat()
            if (stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
                    or (current != path and not stat.S_ISDIR(info.st_mode))):
                raise OperatorError("indirect isolated control path")
        return info
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise OperatorError("unreadable isolated control path") from exc

def valid_cancellation(request_id: str, request: dict, marker: dict, *, now: float | None = None) -> bool:
    fields = {"schema_version", "request_id", "request_fingerprint", "state", "reason", "cancelled_at_utc"}
    if (not isinstance(request_id, str) or not REQUEST_ID_RE.fullmatch(request_id)
            or not isinstance(request, dict) or request.get("request_id") != request_id
            or not isinstance(marker, dict) or set(marker) != fields
            or type(marker["schema_version"]) is not int or marker["schema_version"] != 1
            or marker["request_id"] != request_id or marker["state"] != "cancelled_before_execution"
            or not isinstance(marker["reason"], str) or not isinstance(marker["cancelled_at_utc"], str)):
        return False
    try:
        issued = parse_utc(request.get("issued_at_utc")).timestamp()
        cancelled = parse_utc(marker["cancelled_at_utc"]).timestamp()
        return (issued <= cancelled <= (time.time() if now is None else now) + 300
                and marker["request_fingerprint"] == request_fingerprint(request))
    except (OSError, OperatorError, ValueError, TypeError, OverflowError, RecursionError):
        return False


def cancellation_status(control: Path, request_id: str, request: dict, *, now: float | None = None) -> str:
    """An invalid stop marker withholds execution without confirming a cancellation."""
    if (not isinstance(request_id, str) or request_id in {".", ".."}
            or not re.fullmatch(r"[A-Za-z0-9._-]{1,160}", request_id)):
        return "invalid"
    root = control / "automation/do_again"
    path = root / "cancellations" / f"{request_id}.json"
    try:
        info = control_stat(control, path)
        if info is None:
            return "absent"
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > CANCELLATION_BYTES:
            return "invalid"
        row = read_record(path)
    except (OSError, OperatorError, ValueError, OverflowError, RecursionError):
        return "invalid"
    return "requested" if valid_cancellation(request_id, request, row, now=now) else "invalid"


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


def inputs_digest(request: dict) -> str:
    return request_fingerprint({k: request.get(k) for k in ("operation", "args", "expected", "limits")})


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
    def latest_blocker(self) -> str | None:
        return self.receipts.get(self.latest[1], {}).get("blocker")

    def stale(self, now: float, timeout: float = 7200.0) -> bool:
        return bool(self.pending) and now - min(self.pending.values()) > timeout


def queue_snapshot(control: Path, now: float) -> QueueSnapshot:
    """Read the queue once. Retain identifiers and dispositions, never command output."""
    invalid = []
    issued, requests, finished, receipts = {}, {}, {}, {}
    for at, rid, request in ordered_requests(control, now, invalid=invalid):
        issued[rid], requests[rid] = at, request
    for path in (control / "automation/do_again/receipts").glob("*.json"):
        rid = path.stem
        try:
            raw = read_record(path)
            status = receipt_status(rid, requests.get(rid, {}), raw)
            if (status == "conflict" or raw.get("request_id") != rid
                    or rid in requests and "state" not in raw and "finished_at_utc" not in raw):
                raise OperatorError("unrelated or incomplete receipt")
            explicit_issue = issued[rid] if "issued_at_utc" in requests.get(rid, {}) else None
            finished[rid] = receipt_time(path, raw, explicit_issue, now)
            receipts[rid] = {key: raw[key] for key in ("request_id", "state", "request_fingerprint", "finished_at_utc")
                             if key in raw}
            receipts[rid]["binding"] = status if rid in requests else "orphan"
            receipts[rid]["blocker"] = _blocker(requests.get(rid, {}), receipts[rid])
        except (OSError, ValueError, OperatorError, OverflowError, RecursionError):
            invalid.append(rid)
    latest = max(((at, rid) for rid, at in finished.items()), default=(0.0, ""))
    pending = {rid: at for rid, at in issued.items() if rid not in receipts}
    cancellations = cancellation_records(control, requests, receipts, now)
    invalid.extend(rid for rid, status in cancellations.items() if status == "invalid")
    for rid in cancellations.keys() & receipts.keys():
        receipts[rid]["blocker"] = None
    return QueueSnapshot(latest_goal(requests, receipts, cancellations), pending, finished, receipts,
                         len(invalid), latest, cancellations)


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
    ledger = read_record(state / "ledger" / (rid + ".json"))
    fingerprint = request_fingerprint(request)
    result = receipt.get("result")
    finished = parse_utc(receipt.get("finished_at_utc")).timestamp()
    if (finished > now or request.get("request_id") != rid or receipt.get("request_id") != rid
            or not isinstance(request.get("continuation"), dict)
            or request["continuation"].get("goal_id") != goal["goal_id"]
            or ledger.get("state") != "terminal" or not isinstance(ledger.get("receipt"), dict)
            or request_fingerprint(ledger["receipt"]) != request_fingerprint(receipt)
            or not isinstance(result, dict) or not isinstance(result.get("result"), dict)
            or any(row.get("request_fingerprint") != fingerprint for row in (ledger, receipt, review, result))
            or review.get("receipt_sha256") != request_fingerprint(receipt)
            or review.get("inputs_sha256") != inputs_digest(request)
            or review.get("observation_sha256") != request_fingerprint(result)
            or (root / "cancellations" / (rid + ".json")).exists()
            or (root / "cancellations" / (rid + ".json")).is_symlink()):
        raise OperatorError("progress review does not match execution evidence")
    observation = result["result"]
    kind = review.get("kind")
    if kind == "correction_applied":
        if (not isinstance(result.get("authority_before"), dict)
                or not isinstance(result.get("authority_after"), dict)
                or not isinstance(observation.get("authority"), dict)):
            raise OperatorError("missing correction authority")
        before = result["authority_before"].get("repo_head")
        after = result["authority_after"].get("repo_head")
        if (request.get("operation") != "git_commit" or receipt.get("state") != "succeeded"
                or observation.get("state") != "succeeded" or type(observation.get("returncode")) is not int
                or observation["returncode"] != 0 or observation.get("timed_out", False) is not False
                or observation.get("base_sha") != before or observation.get("authority", {}).get("repo_head") != after
                or not isinstance(before, str) or not isinstance(after, str)
                or not re.fullmatch("[0-9a-f]{40}", before) or not re.fullmatch("[0-9a-f]{40}", after)
                or before == after):
            raise OperatorError("no verified correction")
    elif kind == "uncertainty_reduced":
        rc = observation.get("returncode")
        if (type(rc) is not int or rc < 0 or observation.get("timed_out") is not False
                or receipt.get("state") != ("succeeded" if rc == 0 else "failed")
                or not _hypotheses(review.get("after")) < _hypotheses(review.get("before"))):
            raise OperatorError("no reviewed reduction in uncertainty")
    else:
        raise OperatorError("no consequential progress")
    return ReviewedProgress(request_fingerprint({"inputs": inputs_digest(request), "decision": decision}), finished, kind)

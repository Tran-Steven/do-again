"""Shared interpretation of durable request order for liveness and browser handoff."""
from __future__ import annotations

import json
from pathlib import Path
import re
from typing import Any

from .schema import OperatorError, REQUEST_ID_RE, parse_utc, request_fingerprint


def record_time(path: Path, field: str, payload: dict | None = None) -> float:
    try:
        if payload is None:
            payload = json.loads(path.read_bytes())
        if isinstance(payload, dict):
            return parse_utc(payload.get(field)).timestamp()
    except (OSError, ValueError, OperatorError, OverflowError):
        pass
    return path.stat().st_mtime


def ordered_requests(control: Path, now: float) -> list[tuple[float, str, dict[str, Any]]]:
    """Oldest first. Legacy requests missing the timestamp retain the mtime fallback."""
    rows = []
    for path in (control / "automation/do_again/requests").glob("*.json"):
        try:
            if path.is_symlink():
                continue
            payload = json.loads(path.read_bytes())
            if not isinstance(payload, dict) or payload.get("request_id", path.stem) != path.stem:
                continue
            if "issued_at_utc" in payload:
                issued = parse_utc(payload["issued_at_utc"]).timestamp()
                if issued > now + 300:
                    continue
            else:
                issued = path.stat().st_mtime
        except (OSError, ValueError, OperatorError, OverflowError):
            continue
        rows.append((issued, path.stem, payload))
    return sorted(rows, key=lambda row: row[:2])


def _object(path: Path) -> dict:
    if path.is_symlink() or path.parent.is_symlink():
        raise OperatorError("indirect progress evidence")
    value = json.loads(path.read_bytes())
    if not isinstance(value, dict):
        raise OperatorError("invalid progress evidence")
    return value


def inputs_digest(request: dict) -> str:
    return request_fingerprint({k: request.get(k) for k in ("operation", "args", "expected", "limits")})


def blocker(control: Path, receipt_id: str) -> str | None:
    root = control / "automation/do_again"
    if not REQUEST_ID_RE.fullmatch(receipt_id):
        return None
    try:
        request = _object(root / "requests" / (receipt_id + ".json"))
        receipt = _object(root / "receipts" / (receipt_id + ".json"))
    except FileNotFoundError:
        return None
    decision = receipt.get("state")
    if (decision not in ("failed", "blocked", "error", "blocked_ambiguous_replay")
            or request.get("request_id") != receipt_id or receipt.get("request_id") != receipt_id
            or receipt.get("request_fingerprint") != request_fingerprint(request)):
        return None
    continuation = request.get("continuation")
    return request_fingerprint({"inputs": inputs_digest(request), "decision": decision,
                                "goal": continuation.get("goal_id") if isinstance(continuation, dict) else None})


def _hypotheses(values: list) -> set[str]:
    if (not isinstance(values, list) or not 1 <= len(values) <= 64
            or not all(isinstance(item, str) and re.fullmatch("[0-9a-f]{64}", item) for item in values)
            or len(set(values)) != len(values)):
        raise OperatorError("invalid reviewed alternatives")
    return set(values)


def reviewed_progress(control: Path, state: Path, goal: dict, revision: str, now: float) -> tuple[str, float] | None:
    """Use only operator-owned assessments bound to the executed and published record."""
    try:
        review = _object(state / "progress_review.json")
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
    request = _object(root / "requests" / (rid + ".json"))
    receipt = _object(root / "receipts" / (rid + ".json"))
    ledger = _object(state / "ledger" / (rid + ".json"))
    fingerprint = request_fingerprint(request)
    result = receipt.get("result")
    finished = parse_utc(receipt.get("finished_at_utc")).timestamp()
    if (finished > now or request.get("request_id") != rid or receipt.get("request_id") != rid
            or request.get("continuation", {}).get("goal_id") != goal["goal_id"]
            or ledger.get("state") != "terminal" or ledger.get("receipt") != receipt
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
        before = result.get("authority_before", {}).get("repo_head")
        after = result.get("authority_after", {}).get("repo_head")
        if (request.get("operation") != "git_commit" or receipt.get("state") != "succeeded"
                or observation.get("state") != "succeeded" or observation.get("returncode") != 0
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
    return request_fingerprint({"inputs": inputs_digest(request), "decision": decision}), finished

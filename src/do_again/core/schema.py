from __future__ import annotations

import hashlib
import json
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .persistence import replace_bytes

REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9._-]{8,160}$")
OPERATION_RE = re.compile(r"^[a-z][a-z0-9_]{1,63}$")


class OperatorError(RuntimeError):
    pass


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def parse_utc(value: str) -> datetime:
    text = str(value or "").strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        result = datetime.fromisoformat(text)
    except ValueError as exc:
        raise OperatorError(f"invalid UTC timestamp: {value!r}") from exc
    if result.tzinfo is None:
        raise OperatorError(f"timestamp must be timezone-aware: {value!r}")
    return result.astimezone(timezone.utc)


def canonical_json(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def request_fingerprint(request: dict[str, Any]) -> str:
    return hashlib.sha256(canonical_json(request)).hexdigest()


def read_json(path: Path) -> Any:
    with path.open("r", encoding="utf-8") as handle:
        return json.load(handle, object_pairs_hook=unique_object)


def atomic_json(path: Path, value: Any, *, max_bytes: int | None = None) -> None:
    text = json.dumps(value, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    data = text.replace("\n", os.linesep).encode("utf-8")
    if max_bytes is not None and (type(max_bytes) is not int or len(data) > max_bytes):
        raise OperatorError("journal would exceed its byte limit")
    replace_bytes(path, data)


def checked_review_notice(item: Any) -> dict[str, str]:
    expected = dict(protocol="optional-review-notice-1", origin="human_diagnostic",
                    scope="development_only", certainty="unverified", status="unresolved")
    if (not isinstance(item, dict) or set(item) != expected.keys() | {"case_sha256", "revision_sha256", "basis"}
            or any(item[k] != value for k, value in expected.items())
            or any(not isinstance(item[k], str) or not re.fullmatch("[0-9a-f]{64}", item[k])
                   for k in ("case_sha256", "revision_sha256"))
            or item["basis"] not in ("context", "plausibility", "recollection", "preference", "uncertain", "mixed")):
        raise OperatorError("review notice must be a provisional development reference")
    return dict(item)


_REVIEW_MARKERS = re.compile(
    r"""human_diagnostic|optional-review-(?:[a-z]+-)?[0-9]+\b|"""
    r"""['"](?:diagnostic_only|review_notice|review_references)\\*['"]\s*:""",
    re.I,
)


def ordinary_summary(value: Any) -> bool:
    return isinstance(value, str) and len(value.strip()) <= 2000 and not _REVIEW_MARKERS.search(value)


def unique_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate JSON field")
    return result


def checked_ci(ci: dict) -> dict:
    if not isinstance(ci, dict):
        raise OperatorError("continuation.ci must be an object")
    repository = ci.get("repository")
    run_id = ci.get("run_id")
    head_sha = ci.get("head_sha")
    if (not isinstance(repository, str)
            or not re.fullmatch(r"[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}", repository)
            or any(part in {".", ".."} for part in repository.split("/"))):
        raise OperatorError("continuation.ci.repository must identify an owner/repository")
    if not isinstance(run_id, int) or isinstance(run_id, bool) or run_id <= 0:
        raise OperatorError("continuation.ci.run_id must be a positive integer")
    if type(ci.get("run_attempt", 1)) is not int or ci.get("run_attempt", 1) <= 0:
        raise OperatorError("continuation.ci.run_attempt must be a positive integer")
    if not isinstance(head_sha, str) or not re.fullmatch(r"[0-9a-fA-F]{40}", head_sha):
        raise OperatorError("continuation.ci.head_sha must be a 40-character commit SHA")
    result = {
        "repository": repository,
        "run_id": run_id,
        "head_sha": head_sha.lower(),
    }
    if "run_attempt" in ci:
        result["run_attempt"] = ci["run_attempt"]
    return result

def validate_request(
    request: Any,
    *,
    max_ttl_seconds: int,
    max_future_skew_seconds: int = 300,
) -> dict[str, Any]:
    if not isinstance(request, dict):
        raise OperatorError("request must be an object")
    if request.get("schema_version") != 1:
        raise OperatorError("unsupported request schema")
    request_id = request.get("request_id")
    if not isinstance(request_id, str) or not REQUEST_ID_RE.fullmatch(request_id):
        raise OperatorError("invalid request_id")
    operation = request.get("operation")
    if not isinstance(operation, str) or not OPERATION_RE.fullmatch(operation):
        raise OperatorError("invalid operation")
    issued = parse_utc(request.get("issued_at_utc"))
    expires = parse_utc(request.get("expires_at_utc"))
    now = utc_now()
    if issued > now + timedelta(seconds=max_future_skew_seconds):
        raise OperatorError(
            f"request issued_at_utc is more than {max_future_skew_seconds}s in the future"
        )
    if expires <= issued:
        raise OperatorError("request expiry must follow issuance")
    ttl = (expires - issued).total_seconds()
    if ttl > max_ttl_seconds:
        raise OperatorError(f"request TTL exceeds {max_ttl_seconds}s")
    if now > expires:
        raise OperatorError("request expired")
    args = request.get("args", {})
    expected = request.get("expected", {})
    limits = request.get("limits", {})
    if not isinstance(args, dict):
        raise OperatorError("args must be an object")
    if not isinstance(expected, dict):
        raise OperatorError("expected must be an object")
    if not isinstance(limits, dict):
        raise OperatorError("limits must be an object")
    continuation = request.get("continuation")
    if continuation is not None:
        if not isinstance(continuation, dict):
            raise OperatorError("continuation must be an object")
        acknowledged = continuation.get("acknowledged_receipts", [])
        if not isinstance(acknowledged, list) or any(
            not isinstance(value, str) or not REQUEST_ID_RE.fullmatch(value)
            for value in acknowledged
        ):
            raise OperatorError("continuation.acknowledged_receipts must be valid request IDs")
        if len(set(acknowledged)) != len(acknowledged):
            raise OperatorError("continuation.acknowledged_receipts must not contain duplicates")
        goal_state = continuation.get("goal_state", "in_progress")
        allowed_goal_states = {
            "in_progress",
            "waiting_for_ci",
            "waiting_for_execution",
            "blocked",
            "paused",
            "validated_complete",
            "completed",
        }
        if goal_state not in allowed_goal_states:
            raise OperatorError(
                "continuation.goal_state must be one of "
                "in_progress, waiting_for_ci, waiting_for_execution, blocked, paused, "
                "validated_complete, or completed"
            )
        goal_id = continuation.get("goal_id")
        if goal_id is not None and (
            not isinstance(goal_id, str) or not REQUEST_ID_RE.fullmatch(goal_id)
        ):
            raise OperatorError("continuation.goal_id must be a valid identifier")
        summary = continuation.get("summary")
        if summary is not None and not ordinary_summary(summary):
            raise OperatorError("continuation.summary must be a short work summary without diagnostic feedback")
        normalized_continuation = {
            "acknowledged_receipts": acknowledged,
            "goal_state": goal_state,
        }
        if "review_notice" in continuation:
            if (summary is not None or not goal_id or goal_state != "in_progress"
                    or set(continuation) - {"goal_id", "goal_state", "acknowledged_receipts", "review_notice"}):
                raise OperatorError("a notice cannot set an objective or change the work state")
            normalized_continuation["review_notice"] = checked_review_notice(continuation["review_notice"])
        ci = continuation.get("ci")
        if ci is not None:
            if goal_state != "waiting_for_ci":
                raise OperatorError("continuation.ci is only valid for waiting_for_ci")
            normalized_continuation["ci"] = checked_ci(ci)
        elif goal_state == "waiting_for_ci":
            raise OperatorError("waiting_for_ci requires continuation.ci")
        if goal_id is not None:
            normalized_continuation["goal_id"] = goal_id
        if summary is not None:
            normalized_continuation["summary"] = summary.strip()
    else:
        normalized_continuation = None
    normalized = dict(request)
    normalized["args"] = args
    normalized["expected"] = expected
    normalized["limits"] = limits
    if normalized_continuation is not None:
        normalized["continuation"] = normalized_continuation
    return normalized


def expand_path(value: str, *, repo: Path) -> Path:
    text = str(value).replace("$REPO", str(repo)).replace("$HOME", str(Path.home()))
    return Path(os.path.expanduser(text)).resolve()


def path_within(path: Path, roots: list[Path]) -> bool:
    resolved = path.resolve()
    for root in roots:
        try:
            resolved.relative_to(root.resolve())
            return True
        except ValueError:
            continue
    return False

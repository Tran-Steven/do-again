"""One receipt acknowledgment protocol for notifications, reconciliation and the canary."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import math
from pathlib import Path
import re
import time

from ..browser import runtime
from ..browser.dispatch import verified_dispatch
from ..browser.exchange import stable_reply as observe_reply
from ..browser.errors import BrowserSubmissionUncertain
from ..browser.notifications import challenge, marker_for
from ..core.schema import request_fingerprint


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _binding(repo: Path, chat_url: str) -> tuple[str, dict | None]:
    record = runtime.project_record(repo)
    if (not isinstance(chat_url, str) or not runtime._chat_id(chat_url)
            or record.get("chat_url") != chat_url):
        raise BrowserSubmissionUncertain("receipt belongs to a different conversation")
    branch = record.get("control_branch", "operator-control")
    if not isinstance(branch, str):
        raise BrowserSubmissionUncertain("unknown control branch")
    return branch, runtime.project_route(repo)


def reservation(repo: Path, receipts: list[dict], token: str, mode: str, chat_url: str,
                proof: dict, first_seen: float) -> dict:
    branch, required = _binding(repo, chat_url)
    prompt, _ = challenge(receipts, branch, token, mode)
    if (type(first_seen) not in (int, float) or not math.isfinite(first_seen) or first_seen <= 0
            or not verified_dispatch(proof, required, _digest(prompt)) or proof.get("control_branch") != branch):
        raise BrowserSubmissionUncertain("unbound prompt, conversation turn, branch or Chat route")
    runtime.check_destination(chat_url, proof.get("chat_url", ""))
    ids = [receipt["request_id"] for receipt in receipts]
    row = {
        "schema_version": 2, "state": "dispatching", "mode": mode, "reservation_id": token,
        "request_ids": ids, "batch_marker": marker_for(ids), "chat_url": chat_url,
        "first_seen_epoch": first_seen, "dispatch": dict(proof),
        "request_fingerprints": {r["request_id"]: r["request_fingerprint"] for r in receipts},
        "receipt_fingerprints": {r["request_id"]: request_fingerprint(r) for r in receipts},
    }
    return dict(row, reservation_sha256=request_fingerprint(row))


def validate(repo: Path, receipts: list[dict], row: dict, mode: str) -> tuple[str, str]:
    if (not isinstance(row, dict) or not isinstance(row.get("dispatch"), dict)
            or not isinstance(row.get("reservation_id"), str)):
        raise BrowserSubmissionUncertain("missing pre-gesture evidence; preserve for reconciliation")
    expected = reservation(repo, receipts, row["reservation_id"], mode, row.get("chat_url"),
                           row["dispatch"], row.get("first_seen_epoch"))
    if any(row.get(k) != value for k, value in expected.items()):
        raise BrowserSubmissionUncertain("receipt reservation changed")
    return challenge(receipts, row["dispatch"]["control_branch"], row["reservation_id"], mode)


@dataclass(frozen=True)
class Confirmation:
    reservation_sha256: str
    source_sha256: str
    record: dict


def stable_reply(repo: Path, target, receipts: list[dict], row: dict, mode: str) -> Confirmation | None:
    prompt, expected = validate(repo, receipts, row, mode)
    proof = row["dispatch"]
    identity = stable_turn(target, row["chat_url"], proof, prompt, expected)
    if identity is None:
        return None
    validate(repo, receipts, row, mode)
    proof_record = _confirmation_record(proof, mode, expected, _digest("|".join(identity)))
    return Confirmation(row["reservation_sha256"], request_fingerprint(row), proof_record)


def _confirmation_record(proof: dict, mode: str, expected: str, turns_digest: str) -> dict:
    record = {
        "kind": {"notification": "bound_receipt_reply", "probe": "bound_read_only_probe",
                 "canary": "bound_canary_reply"}[mode],
        "dispatch": proof, "reply_sha256": _digest(expected), "turns_sha256": turns_digest,
        "accepted_user_turns": proof["prior_user_turns"] + 1, "receipt_fields_matched": True,
        "receipt_fetch_observed": False, "goal_transition_observed": False,
    }
    return dict(record, confirmation_sha256=request_fingerprint(record))


def validate_confirmation(repo: Path, receipts: list[dict], row: dict, mode: str, record: dict) -> None:
    _, expected = validate(repo, receipts, row, mode)
    turns = record.get("turns_sha256") if isinstance(record, dict) else None
    if (not isinstance(turns, str) or not re.fullmatch("[a-f0-9]{64}", turns)
            or request_fingerprint(record) != request_fingerprint(
                _confirmation_record(row["dispatch"], mode, expected, turns))):
        raise BrowserSubmissionUncertain("incomplete or inconsistent saved reply evidence")


def stable_turn(target, url: str, proof: dict, prompt: str, expected: str) -> tuple[str, str] | None:
    reply = observe_reply(target, url, proof, prompt, pause=time.sleep)
    if reply is None or reply.text != expected:
        return None
    return reply.user_id, reply.assistant_id

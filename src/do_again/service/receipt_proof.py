"""One receipt acknowledgment protocol for notifications, reconciliation and the canary."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import math
from pathlib import Path
import re
import time

from ..browser import runtime
from ..browser.errors import BrowserError, BrowserSubmissionUncertain
from ..browser.notifications import challenge, marker_for
from ..core.schema import request_fingerprint


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _id(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch("[A-Za-z0-9_-]{1,160}", value) is not None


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
    prior = proof.get("prior_user_turns")
    assistants = proof.get("prior_assistant_turns")
    observed = proof.get("observed_route")
    if (type(first_seen) not in (int, float) or not math.isfinite(first_seen) or first_seen <= 0
            or type(prior) is not int or prior < 0 or type(assistants) is not int or assistants < 0
            or not _id(proof.get("target_id"))
            or (prior > 0 and not _id(proof.get("prior_user_id")))
            or (prior == 0 and proof.get("prior_user_id") is not None)
            or type(proof.get("prior_matches")) is not int or proof["prior_matches"] != 0
            or proof.get("prompt_sha256") != _digest(prompt)
            or proof.get("control_branch") != branch
            or "required_route" not in proof or proof["required_route"] != required
            or not isinstance(observed, dict) or observed.get("surface") != "Chat"
            or not re.fullmatch(r"GPT-[0-9]+\.[0-9]+", str(observed.get("model")))
            or observed.get("effort") not in ("Low", "Medium", "High", "Extra High")
            or (required is not None and observed != required)):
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
    if proof.get("prompt_sha256") != _digest(prompt):
        return None
    previous = None
    users = proof["prior_user_turns"] + 1
    for sample in range(2):
        if sample:
            time.sleep(1.0)
        try:
            answer = runtime._answer_state(target, prompt, users)
            runtime.check_destination(url, answer.get("url", ""))
            observed = runtime.observe_route(answer, proof["required_route"])
        except BrowserError:
            return None
        identity = (answer.get("user_id"), answer.get("assistant_id"))
        if (answer.get("busy") is not False or answer.get("accepted") is not True
                or type(answer.get("matching_users")) is not int or answer["matching_users"] != 1
                or answer.get("users") != users or answer.get("count") != proof["prior_assistant_turns"] + 1
                or answer.get("following") != 1 or observed != proof["observed_route"]
                or answer.get("previous_user_id") != proof.get("prior_user_id")
                or not all(_id(item) for item in identity) or len(set(identity)) != 2
                or proof.get("prior_user_id") in identity or (previous and previous != identity)
                or runtime._normalize_assistant_text(answer.get("latest")) != expected):
            return None
        previous = identity
    return previous

"""One project-authorized Chat turn, with durable reservation and read-only recovery."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import re
import stat
import time
from typing import Callable

from ..core.control import read_journal
from ..core.persistence import exclusive_guard, reserve_bytes, sync_directory
from ..core.schema import OperatorError, canonical_json, request_fingerprint
from . import runtime
from .dispatch import chat_id, check_destination, reply_turn, valid_turn_id, verified_chat_route, verified_dispatch
from .errors import BrowserError, BrowserSubmissionUncertain
from .handoff import CHATGPT_URL, PROMPT_LIMIT
from .storage import utc_now


@dataclass(frozen=True)
class Reply:
    text: str
    user_id: str
    assistant_id: str


def stable_reply(target, url: str, proof: dict, prompt: str, *, pause=None) -> Reply | None:
    """Observe an exact prompt and one following, complete, unchanged assistant turn."""
    if proof.get("prompt_sha256") != hashlib.sha256(prompt.encode()).hexdigest():
        return None
    previous = None
    for observation in range(2):
        if observation:
            (pause or time.sleep)(1.0)
        try:
            answer = runtime._answer_state(target, prompt, proof["prior_user_turns"] + 1)
            check_destination(url, answer.get("url"))
            user, assistant = reply_turn(answer, proof)
        except BrowserError:
            return None
        text = runtime._normalize_assistant_text(answer.get("latest"))
        current = Reply(text, user, assistant)
        if not text or len(text.encode()) > 65536 or (previous and previous != current):
            return None
        previous = current
    return previous


def _record(path: Path) -> dict | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise BrowserSubmissionUncertain("indirect or incomplete turn record")
    try:
        record = read_journal(path, "turn record", limit=16384)
        checksum = record.pop("sha256", None)
        if checksum != request_fingerprint(record):
            raise OperatorError("inconsistent turn record")
        return record
    except (OperatorError, ValueError, RecursionError):
        raise BrowserSubmissionUncertain("preserve the unreadable turn record") from None


def _reserve(path: Path, value: dict) -> None:
    data = canonical_json(dict(value, sha256=request_fingerprint(value)))
    if len(data) > 16384:
        raise BrowserError("turn evidence exceeds its limit")
    reserve_bytes(path, data)
    if _record(path) != value:
        raise BrowserSubmissionUncertain("turn publication needs reconciliation")


def _admit(guard: Callable[[], bool]) -> None:
    if guard() is not True:
        raise BrowserError("project no longer authorizes this turn")


def _check_proof(request: dict, evidence: dict) -> None:
    if not verified_dispatch(evidence, request["route"], request["prompt_sha256"]):
        raise BrowserSubmissionUncertain("turn reservation does not match the request")
    check_destination(request["destination"], evidence.get("chat_url"))


def _accepted(saved: dict, request: dict) -> dict:
    if (saved.get("request") != request or not valid_turn_id(saved.get("user_id"))
            or not isinstance(saved.get("dispatch"), dict)
            or saved["user_id"] == saved["dispatch"].get("prior_user_id")):
        raise BrowserSubmissionUncertain("delivery identity reused or acceptance incomplete")
    _check_proof(request, saved["dispatch"])
    check_destination(request["destination"], saved.get("chat_url"), after=True)
    return saved


def _receipt(root: Path, key: str) -> Path:
    return root / (hashlib.sha256(key.encode()).hexdigest() + ".json")


def deliver(root: Path, target, prompt: str, *, key: str, destination: str, route: dict,
            guard: Callable[[], bool], observe_only: bool = False) -> dict:
    """Use one private root per project and one stable key per authorized operation."""
    if (not isinstance(key, str) or not re.fullmatch(r"[A-Za-z0-9._:-]{1,180}", key)
            or not isinstance(prompt, str) or not prompt.strip() or len(prompt.encode()) > PROMPT_LIMIT
            or destination != CHATGPT_URL and not chat_id(destination)
            or not verified_chat_route(dict(required_route=route, observed_route=route), route)):
        raise BrowserError("invalid turn, destination or missing explicit Chat route")
    request = dict(version=1, key=key, destination=destination, route=dict(route),
                   prompt_sha256=hashlib.sha256(prompt.encode()).hexdigest(), prompt_bytes=len(prompt.encode()))
    if root.is_symlink() or root.parent.is_symlink():
        raise BrowserError("indirect project journal")
    if not root.exists():
        if observe_only:
            raise BrowserSubmissionUncertain("no prior reservation to reconcile")
        root.mkdir(mode=0o700, exist_ok=True)
        sync_directory(root.parent)
    if os.name == "posix" and (root.stat().st_uid != os.geteuid() or root.stat().st_mode & 0o077):
        raise BrowserError("project journal must be private")
    with exclusive_guard(root / "writer.lock", time.monotonic() + 2) as acquired:
        if not acquired:
            raise BrowserError("project delivery already in progress")
        return _deliver(root, target, prompt, request, guard, observe_only)


def _deliver(root, target, prompt, request, guard, observe_only):
    active = root / "pending.json"
    receipt = _receipt(root, request["key"])
    pending = _record(active)
    if pending is not None:
        prior = pending.get("request")
        if not isinstance(prior, dict) or not isinstance(prior.get("key"), str):
            raise BrowserSubmissionUncertain("incomplete pending turn")
        completed = _record(_receipt(root, prior["key"]))
        if completed is not None:
            if completed.get("dispatch") != pending.get("dispatch"):
                raise BrowserSubmissionUncertain("previous reservation and acceptance disagree")
            _accepted(completed, prior)
            active.unlink()
            sync_directory(root)
            pending = None
        elif prior != request:
            raise BrowserSubmissionUncertain("reconcile the outstanding turn before changing work")
    saved = _record(receipt)
    if saved is not None:
        return _accepted(saved, request)
    _admit(guard)
    if pending is not None:
        proof = pending.get("dispatch")
        _check_proof(request, proof)
        if target.id != proof["target_id"]:
            raise BrowserSubmissionUncertain("the original Chat target is required for reconciliation")
        check_destination(request["destination"], target.url, after=True)
        reply = stable_reply(target, target.url, proof, prompt)
        if reply is None:
            raise BrowserSubmissionUncertain("original turn remains unresolved")
        user_id, url = reply.user_id, target.url
    else:
        if observe_only:
            raise BrowserSubmissionUncertain("previous sender left no verifiable turn reservation")
        proof = {}

        def reserve():
            _admit(guard)
            _check_proof(request, proof)
            _reserve(active, dict(request=request, dispatch=proof, reserved_at=utc_now()))

        result = runtime.send_message(target, prompt, expected_chat_url=request["destination"],
                                      required_route=request["route"], wait_for_response=False,
                                      verify_reservation=True, before_dispatch=reserve, evidence=proof)
        user_id, url = result.get("user_id"), result.get("chat_url")
    current = _record(active)
    if not current or current.get("request") != request or current.get("dispatch") != proof:
        raise BrowserSubmissionUncertain("original turn reservation changed")
    saved = dict(current, user_id=user_id, chat_url=url, accepted_at=utc_now())
    _reserve(receipt, _accepted(saved, request))
    active.unlink()
    sync_directory(root)
    return saved


def receive(root: Path, target, prompt: str, *, key: str, destination: str, route: dict,
            guard: Callable[[], bool]) -> Reply | None:
    """Never dispatch when looking for a delayed response, including after a restart."""
    record = deliver(root, target, prompt, key=key, destination=destination, route=route,
                     guard=guard, observe_only=True)
    _admit(guard)
    check_destination(record["chat_url"], target.url)
    reply = stable_reply(target, record["chat_url"], record["dispatch"], prompt)
    if reply is not None:
        if reply.user_id != record["user_id"]:
            raise BrowserSubmissionUncertain("response follows a different user turn")
        identity = dict(receipt_sha256=request_fingerprint(record), assistant_id=reply.assistant_id,
                        reply_sha256=hashlib.sha256(reply.text.encode()).hexdigest())
        path = _receipt(root, key).with_suffix(".reply")
        if _record(path) is None:
            try:
                _reserve(path, identity)
            except FileExistsError:
                pass
        if _record(path) != identity:
            raise BrowserSubmissionUncertain("observed reply changed after acceptance")
    _admit(guard)
    return reply

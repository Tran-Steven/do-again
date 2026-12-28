"""One project-authorized Chat turn, with durable reservation and read-only recovery."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import re
import stat
import time
from typing import Callable

from ..core.control import control_stat, read_journal
from ..core.persistence import exclusive_guard, reserve_bytes, sync_directory
from ..core.schema import OperatorError, canonical_json, parse_utc, request_fingerprint
from ..supervisor.admission import DeliveryLimitReached
from . import runtime
from .dispatch import chat_id, check_destination, reply_turn, valid_turn_id, verified_chat_route, verified_dispatch
from .errors import BrowserError, BrowserSubmissionUncertain
from .handoff import CHATGPT_URL, PROMPT_LIMIT
from .observations import review_tail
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
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or os.name == "posix" and (info.st_uid != os.geteuid() or info.st_mode & 0o077)):
        raise BrowserSubmissionUncertain("indirect or incomplete turn record")
    try:
        record = read_journal(path, "turn record", limit=16384)
        checksum = record.pop("sha256", None)
        if (checksum != request_fingerprint(record) or not os.path.samestat(info, path.lstat())
                or path.stat().st_ctime_ns != info.st_ctime_ns):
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


class UnsubmittedHandoff(BrowserError):
    """An inserted handoff draft was never reserved. Return navigation was requested."""


def deliver(root: Path, target, prompt: str, *, key: str, destination: str, route: dict,
            guard: Callable[[], bool], observe_only: bool = False, fence=None, predecessor=None, prior_turns=(),
            return_to: str | None = None) -> dict:
    """Use one private root per project and one stable key per authorized operation."""
    if (not isinstance(key, str) or not re.fullmatch(r"[A-Za-z0-9._:-]{1,180}", key)
            or not isinstance(prompt, str) or not prompt.strip() or len(prompt.encode()) > PROMPT_LIMIT
            or destination != CHATGPT_URL and not chat_id(destination)
            or not verified_chat_route(dict(required_route=route, observed_route=route), route)):
        raise BrowserError("invalid turn, destination or missing explicit Chat route")
    if return_to is not None and (
            observe_only or prior_turns or predecessor or destination != CHATGPT_URL
            or not chat_id(return_to) or return_to != CHATGPT_URL + "c/" + chat_id(return_to)):
        raise BrowserError("only a fresh handoff can restore its original conversation")
    request = dict(version=1, key=key, destination=destination, route=dict(route),
                   prompt_sha256=hashlib.sha256(prompt.encode()).hexdigest(), prompt_bytes=len(prompt.encode()))
    _private_root(root, observe_only)
    with exclusive_guard(root / "writer.lock", time.monotonic() + 2) as acquired:
        if not acquired:
            raise BrowserError("project delivery already in progress")
        try:
            return _deliver(root, target, prompt, request, guard, observe_only, fence, predecessor, prior_turns)
        except runtime.DisabledSubmit:
            if return_to is None:
                raise
            receipt = _receipt(root, key)
            _admit(guard)
            if any(_record(path) is not None for path in (
                    root / "pending.json", root / "review.owner", receipt,
                    receipt.with_suffix(".claim"), receipt.with_suffix(".reply"))):
                raise BrowserSubmissionUncertain("preserve the reserved handoff") from None
            draft = runtime._composer_state(target, prompt)
            check_destination(CHATGPT_URL, draft.get("url"))
            if (draft.get("matches") is not True or draft.get("busy") is not False
                    or draft.get("focused") is not True or draft.get("submit_blocked") is not True
                    or any(type(draft.get(k)) is not int or draft[k] != 0
                           for k in ("users", "assistants", "matching_users"))
                    or runtime.observe_route(draft, route) != route):
                raise BrowserSubmissionUncertain("preserve the changed draft") from None
            result = runtime.cdp.target_call(target, "Page.navigate", {"url": return_to}, timeout=10)
            if result.get("errorText") or not result.get("frameId"):
                raise BrowserSubmissionUncertain("return navigation is unconfirmed") from None
            raise UnsubmittedHandoff("verify return to the prior conversation before retiring this attempt") from None


def _private_root(root, observe_only=False):
    if root.is_symlink() or root.parent.is_symlink() or root.exists() and not root.is_dir():
        raise BrowserError("indirect project journal")
    if not root.exists():
        if observe_only:
            raise BrowserSubmissionUncertain("no prior reservation to reconcile")
        root.mkdir(mode=0o700, exist_ok=True)
        sync_directory(root.parent)
    if os.name == "posix" and (root.stat().st_uid != os.geteuid() or root.stat().st_mode & 0o077):
        raise BrowserError("project journal must be private")


def target_path(state: Path, project: str, revision: str, url: str) -> Path:
    return state / "target-open" / (request_fingerprint([project, revision, url]) + ".json")


def reserve_target(state: Path, project: str, revision: str, url: str) -> tuple[Path, dict]:
    path = target_path(state, project, revision, url)
    if control_stat(state, path) is not None:
        raise BrowserError("reconcile the previous target opening")
    reservation = {"opened_for": path.stem, "reserved_at": time.time()}
    try:
        reserve_bytes(path, canonical_json(reservation))
    except FileExistsError:
        raise BrowserError("reconcile the previous target opening") from None
    return path, reservation


def finish_target(path: Path, reservation: dict) -> None:
    if (control_stat(path.parent.parent, path) is None
            or read_journal(path, "tab reservation", limit=1024) != reservation):
        raise BrowserSubmissionUncertain("changed tab reservation during setup")
    path.unlink()
    sync_directory(path.parent)


def reopen(root, port, destination, *, project, revision, guard, failed_target_id=None):
    """Recover one exact destination. An unanswered open can only be observed again."""
    if not chat_id(destination):
        raise BrowserError("recovery requires an exact conversation")
    _private_root(root)
    with exclusive_guard(root / "writer.lock", time.monotonic() + 2) as acquired:
        if not acquired or _record(root / "pending.json") is not None:
            raise BrowserSubmissionUncertain("a delivery still owns the original target")
        _admit(guard)
        target = runtime._find_chatgpt_target(port, destination)
        if target is not None:
            if target.id == failed_target_id:
                if _record(root / "review.owner") is not None:
                    raise BrowserSubmissionUncertain("preserve the outstanding review")
                runtime._check_predecessor(target, destination, refresh=True)
                _admit(guard)
                runtime.cdp.target_call(target, "Page.reload", {"ignoreCache": False}, timeout=10)
            return target
        reserve_target(root, project, revision, destination)
        _admit(guard)
        return runtime.cdp.create_target(port, destination, background=True)


def check_predecessor(root: Path, target, destination: str, *, required_route=None):
    """Refuse navigation while a review, delivery, response or draft still owns the tab."""
    if root.exists() or root.is_symlink():
        _private_root(root, observe_only=True)
        if any(_record(root / name) is not None for name in ("pending.json", "review.owner")):
            raise BrowserSubmissionUncertain("preserve the original turn before changing conversations")
    state = runtime._check_predecessor(target, destination)
    if required_route is not None:
        runtime.observe_route(state, required_route)


def _claim(value):
    return dict(reservation_sha256=request_fingerprint(
        {key: value.get(key) for key in ("request", "dispatch", "reserved_at")}))


def _accepted_receipt(path):
    saved = _record(path)
    if saved is not None and _record(path.with_suffix(".claim")) != _claim(saved):
        raise BrowserSubmissionUncertain("acceptance lost its original reservation")
    return saved


def _answer_identity(reply):
    return dict(assistant_id=reply.assistant_id, reply_sha256=hashlib.sha256(reply.text.encode()).hexdigest())


def _check_recovery(receipt, observed):
    # Ordinary acceptance has not seen an answer. Reconciliation has, even
    # though no project decision can be made during that observation.
    if "recovered_answer" in receipt and receipt["recovered_answer"] != {
            k: observed.get(k) for k in ("assistant_id", "reply_sha256")}:
        raise BrowserSubmissionUncertain("recovered answer no longer matches the original observation")


def _deliver(root, target, prompt, request, guard, observe_only, fence, predecessor, prior_turns):
    owner = _record(root / "review.owner")
    if owner is not None and not request["key"].startswith(f"review:{owner.get('run')}:"):
        raise BrowserSubmissionUncertain("another review still owns this conversation")
    active = root / "pending.json"
    receipt = _receipt(root, request["key"])
    pending = _record(active)
    if pending is not None:
        prior = pending.get("request")
        if not isinstance(prior, dict) or not isinstance(prior.get("key"), str):
            raise BrowserSubmissionUncertain("incomplete pending turn")
        completed = _accepted_receipt(_receipt(root, prior["key"]))
        if completed is not None:
            if completed.get("dispatch") != pending.get("dispatch"):
                raise BrowserSubmissionUncertain("previous reservation and acceptance disagree")
            _accepted(completed, prior)
            active.unlink()
            sync_directory(root)
            pending = None
        elif prior != request:
            raise BrowserSubmissionUncertain("reconcile the outstanding turn before changing work")
    saved = _accepted_receipt(receipt)
    if saved is not None:
        return _accepted(saved, request)
    claim = receipt.with_suffix(".claim")
    if (_record(claim) != (_claim(pending) if pending is not None else None)
            or _record(receipt.with_suffix(".reply")) is not None):
        raise BrowserSubmissionUncertain("incomplete delivery evidence cannot authorize another send")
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
            reservation = dict(request=request, dispatch=proof, reserved_at=utc_now())
            _reserve(active, reservation)
            _reserve(claim, _claim(reservation))

        def intact():
            if prior_turns and not review_tail(target, prior_turns):
                return False
            saved = _record(active)
            return bool(saved and saved.get("request") == request and saved.get("dispatch") == proof
                        and _record(receipt) is None and _record(claim) == _claim(saved)
                        and _record(receipt.with_suffix(".reply")) is None
                        and _record(root / "review.owner") == owner)

        def authorized():
            _admit(guard)
            return intact()

        @contextmanager
        def admitted():
            # Native admission can block after the last project check. Recheck the
            # thread and local reservation without re-entering the locked broker.
            with fence(request, proof) as window:
                if not intact():
                    raise BrowserError("review or reservation changed during admission")
                yield window

        if fence is not None and hasattr(fence, "check_capacity"):
            fence.check_capacity()
        result = runtime.send_message(target, prompt, expected_chat_url=request["destination"],
                                      required_route=request["route"], wait_for_response=False,
                                      verify_reservation=True, before_dispatch=reserve, before_press=authorized,
                                      evidence=proof, predecessor=predecessor,
                                      dispatch_fence=admitted if fence is not None else None)
        user_id, url = result.get("user_id"), result.get("chat_url")
    current = _record(active)
    if (not current or current.get("request") != request or current.get("dispatch") != proof
            or _record(claim) != _claim(current)):
        raise BrowserSubmissionUncertain("original turn reservation changed")
    saved = dict(current, user_id=user_id, chat_url=url, accepted_at=utc_now())
    if pending is not None:
        saved["recovered_answer"] = _answer_identity(reply)
    _reserve(receipt, _accepted(saved, request))
    active.unlink()
    sync_directory(root)
    return saved


def verify_handoff(root: Path, *, key, route, destination, prompt_sha256, acknowledgment):
    """Require the original reservation, accepted user turn and exact observed acknowledgment."""
    _private_root(root, observe_only=True)
    path = _receipt(root, key)
    saved = _accepted_receipt(path)
    proof = _record(path.with_suffix(".reply"))
    if not saved or not proof:
        raise BrowserSubmissionUncertain("missing handoff history")
    expected = dict(saved["request"], key=key, route=route, prompt_sha256=prompt_sha256)
    _accepted(saved, expected)
    _check_recovery(saved, proof)
    check_destination(destination, saved["chat_url"])
    if (not valid_turn_id(proof.get("assistant_id")) or proof["assistant_id"] == saved["user_id"]
            or proof.get("receipt_sha256") != request_fingerprint(saved)
            or proof.get("reply_sha256") != hashlib.sha256(acknowledgment.encode()).hexdigest()):
        raise BrowserSubmissionUncertain("the saved acknowledgment does not prove this handoff")


def recover_reply(root: Path, target, prompt: str, *, key: str, route: dict, guard: Callable[[], bool]):
    """Reopen a prior turn after navigation, using only its original destination and dispatch proof."""
    _private_root(root, observe_only=True)
    saved = _accepted_receipt(_receipt(root, key)) or _record(root / "pending.json")
    request = (saved or {}).get("request") or {}
    if (request.get("key") != key or request.get("route") != route
            or request.get("prompt_sha256") != hashlib.sha256(prompt.encode()).hexdigest()):
        raise BrowserSubmissionUncertain("missing original request for this prompt and route")
    return receive(root, target, prompt, key=key, destination=request["destination"], route=route, guard=guard)


def receive(root: Path, target, prompt: str, *, key: str, destination: str, route: dict,
            guard: Callable[[], bool], bind: Callable[[str], dict] | None = None, prior_turns=()) -> Reply | None:
    """Never dispatch when looking for a delayed response, including after a restart."""
    record = deliver(root, target, prompt, key=key, destination=destination, route=route,
                     guard=guard, observe_only=True)
    _admit(guard)
    check_destination(record["chat_url"], target.url)
    reply = stable_reply(target, record["chat_url"], record["dispatch"], prompt)
    if reply is not None:
        if reply.user_id != record["user_id"]:
            raise BrowserSubmissionUncertain("response follows a different user turn")
        identity = dict(receipt_sha256=request_fingerprint(record), **_answer_identity(reply))
        _check_recovery(record, identity)
        turn = (reply.user_id, reply.assistant_id, record["request"]["prompt_sha256"], identity["reply_sha256"])
        if prior_turns and not review_tail(target, [*prior_turns, turn]):
            raise BrowserSubmissionUncertain("the reviewed Chat history is no longer current")
        path = _receipt(root, key).with_suffix(".reply")
        previous = _record(path)
        if previous is not None and any(previous.get(k) != v for k, v in identity.items()):
            raise BrowserSubmissionUncertain("observed reply changed before interpretation")
        # Stable observation and project interpretation can both outlive consent.
        if bind is not None:
            _admit(guard)
            identity["decision_sha256"] = request_fingerprint(bind(reply.text))
            # Keep existing proofs readable after a restart. Do not backfill a
            # measurement into an already published record.
            if previous is None or "reply_bytes" in previous:
                identity["reply_bytes"] = len(reply.text.encode())
        if previous is None:
            _admit(guard)
            try:
                _reserve(path, identity)
            except FileExistsError:
                pass
        if _record(path) != identity:
            raise BrowserSubmissionUncertain("observed reply changed after acceptance")
    _admit(guard)
    return reply


class _LateObservation(Exception):
    """A stable reply crossed its response window during observation."""


_CLEAN_LIMITS = ("byte_limit", "delivery_limit", "deadline", "context_limit")


def _limit_result(state, parent, turns, spent, prompt=None):
    prompt_digest = hashlib.sha256(prompt.encode()).hexdigest() if prompt is not None else None
    return dict(state=state, turns=turns, prompt_bytes=spent,
                checkpoint_sha256=request_fingerprint([parent, state, turns, spent, prompt_digest]))


def _review_pressure(target, prompt):
    threshold = runtime.load_config().get("rollover_char_threshold")
    if type(threshold) is not int or threshold < 20000:
        raise BrowserError("invalid review context threshold")
    planned = len(prompt.encode("utf-16-le")) // 2
    if runtime._rollover_needed(target, planned_chars=planned, strict=True, threshold=threshold):
        return "context_limit" if planned >= threshold else "rollover"
    return None


@dataclass(frozen=True)
class Review:
    """The project supplies a stable session key, approved material digest and hard limits."""
    key: str
    plan_sha256: str
    destination: str
    route: dict
    deadline: int
    turns: int
    total_bytes: int
    response_seconds: int = 900

    def _identity(self):
        if (not isinstance(self.key, str) or not re.fullmatch(r"[A-Za-z0-9._:-]{1,120}", self.key)
                or not isinstance(self.plan_sha256, str) or not re.fullmatch("[0-9a-f]{64}", self.plan_sha256)
                or not chat_id(self.destination)
                or not verified_chat_route(dict(required_route=self.route, observed_route=self.route), self.route)
                or type(self.deadline) is not int or self.deadline < 1
                or type(self.turns) is not int or not 1 <= self.turns <= 12
                or type(self.response_seconds) is not int or not 30 <= self.response_seconds <= 3600
                or type(self.total_bytes) is not int or not 0 < self.total_bytes <= 8 * PROMPT_LIMIT):
            raise BrowserError("invalid project review contract")
        return dict(run=request_fingerprint(self.key), contract=request_fingerprint(vars(self)))

    def verify_completed(self, root: Path, *, render, validate=None, usage_only=False) -> dict:
        """Recheck the journal without a browser or writes. Usage excludes reply text and project decisions."""
        identity = self._identity()
        _private_root(root, observe_only=True)
        header = _record(root / (identity["run"] + ".review"))
        if (not callable(render) or not header or header.get("contract") != identity["contract"]
                or any(_record(root / name) is not None for name in (
                    "review.owner", "pending.json", identity["run"] + ".unresolved"))):
            raise BrowserSubmissionUncertain("review is missing or unresolved")
        samples = [] if usage_only else None
        result = self._history(root, identity, render, header, completed=True, validate=validate, samples=samples)
        if not usage_only:
            return result
        # Whole-second receipt clocks measure observation delay, including polling and sleep.
        return dict(state=result["state"], turns=result["turns"], prompt_bytes=result["prompt_bytes"],
                    checkpoint_sha256=result["checkpoint_sha256"], reply_bytes=sum(n for n, _ in samples),
                    accepted_to_observed_seconds=sum(s for _, s in samples))

    def advance(self, root: Path, target, *, guard: Callable[[], bool], render, interpret, fence=None) -> dict:
        """One observation or submission per call. Only the project can interpret a decision."""
        identity = self._identity()
        _private_root(root)
        with exclusive_guard(root / "review.lock", time.monotonic() + 2) as acquired:
            if not acquired:
                raise BrowserError("another project review is in progress")
            run = identity["run"]
            owner = root / "review.owner"
            previous = _record(owner)
            if previous is not None and previous != identity:
                raise BrowserSubmissionUncertain("a different review is unresolved")
            hold = root / (run + ".unresolved")
            timeout = _record(hold)
            if timeout is not None:
                if timeout.get("review") != identity or previous != identity:
                    raise BrowserSubmissionUncertain("unresolved review history changed")
                return timeout["result"]
            result = self._advance(root, target, guard, render, interpret, identity, fence)
            if result.get("unresolved"):
                _reserve(hold, dict(review=identity, result=result))
            elif result["state"] in _CLEAN_LIMITS:
                with exclusive_guard(root / "writer.lock", time.monotonic() + 2) as locked:
                    if not locked or _record(owner) not in (None, identity) or _record(hold) is not None:
                        raise BrowserSubmissionUncertain("review ownership changed at the limit")
                    self._check_unsent(root, run, result["turns"] + 1)
                    terminal = root / (run + ".limit")
                    if _record(terminal) is None:
                        _reserve(terminal, result)
                    if _record(terminal) != result:
                        raise BrowserSubmissionUncertain("review limit changed")
                    if _record(owner) == identity:
                        owner.unlink()
                        sync_directory(root)
            elif result["state"] not in ("ready", "submitted", "waiting") and _record(owner) == identity:
                owner.unlink()
                sync_directory(root)
            return result

    def _check_unsent(self, root, run, index):
        if _record(root / "pending.json") is not None:
            raise BrowserSubmissionUncertain("preserve the pending turn before closing this review")
        self._check_remaining(root, run, index)

    def _check_remaining(self, root, run, index):
        """A serial review cannot have later evidence beyond a gap or a terminal decision."""
        for step in range(index, self.turns + 1):
            path = _receipt(root, f"review:{run}:{step}")
            if any(_record(record) is not None for record in (
                    path, path.with_suffix(".claim"), path.with_suffix(".reply"), root / f"{run}.{step}.decision")):
                raise BrowserSubmissionUncertain("reconcile the unexpected later review turn")

    def _on_time(self, source, now):
        # A restart, a visible answer or a late acceptance must not renew this clock.
        return 0 <= now - parse_utc(source["reserved_at"]).timestamp() < self.response_seconds

    @staticmethod
    def _timeout(source, index, spent):
        return dict(state="hold", turns=index, prompt_bytes=spent, unresolved=True,
                    checkpoint_sha256=request_fingerprint(source))

    def _waiting(self, source, index, spent, state="waiting"):
        if not self._on_time(source, time.time()):
            return self._timeout(source, index, spent)
        return dict(state=state, turns=index, prompt_bytes=spent)

    def _advance(self, root, target, guard, render, interpret, identity, fence):
        run, contract = identity["run"], identity["contract"]
        owner = root / "review.owner"
        header = root / (run + ".review")

        earliest = 0

        def current():
            return (earliest <= time.time() < self.deadline and guard() is True
                    and request_fingerprint(vars(self)) == contract and earliest <= time.time() < self.deadline)

        initial = pressure = None
        if _record(header) is None:
            self._check_unsent(root, run, 1)
            if _record(owner) is not None or _record(root / (run + ".limit")) is not None:
                raise BrowserSubmissionUncertain("missing original review contract")
            _admit(current)
            initial = render(())
            if 0 < len(initial.encode()) <= min(self.total_bytes, PROMPT_LIMIT):
                check_destination(self.destination, target.url)
                pressure = _review_pressure(target, initial)
                if pressure:
                    check_predecessor(root, target, self.destination, required_route=self.route)
                    if pressure == "rollover":
                        return dict(state="rollover", turns=0, prompt_bytes=0)
            _reserve(header, {"contract": contract, "started": utc_now()})
        registered = _record(header)
        if registered.get("contract") != contract:
            raise BrowserSubmissionUncertain("changed review cannot reset a previous allowance")
        prior = self._history(root, identity, render, registered)
        if isinstance(prior, dict):
            return prior
        history, spent, parent, tail, previous, earliest = prior
        index = len(history) + 1
        key = f"review:{run}:{index}"
        path = root / f"{run}.{index}.decision"

        def limit(reason, prompt=None):
            _admit(guard)
            if (request_fingerprint(vars(self)) != contract or _record(header) != registered
                    or history and _record(owner) != identity):
                raise BrowserSubmissionUncertain("review contract changed at the limit")
            return _limit_result(reason, parent, len(history), spent, prompt)

        if time.time() >= self.deadline:
            return limit("deadline")
        _admit(current)
        prompt = initial if initial is not None else render(tuple(history))
        size = len(prompt.encode())
        if not size or size > PROMPT_LIMIT or spent + size > self.total_bytes:
            return limit("byte_limit", prompt)
        if pressure:
            return limit("context_limit", prompt)

        def owner_current():
            return current() and _record(header) == registered and _record(owner) == identity

        options = dict(key=key, destination=self.destination, route=self.route, guard=owner_current, prior_turns=tail)
        if _record(owner) is None:
            with exclusive_guard(root / "writer.lock", time.monotonic() + 2) as acquired:
                if not acquired:
                    raise BrowserError("delivery still in progress")
                pending = _record(root / "pending.json")
                if pending is not None and pending.get("request", {}).get("key") != key:
                    raise BrowserSubmissionUncertain("reconcile the earlier delivery before starting a review")
                _reserve(owner, identity)
        if _record(header) != registered or _record(owner) != identity:
            raise BrowserSubmissionUncertain("review authority changed")
        receipt_path = _receipt(root, key)
        receipt = _accepted_receipt(receipt_path)
        if receipt is None:
            try:
                check_destination(self.destination, target.url)
                if initial is None and _record(root / "pending.json") is None:
                    if tail and not review_tail(target, tail):
                        raise BrowserSubmissionUncertain("the reviewed Chat history is no longer current")
                    if _review_pressure(target, prompt):
                        state = runtime._check_predecessor(target, self.destination)
                        runtime.observe_route(state, self.route)
                        return limit("context_limit", prompt)
                if fence is not None and hasattr(fence, "bounded"):
                    fence = fence.bounded(self.deadline)
                saved = deliver(root, target, prompt, predecessor=previous, fence=fence, **options)
            except DeliveryLimitReached:
                return limit("delivery_limit")
            except BrowserSubmissionUncertain:
                pending = _record(root / "pending.json")
                if (not pending or pending.get("request", {}).get("key") != key
                        or pending["request"].get("prompt_sha256") != hashlib.sha256(prompt.encode()).hexdigest()
                        or _record(receipt_path.with_suffix(".claim")) != _claim(pending)):
                    raise
                _check_proof(pending["request"], pending.get("dispatch"))
                return self._waiting(pending, index, spent + size)
            return self._waiting(saved, index, spent + size, "submitted")
        if not self._on_time(receipt, time.time()):
            return self._timeout(receipt, index, spent + size)
        decision = {}

        def bind(text):
            if not self._on_time(receipt, time.time()):
                raise _LateObservation
            result = interpret(text, tuple(history))
            if (not isinstance(result, dict) or result.get("action") not in
                    ("continue", "stop", "hold", "propose")):
                raise BrowserError("review requires an explicit, bounded project disposition")
            decision.update(result)
            return decision

        try:
            reply = receive(root, target, prompt, bind=bind, **options)
        except _LateObservation:
            return self._timeout(receipt, index, spent + size)
        if reply is None:
            return self._waiting(receipt, index, spent + size)
        observed = utc_now()
        if not self._on_time(receipt, parse_utc(observed).timestamp()):
            return self._timeout(receipt, index, spent + size)
        event = dict(parent=parent, index=index, decision=decision, prompt_bytes=size,
                     receipt_sha256=request_fingerprint(receipt),
                     assistant_id=reply.assistant_id,
                     reply_sha256=hashlib.sha256(reply.text.encode()).hexdigest(),
                     reply_bytes=len(reply.text.encode()), observed_at=observed,
                     accepted_at=receipt["accepted_at"])
        _admit(owner_current)
        _reserve(path, event)
        self._check_event(root, key, event, parent, index, spent, prompt, previous, earliest)
        return self._result(root, run, event, spent + size)

    def _history(self, root, identity, render, header, *, completed=False, validate=None, samples=None):
        earliest = parse_utc(header.get("started")).timestamp()
        run = identity["run"]
        limit = _record(root / (run + ".limit"))
        history, spent, parent = [], 0, identity["contract"]
        tail, previous, seen = [], None, set()
        for index in range(1, self.turns + 1):
            event = _record(root / f"{run}.{index}.decision")
            if event is None:
                if limit is not None:
                    state = limit.get("state")
                    prompt = render(tuple(history)) if state in ("byte_limit", "context_limit") else None
                    if (state not in _CLEAN_LIMITS
                            or limit != _limit_result(state, parent, len(history), spent, prompt)):
                        raise BrowserSubmissionUncertain("review limit does not match the earlier turns")
                    self._check_unsent(root, run, index)
                    return limit
                if completed:
                    raise BrowserSubmissionUncertain("review has no terminal decision")
                # The current slot may still own a claim or be awaiting readback.
                self._check_remaining(root, run, index + 1)
                return history, spent, parent, tail, previous, earliest
            prompt = render(tuple(history))
            if not isinstance(prompt, str):
                raise BrowserSubmissionUncertain("missing approved prompt projection")
            key = f"review:{run}:{index}"
            previous, turn = self._check_event(root, key, event, parent, index, spent, prompt, previous, earliest,
                                               measure=samples is not None)
            if seen.intersection(turn[:2]):
                raise BrowserSubmissionUncertain("repeated message identity in review history")
            seen.update(turn[:2])
            earliest = parse_utc(event["observed_at"]).timestamp()
            if samples is not None:
                samples.append((event["reply_bytes"], earliest-parse_utc(event["accepted_at"]).timestamp()))
            if validate is not None and validate(event["decision"], tuple(history)) is not True:
                raise BrowserSubmissionUncertain("project policy rejected the saved decision")
            tail.append(turn)
            spent += event["prompt_bytes"]
            if event["decision"]["action"] != "continue" or index == self.turns:
                if limit is not None:
                    raise BrowserSubmissionUncertain("review has conflicting endings")
                return self._result(root, run, event, spent)
            history.append(event["decision"])
            parent = request_fingerprint(event)

    def _check_event(self, root, key, event, parent, index, spent, prompt, previous, earliest, *, measure=False):
        receipt = _accepted_receipt(_receipt(root, key))
        proof = _record(_receipt(root, key).with_suffix(".reply"))
        if (event.get("parent") != parent or type(event.get("index")) is not int or event["index"] != index
                or not receipt or not proof
                or type(event.get("prompt_bytes")) is not int or not 0 < event["prompt_bytes"] <= PROMPT_LIMIT
                or event["prompt_bytes"] != receipt["request"]["prompt_bytes"]
                or receipt["request"]["key"] != key or receipt["request"]["route"] != self.route
                or receipt["request"]["destination"] != self.destination
                or event.get("accepted_at") != receipt.get("accepted_at")
                or not earliest <= parse_utc(receipt["reserved_at"]).timestamp()
                <= parse_utc(receipt["accepted_at"]).timestamp()
                <= parse_utc(event.get("observed_at")).timestamp() < self.deadline
                or not self._on_time(receipt, parse_utc(event["observed_at"]).timestamp())
                or type(event.get("reply_bytes")) is not int or not 0 < event["reply_bytes"] <= 65536
                or ((measure or "reply_bytes" in proof) and (
                    type(proof.get("reply_bytes")) is not int or proof["reply_bytes"] != event["reply_bytes"]))
                or spent + event["prompt_bytes"] > self.total_bytes
                or request_fingerprint(receipt) != event.get("receipt_sha256")
                or proof.get("decision_sha256") != request_fingerprint(event.get("decision"))
                or not valid_turn_id(proof.get("assistant_id"))
                or event.get("assistant_id", proof["assistant_id"]) != proof["assistant_id"]
                or proof["assistant_id"] == receipt.get("user_id")
                or proof.get("receipt_sha256") != event["receipt_sha256"]
                or proof.get("reply_sha256") != event.get("reply_sha256")):
            raise BrowserSubmissionUncertain("review history is incomplete or inconsistent")
        raw = prompt.encode()
        expected = dict(receipt["request"], prompt_bytes=len(raw), prompt_sha256=hashlib.sha256(raw).hexdigest())
        _accepted(receipt, expected)
        _check_recovery(receipt, proof)
        dispatch = receipt["dispatch"]
        if previous and any(dispatch.get(k) != v for k, v in previous.items()):
            raise BrowserSubmissionUncertain("successive review turns are unrelated")
        turn = (receipt["user_id"], proof["assistant_id"], expected["prompt_sha256"], proof["reply_sha256"])
        return dict(prior_user_turns=dispatch["prior_user_turns"] + 1, prior_user_id=turn[0],
                    prior_assistant_turns=dispatch["prior_assistant_turns"] + 1, prior_assistant_id=turn[1]), turn

    def _result(self, root, run, event, spent):
        index, action = event["index"], event["decision"]["action"]
        parent = request_fingerprint(event)
        state = ("turn_limit" if index == self.turns else "ready") if action == "continue" else action
        if state != "ready":
            self._check_unsent(root, run, index + 1)
        return dict(state=state, turns=index, prompt_bytes=spent, decision=event["decision"],
                    checkpoint_sha256=parent)

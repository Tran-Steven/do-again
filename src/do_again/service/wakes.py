"""Short local dispatch fence and durable, independently keyed wake reservations."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import math
import time
from pathlib import Path
from typing import Callable, Iterator

from ..browser import runtime
from ..browser.dispatch import check_destination, verified_dispatch as verified_turn
from ..browser.errors import BrowserError
from ..core.agent import Agent
from ..core.control import (
    clean_control_head, queue_stamps, read_record, record_stamp as _stamp,
    verify_control_checkout,
)
from ..core.persistence import reserve_bytes
from ..core.schema import OperatorError, REQUEST_ID_RE, atomic_json, canonical_json, request_fingerprint
from ..supervisor.admission import require_active


def deferred(value: dict, kind: str, key: str, now: float) -> bool:
    pending = value.get(kind)
    if kind not in value:
        return False
    if (not isinstance(pending, dict) or not isinstance(pending.get("key"), str)
            or not isinstance(pending.get("state"), str) or type(pending.get("waiting")) is not bool
            or any(type(pending.get(field)) not in (float, int) or not math.isfinite(pending[field])
                   for field in ("checked_at", "deadline", "delay", "retry_at"))
            or not 0 < pending["delay"] <= 300 or pending["retry_at"] < pending["checked_at"]):
        raise BrowserError("unverified retry window")
    if pending["key"] != key:
        value.pop(kind)
        return False
    if pending["checked_at"] <= now < min(pending["retry_at"], pending["checked_at"] + 300):
        value["state"] = pending["state"]
        return True
    return False


def postpone(value: dict, kind: str, key: str, now: float, recovery: int, *, waiting=False, first=30) -> None:
    """A retry window can delay work but never authorize it."""
    last = value.get(kind, {})
    if last.get("waiting") != waiting:
        last = {}
    deadline = last.get("deadline", now + recovery)
    delay = min(120 if waiting else 300, 2 * last.get("delay", first / 2))
    next_probe = now + delay
    if waiting:
        state = "waiting_for_ci"
    elif now >= deadline or now < last.get("checked_at", now):
        state = "stalled_browser" if kind == "browser_retry" else "stalled_ci_probe"
    else:
        state = "recovering" if kind == "browser_retry" else "blocked"
        next_probe = min(next_probe, deadline)
    value["state"] = state
    value[kind] = dict(key=key, checked_at=now, deadline=deadline, delay=delay,
                       retry_at=next_probe, waiting=waiting, state=state)


def passive(value: dict, now: float, *, first=30) -> bool:
    prior = value.get("browser_retry")
    return bool(prior and (prior["delay"] > first or not prior["checked_at"] <= now < prior["deadline"]
                           or value.get("browser_probe_error") == "BrowserAuthRequired"))


def _reserved_at(row: dict) -> float:
    since = row.get("reserved_at")
    if type(since) not in (int, float) or since <= 0 or not math.isfinite(since):
        raise BrowserError("wake history is missing a reservation time")
    return since


def transition(prior: dict | None, now: float, recovery_seconds: int) -> str:
    if prior is None:
        return "reserve"
    since = _reserved_at(prior)
    if now < since or now - since >= recovery_seconds:
        return "stall"
    return "observe"


def checkout_guard(agent: Agent | None, repo: Path, control: Path, state: Path, config: dict,
                   *, receipts: list[dict] | None = None) -> Callable[[], bool]:
    """Bind this tick to the poller's last clean remote observation, outside durable wake identities."""
    if (agent is None or agent.stop_requested or agent.repo != repo or agent.state_dir != state
            or agent.control_worktree != control or control == repo or config["browser"] is not True
            or agent.branch != config["control_branch"] or agent.remote != config["remote"]):
        raise BrowserError("dispatch requires the configured control poller")
    head = agent.synced_control_head()
    if not head:
        raise BrowserError("waiting for a successful control synchronization")

    def identity() -> tuple:
        try:
            return _stamp(control)[:2], _stamp(control / ".git")
        except (OSError, OperatorError) as exc:
            raise BrowserError("indirect control checkout") from exc

    source = identity()
    if not all(source):
        raise BrowserError("missing or unrelated control checkout")
    try:
        verify_control_checkout(repo, control, detached=False)
    except OperatorError as exc:
        raise BrowserError("missing or unrelated control checkout") from exc
    for receipt in receipts or ():
        try:
            _, committed = agent._receipt_pair(head, receipt["request_id"])
        except OperatorError as exc:
            raise BrowserError("receipt missing from the synchronized control commit") from exc
        if request_fingerprint(committed) != request_fingerprint(receipt):
            raise BrowserError("queued receipt differs from the synchronized control commit")

    def unchanged() -> bool:
        if identity() != source:
            return False
        try:
            clean_control_head(control, agent.branch, head)
        except OperatorError as exc:
            raise BrowserError("control checkout changed before dispatch") from exc
        return agent.synced_control_head() == head and identity() == source and not agent.stop_requested

    if not unchanged():
        raise BrowserError("control checkout changed during dispatch preparation")
    return unchanged


def queue_revision(control: Path, state: Path) -> str | None:
    try:
        return _revision(control, state)
    except (OSError, OperatorError) as exc:
        raise BrowserError("unavailable dispatch state") from exc


def _revision(control: Path, state: Path) -> str | None:
    outbox = state / "browser_outbox"
    locks = state / "locks"
    holds = state / "browser_delivery_holds"
    if (_stamp(state / "browser_submission_uncertain.json")
            or (_stamp(holds) and any(holds.iterdir()))
            or (_stamp(outbox) and any(outbox.glob("*.json")))
            or (_stamp(locks) and any(locks.glob("*.lock")))):
        return None
    records = queue_stamps(control)
    review = state / "progress_review.json"
    progress = _stamp(review)
    if progress:
        rid = read_record(review).get("request_id")
        if isinstance(rid, str) and REQUEST_ID_RE.fullmatch(rid):
            ledger = state / "ledger"
            if ledger.is_symlink():
                raise BrowserError("indirect execution evidence")
            records.append(("reviewed_execution", rid, _stamp(ledger / f"{rid}.json")))
    return request_fingerprint({
        "queue": records, "outbox": _stamp(outbox), "delivered": _stamp(state / "browser_deliveries.json"),
        "progress": progress,
    })


def generation(status: dict) -> tuple[str, int]:
    revision = status.get("goal_revision") if isinstance(status, dict) else None
    if (not isinstance(revision, str) or not revision.strip()
            or type(status.get("epoch")) is not int or status["epoch"] < 1):
        raise BrowserError("missing accepted goal or operator epoch")
    return revision, status["epoch"]


def target_path(state: Path, project: str, revision: str, url: str) -> Path:
    return state / "target-open" / (request_fingerprint([project, revision, url]) + ".json")


def reserve_target(state: Path, project: str, revision: str, url: str) -> None:
    path = target_path(state, project, revision, url)
    try:
        reserve_bytes(path, canonical_json({"opened_for": path.stem, "reserved_at": time.time()}))
    except FileExistsError:
        raise BrowserError("reconcile the previous target opening") from None


def authority(repo: Path) -> dict:
    status = require_active(repo, timeout=3.0)
    revision, epoch = generation(status)
    if status.get("unresolved_executions") != []:
        raise BrowserError("wake requires an accepted goal and settled execution authority")
    record = runtime.project_record(repo)
    chat = record.get("chat_url")
    if not isinstance(chat, str) or not runtime._chat_id(chat):
        raise BrowserError("wake requires a bound conversation")
    return {
        "project": str(repo.resolve()), "goal_revision": revision, "epoch": epoch,
        "authority_sha256": request_fingerprint(status),
        "branch": record.get("control_branch", "operator-control"),
        "chat_url": chat, "route": runtime.project_route(repo),
    }


@dataclass(frozen=True)
class Fence:
    repo: Path
    control: Path
    state: Path
    revision: str
    binding: dict
    unchanged: Callable[[], bool]

    def guard(self, write: Callable[[], None]) -> None:
        with runtime._file_lock(self.state / "browser_outbox.lock", timeout=5.0):
            if (authority(self.repo) != self.binding or not self.unchanged()
                    or queue_revision(self.control, self.state) != self.revision):
                raise BrowserError("queue, goal or authority changed before wake")
            write()

    def reservation(self, kind: str, event: dict) -> "Reservation":
        identity = {"kind": kind, "event": event,
                    "project": self.binding["project"], "goal_revision": self.binding["goal_revision"]}
        key = request_fingerprint(identity)
        return Reservation(self.state / "wake-history" / f"{kind}-{key}.json", identity)

    def goal_history(self, kind: str) -> Iterator[tuple["Reservation", dict]]:
        for row in history(self.state, kind):
            identity = row["identity"]
            if all(identity[key] == self.binding[key] for key in ("project", "goal_revision")):
                yield self.reservation(kind, identity["event"]), row


def marker_for(identity: dict) -> str:
    key = request_fingerprint(identity)
    if identity["kind"] == "ci":
        return "DO_AGAIN_CI_GATE_COMPLETE token=" + hashlib.sha256(key.encode()).hexdigest()[:20]
    return "DO_AGAIN_LIVENESS_CONTINUE token=" + key[:20]


def verified_dispatch(row: dict, proof: dict) -> bool:
    binding = row["binding"]
    digest = row.get("prompt_sha256")
    if (not isinstance(digest, str) or len(digest) != 64 or not verified_turn(proof, binding["route"], digest)
            or not isinstance(proof.get("chat_url"), str)):
        return False
    try:
        check_destination(binding["chat_url"], proof["chat_url"])
    except (BrowserError, ValueError):
        return False
    return True


def _read(path: Path) -> dict:
    try:
        row = read_record(path)
    except (ValueError, OperatorError, RecursionError) as exc:
        raise BrowserError("unreadable wake history") from exc
    identity = row.get("identity")
    binding = row.get("binding")
    if (type(row.get("version")) is not int or row["version"] != 1
            or not isinstance(identity, dict) or not isinstance(binding, dict)
            or identity.get("kind") not in ("ci", "idle") or not isinstance(identity.get("event"), dict)
            or path.name != f'{identity["kind"]}-{request_fingerprint(identity)}.json'
            or any(not identity.get(k) or binding.get(k) != identity[k] for k in ("project", "goal_revision"))
            or not {"branch", "chat_url", "route"} <= binding.keys() or not isinstance(binding["chat_url"], str)
            or row.get("phase") not in ("uncertain", "submitted_unverified", "observed")
            or row.get("marker") != marker_for(identity)):
        raise BrowserError("invalid wake reservation")
    _reserved_at(row)
    return row


def history(state: Path, kind: str) -> Iterator[dict]:
    directory = state / "wake-history"
    if _stamp(directory):
        for path in directory.glob(f"{kind}-*.json"):
            yield _read(path)


@dataclass(frozen=True)
class Reservation:
    path: Path
    identity: dict

    def read(self) -> dict | None:
        try:
            row = _read(self.path)
        except FileNotFoundError:
            return None
        if row["identity"] != self.identity:
            raise BrowserError("invalid wake reservation")
        return row

    def claim(self, fence: Fence, now: float, marker: str, **extra) -> dict:
        row = dict(version=1, identity=self.identity, phase="uncertain",
                   reserved_at=now, marker=marker, binding=fence.binding,
                   queue_revision=fence.revision, **extra)
        fence.guard(lambda: reserve_bytes(self.path, canonical_json(row) + b"\n"))
        return row

    def update(self, row: dict, **changes) -> dict:
        if self.read() != row:
            raise BrowserError("wake reservation changed")
        updated = dict(row, **changes)
        atomic_json(self.path, updated)
        return updated

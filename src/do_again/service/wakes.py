"""Short local dispatch fence and durable, independently keyed wake reservations."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import math
from pathlib import Path
import subprocess
from typing import Callable, Iterator

from ..browser import runtime
from ..browser.dispatch import check_destination, verified_chat_route
from ..browser.errors import BrowserError
from ..core.agent import Agent
from ..core.control import (
    CONTROL_STATUS, clean_control_head, control_git, queue_stamps, read_record, record_stamp as _stamp,
)
from ..core.persistence import reserve_bytes
from ..core.schema import OperatorError, REQUEST_ID_RE, atomic_json, canonical_json, request_fingerprint
from ..supervisor.admission import require_active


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


def _checkout_git(root: Path, *args: str) -> str:
    try:
        result = control_git(root, "--no-optional-locks", *args, text=True, timeout=3)
    except (OSError, subprocess.TimeoutExpired, UnicodeError) as exc:
        raise BrowserError("unavailable control checkout") from exc
    if result.returncode:
        raise BrowserError("unavailable control checkout")
    return result.stdout


def _common_dir(root: Path) -> Path:
    paths = _checkout_git(root, "rev-parse", "--path-format=absolute", "--show-toplevel", "--git-common-dir")
    rows = paths.splitlines()
    if len(rows) != 2 or Path(rows[0]).resolve() != root:
        raise BrowserError("control monitor requires a Git worktree root")
    return Path(rows[1]).resolve()


def checkout_guard(agent: Agent | None, repo: Path, control: Path, state: Path, config: dict) -> Callable[[], bool]:
    """Bind this tick to the poller's last clean remote observation, outside durable wake identities."""
    if (agent is None or agent.stop_requested or agent.repo != repo or agent.state_dir != state
            or agent.control_worktree != control or control == repo or config["browser"] is not True
            or agent.branch != config["control_branch"] or agent.remote != config["remote"]):
        raise BrowserError("wake requires the configured control poller")
    head = agent.synced_control_head()
    if not head:
        raise BrowserError("waiting for a successful control synchronization")

    def identity() -> tuple:
        try:
            return _stamp(control)[:2], _stamp(control / ".git")
        except (OSError, OperatorError) as exc:
            raise BrowserError("indirect control checkout") from exc

    source = identity()
    if not all(source) or _common_dir(control) != _common_dir(repo):
        raise BrowserError("missing or unrelated control checkout")

    def unchanged() -> bool:
        if identity() != source:
            return False
        try:
            clean_control_head(_checkout_git(control, *CONTROL_STATUS), agent.branch, head)
        except OperatorError as exc:
            raise BrowserError("control checkout changed before wake") from exc
        return agent.synced_control_head() == head and identity() == source and not agent.stop_requested

    if not unchanged():
        raise BrowserError("control checkout changed during wake preparation")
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


def authority(repo: Path) -> dict:
    status = require_active(repo, timeout=3.0)
    revision = status.get("goal_revision")
    if (not isinstance(revision, str) or not revision.strip()
            or type(status.get("epoch")) is not int or status["epoch"] < 1
            or status.get("unresolved_executions") != []):
        raise BrowserError("wake requires an accepted goal and settled execution authority")
    record = runtime.project_record(repo)
    chat = record.get("chat_url")
    if not isinstance(chat, str) or not runtime._chat_id(chat):
        raise BrowserError("wake requires a bound conversation")
    return {
        "project": str(repo.resolve()), "goal_revision": revision, "epoch": status["epoch"],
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
    if (not verified_chat_route(proof, binding["route"])
            or type(proof.get("prior_matches")) is not int or proof["prior_matches"] != 0
            or not isinstance(row.get("prompt_sha256"), str) or len(row["prompt_sha256"]) != 64
            or proof.get("prompt_sha256") != row["prompt_sha256"]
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

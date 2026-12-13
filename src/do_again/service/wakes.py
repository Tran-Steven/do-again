"""Short local dispatch fence and durable, independently keyed wake reservations."""
from __future__ import annotations

from dataclasses import dataclass
import json
import math
from pathlib import Path
from typing import Callable

from ..browser import runtime
from ..browser.errors import BrowserError
from ..core.persistence import reserve_bytes
from ..core.schema import atomic_json, canonical_json, request_fingerprint
from ..supervisor.admission import require_active


def transition(prior: dict | None, now: float, recovery_seconds: int) -> str:
    if prior is None:
        return "reserve"
    since = prior.get("reserved_at")
    if type(since) not in (int, float) or not math.isfinite(since):
        raise BrowserError("wake history is missing a reservation time")
    if now < since or now - since >= recovery_seconds:
        return "stall"
    return "observe"


def _stamp(path: Path) -> tuple:
    if path.is_symlink():
        raise BrowserError("indirect dispatch state")
    try:
        info = path.stat()
    except FileNotFoundError:
        return ()
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def queue_revision(control: Path, state: Path) -> str | None:
    root = control / "automation/do_again"
    outbox = state / "browser_outbox"
    locks = state / "locks"
    holds = state / "browser_delivery_holds"
    if (_stamp(state / "browser_submission_uncertain.json")
            or (_stamp(holds) and any(holds.iterdir()))
            or (_stamp(outbox) and any(outbox.glob("*.json")))
            or (_stamp(locks) and any(locks.glob("*.lock")))):
        return None
    records = []
    for section in ("requests", "receipts", "cancellations"):
        directory = root / section
        if _stamp(directory):
            records.extend((section, path.name, _stamp(path)) for path in sorted(directory.glob("*.json")))
    return request_fingerprint({
        "queue": records, "outbox": _stamp(outbox), "delivered": _stamp(state / "browser_deliveries.json"),
        "progress": _stamp(state / "progress_review.json"),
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


@dataclass(frozen=True)
class Reservation:
    path: Path
    identity: dict

    def read(self) -> dict | None:
        if self.path.is_symlink() or self.path.parent.is_symlink():
            raise BrowserError("indirect wake history")
        try:
            row = json.loads(self.path.read_bytes())
        except FileNotFoundError:
            return None
        if (not isinstance(row, dict) or row.get("version") != 1 or row.get("identity") != self.identity
                or row.get("phase") not in {"uncertain", "submitted_unverified", "observed"}
                or not isinstance(row.get("marker"), str) or not row["marker"]):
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

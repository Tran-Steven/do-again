"""Trusted production entrypoints fail closed before preparation or claiming."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from typing import Callable
import re
import sys
import time
from pathlib import Path

from ..core.schema import OperatorError, request_fingerprint
from .authority import project_identity
from .macos_execution import EXECUTION_ROOT
from .macos_client import broker_request, project_channel


def check_active_status(status: dict, *, canary: bool = False, embedded: bool = False) -> None:
    if (not isinstance(status, dict) or status.get('operator_intent') != 'active'
            or status.get('enforcement_verified') is not True):
        raise OperatorError('operator or enforcement gate is closed')
    if ("chat_assignment" in status) != embedded or embedded and canary:
        raise OperatorError("project role does not authorize this operation")
    if not canary and (status.get('production_ready') is not True or 'fixture' in status):
        raise OperatorError('project admission is closed by operator intent or incomplete production migration')


def require_active(repo: Path, *, timeout: float | None = None, canary: tuple | None = None) -> dict:
    if sys.platform != 'darwin':
        raise OperatorError('verified native project admission is unavailable; no fallback')
    if canary is not None and repo != Path.home().resolve() / ".do-again-read-fixture/fixture":
        raise OperatorError("canary requires the dedicated fixture")
    status = broker_request(repo, {'operation': 'status'}, timeout=timeout)
    check_active_status(status, canary=canary is not None)
    if canary is not None:
        from .fixture import validate_client
        validate_client(repo, canary, status)
    return status


def reject_legacy_runtime(repo: Path) -> None:
    # Legacy installers copy writable source and start an unrestricted operator
    # daemon. They must remain unavailable even after broker execution is ready.
    require_active(repo)
    raise OperatorError('legacy runtime preparation is disabled; use guarded immutable deployment')

def _check_role(grant, project):
    from ..browser.dispatch import verified_chat_route
    keys = {"version", "project", "source_sha", "controller_sha256", "uid", "goal_revision", "epoch",
            "authority", "route", "not_before", "expires", "limit", "conversation_sha256", "session_sha256"}
    if (not isinstance(grant, dict) or set(grant) != keys
            or any(type(grant[k]) is not int for k in ("version", "uid", "epoch", "not_before", "expires", "limit"))
            or grant["version"] != 1 or grant["project"] != project or grant["epoch"] <= 0
            or not 400 <= grant["uid"] < 500 or not 0 < grant["limit"] <= 64
            or not 0 < grant["not_before"] < grant["expires"] <= grant["not_before"] + 36000
            or not isinstance(grant["goal_revision"], str) or not grant["goal_revision"].strip()
            or not isinstance(grant["source_sha"], str) or not re.fullmatch("[a-f0-9]{40}", grant["source_sha"])
            or any(not isinstance(grant[k], str) or not re.fullmatch("[a-f0-9]{64}", grant[k])
                   for k in ("project", "controller_sha256", "conversation_sha256", "session_sha256"))
            or not isinstance(grant["authority"], dict) or set(grant["authority"]) != {"repo_head", "repo_branch"}
            or not isinstance(grant["authority"]["repo_head"], str)
            or not re.fullmatch("[a-f0-9]{40}", grant["authority"]["repo_head"])
            or not (grant["authority"]["repo_branch"] is None or isinstance(grant["authority"]["repo_branch"], str)
                    and 0 < len(grant["authority"]["repo_branch"]) <= 255)
            or not verified_chat_route(dict(required_route=grant["route"], observed_route=grant["route"]), grant["route"])):
        raise OperatorError("invalid delivery role")


def check_assignment(grant, project, status):
    """Validate the separately approved, time-limited role against the native project."""
    _check_role(grant, project)
    check_active_status(status, embedded=True)
    if (not grant["not_before"] <= time.time() < grant["expires"]
            or any(type(status.get(k)) is not type(grant[k]) or status[k] != grant[k]
                   for k in ("source_sha", "uid", "goal_revision", "epoch", "authority"))
            or status.get("worktree") != str(EXECUTION_ROOT / project / "worktree")
            or status.get("unresolved_executions") != []
            or status.get("enforcement_blocker") is not None
            or status.get("chat_assignment") != request_fingerprint(grant)
            or type(status.get("chat_remaining")) is not int or not 0 <= status["chat_remaining"] <= grant["limit"]):
        raise OperatorError("embedded assignment and active authority differ")


def preflight_embedded(repo: Path, grant: dict, *, current=None) -> dict:
    """Offline policy comparison only. No account lookup, native grant, browser or project creation."""
    from ..browser.dispatch import embedded_profile
    from ..browser.errors import BrowserError
    from ..core.control import control_stat
    from ..service.runtime import _service_identity
    if not repo.is_absolute() or repo.resolve(strict=True) != repo:
        raise OperatorError("canonical project path required")
    project = project_identity(repo)
    _check_role(grant, project)
    home = Path.home() / ".do_again"
    layout = _service_identity(repo)
    resources = (layout.root, home / "browser/leases" / (layout.key + ".json"),
                 home / "browser/projects" / (layout.key + ".json"), home / "browser/project_state" / layout.key)
    if (layout.root.parents[1] != home.resolve() or home.is_symlink()
            or any(control_stat(home, path) is not None for path in resources)):
        raise OperatorError("reconcile the prior project and browser records before handoff")
    try:
        route, inputs = embedded_profile(repo, grant["authority"]["repo_head"], current=current)
    except (BrowserError, OSError, ValueError, RecursionError) as exc:
        raise OperatorError("unverified embedded policy") from exc
    if route != grant["route"]:
        raise OperatorError("delivery route differs from the project")
    return dict(proposal_sha256=request_fingerprint(grant), project=project, profile=inputs,
                native_admission="unchecked", active=False)


def require_embedded(repo: Path, grant: dict, *, through=None, current=None) -> tuple:
    """Only a dedicated project with no concurrent general-purpose operator can deliver."""
    if sys.platform != "darwin":
        raise OperatorError("native delivery admission is unavailable")
    proposal = preflight_embedded(repo, grant, current=current)
    status = broker_request(repo, {"operation": "status"}, timeout=3)
    check_assignment(grant, proposal["project"], status)
    if through is not None and (not status["chat_remaining"] or not time.time() < through < grant["expires"]):
        raise OperatorError("insufficient remaining delivery permission for new work")
    return grant["route"], grant["goal_revision"], grant["epoch"], proposal["proposal_sha256"]


@dataclass(frozen=True)
class DeliveryFence:
    repo: Path
    assignment: str
    deadline: int | None = None

    def bounded(self, deadline: int):
        return DeliveryFence(self.repo, self.assignment, min(deadline, self.deadline) if self.deadline is not None else deadline)

    def check_capacity(self):
        if self.deadline is not None and time.time() >= self.deadline:
            raise OperatorError("project delivery deadline reached")
        status = broker_request(self.repo, {"operation": "status"}, timeout=3)
        check_active_status(status, embedded=True)
        if (status["chat_assignment"] != self.assignment or type(status.get("chat_remaining")) is not int
                or not 0 < status["chat_remaining"] <= 64):
            raise OperatorError("delivery allowance is unavailable")

    def __call__(self, request, proof):
        return reserve_embedded(self.repo, self.assignment, request, proof, until=self.deadline)


@dataclass(frozen=True)
class DispatchWindow:
    deadline: float
    issued: float
    expires: int
    connected: Callable[[], bool]

    def remaining(self):
        if not self.connected():
            return 0.0
        now = time.time()
        return min(self.deadline - time.monotonic(), self.expires - now, self.issued + 4 - now) if now >= self.issued else 0.0

    def __call__(self):
        return self.remaining() > 0


@contextmanager
def reserve_embedded(repo: Path, assignment: str, request: dict, proof: dict, *, until=None):
    """Cross the operator pause boundary exactly once for an already journaled local turn."""
    packet = dict(operation="reserve_chat", assignment=assignment, turn=request_fingerprint(request["key"]),
                  evidence=request_fingerprint([request, proof]))
    start = time.time()
    if until is not None and (type(until) is not int or until <= start):
        raise OperatorError("project delivery deadline reached")
    span = 4 if until is None else min(4, until - start)
    deadline = time.monotonic() + span
    with project_channel(repo, packet, timeout=span, watch=True) as (result, connected):
        if (not isinstance(result, dict) or set(result) != {"permit", "expires"}
                or result["permit"] != request_fingerprint(packet) or type(result["expires"]) is not int):
            raise OperatorError("embedded admission is unconfirmed or expired")
        expires = result["expires"] if until is None else min(until, result["expires"])
        active = DispatchWindow(deadline, start, expires, connected)
        if not active():
            raise OperatorError("embedded admission expired")
        yield active

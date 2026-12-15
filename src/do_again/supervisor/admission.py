"""Trusted production entrypoints fail closed before preparation or claiming."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import json
from typing import Callable
import re
import sys
import time
import unicodedata
from pathlib import Path, PurePosixPath

from ..core.schema import OperatorError, canonical_json, request_fingerprint, unique_object
from .authority import project_identity
from .macos_execution import EXECUTION_ROOT, ExecutionBlocked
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


_OTHER_CAPABILITIES = (
    "controller_scope", "controller_goal", "controller_profile", "reviewed_task_scope",
    "hosted_planning_scope", "browser_planning_scope", "development_scope", "live_canary", "codex_canary",
)


def _registered_assignment(config, role):
    grant = role["chat_assignment"]
    _check_role(grant, role.get("key"))
    rows = config.get("projects")
    approvals = config.get("dependency_artifacts", {})
    if (set(role) != {"key", "repo", "account", "uid", "gid", "worktree", "executables",
                     "source_sha", "goal_revision", "chat_assignment"}
            or role["uid"] != grant["uid"] or role["source_sha"] != grant["authority"]["repo_head"]
            or role["goal_revision"] != grant["goal_revision"] or config.get("source_sha") != grant["source_sha"]
            or not isinstance(config.get("python"), str) or role["executables"] != [config["python"]]
            or "fixture" in config or any(config.get(key) is not None for key in _OTHER_CAPABILITIES)
            or not isinstance(approvals, dict) or role["key"] in approvals
            or not isinstance(rows, list) or not all(isinstance(p, dict) for p in rows)
            or canonical_json([p for p in rows if p.get("key") == role["key"]]) != canonical_json([role])):
        raise ExecutionBlocked("conflicting permissions for embedded delivery")
    return grant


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


def _compare_parent(row, source, status, review):
    from ..service.rollout import _confirmed_stopped
    journal = status["effect_journal"]
    if (status["operator_intent"] != "maintenance" or status["production_ready"] is not False
            or type(status["epoch"]) is not int or status["epoch"] < 1
            or status["source_sha"] != source or type(status["uid"]) is not int
            or status["authority"]["repo_head"] != row["source_sha"]
            or status["enforcement_blocker"] is not None or status["controller_enabled"] is not False
            or status["canary_authorized"] is not False or "chat_assignment" in status or "chat_assignment" in row
            or any(status[k] != row[k] for k in ("uid", "goal_revision", "worktree", "executables"))
            or any(status[k] != [] for k in ("unresolved_executions", "inflight_request_ids",
                                              "quarantined_publications"))
            or type(journal["schema_version"]) is not int or journal["schema_version"] != 1
            or not re.fullmatch("[a-f0-9]{64}", journal["sha256"])
            or any(type(journal["counts"][k]) is not int or journal["counts"][k] < 0
                   for k in ("execution", "capability_intent"))
            or review["repo"] != row["repo"] or review["service"]["repo"] != row["repo"]
            or review["safe"] is not True
            or not _confirmed_stopped(review["service"])
            or any(review[k] != [] for k in ("blockers", "pending_requests", "started_requests", "outbox_pending"))):
        raise OperatorError("parent maintenance or outstanding work is unresolved")


def _compare_routes(config):
    from .fixture import ACCOUNT
    from .macos_execution import INSTALL_ROOT, SOCKET_ROOT
    home = PurePosixPath(config["operator_home"])
    if (home.anchor != "/" or home.as_posix() != config["operator_home"] or ".." in home.parts or home == home.parent
            or any(type(config[k]) is not int or config[k] <= 0 for k in ("operator_uid", "operator_gid"))
            or config["python"] != (INSTALL_ROOT / "current/runtimes/python/bin/python3").as_posix()):
        raise OperatorError("invalid externally supplied operator identity")
    fixture = home / ".do-again-read-fixture"

    def key(path):
        return hashlib.sha256(path.as_posix().encode()).hexdigest()

    def equivalent(path):
        return PurePosixPath(unicodedata.normalize("NFD", path.as_posix()).casefold())

    prefixes = {key(fixture / "fixture")[:12]}
    accounts, ids = {ACCOUNT}, {config["operator_uid"], config["operator_gid"]}
    paths = [equivalent(p) for p in (fixture, home / ".do_again", INSTALL_ROOT, EXECUTION_ROOT, SOCKET_ROOT)]
    for row in config["projects"]:
        path, uid, account = PurePosixPath(row["repo"]), row["uid"], row["account"]
        folded, prefix = equivalent(path), key(path)[:12]
        if (path.anchor != "/" or path.as_posix() != row["repo"] or ".." in path.parts or "\0" in row["repo"]
                or row["key"] != key(path) or prefix in prefixes
                or not re.fullmatch("[a-f0-9]{40}", row["source_sha"])
                or not isinstance(row["goal_revision"], str) or not row["goal_revision"].strip()
                or row["worktree"] != (EXECUTION_ROOT / row["key"] / "worktree").as_posix()
                or not re.fullmatch(r"_doagain_[a-z0-9]{2,20}", account) or account in accounts
                or type(uid) is not int or type(row["gid"]) is not int or uid != row["gid"]
                or not 400 <= uid < 500 or uid in ids
                or any(folded.is_relative_to(p) or p.is_relative_to(folded) for p in paths)):
            raise OperatorError("conflicting supplied project or host identity")
        prefixes.add(prefix)
        accounts.add(account)
        ids.add(uid)
        paths.append(folded)


def compare_embedded_upgrade(*, config_bytes: bytes, manifest_bytes: bytes, manifest_sha256: str,
                             proposed: dict, preflight: dict, statuses: dict, assessments: dict) -> dict:
    """Compare externally supplied records only. No native inspection, admission or cutover."""
    from .macos_execution import INSTALL_ROOT
    try:
        if (any(type(b) is not bytes or not 0 < len(b) <= 2 * 1024**2 for b in (config_bytes, manifest_bytes))
                or hashlib.sha256(manifest_bytes).hexdigest() != manifest_sha256):
            raise OperatorError("previous manifest pin is unavailable or changed")
        prior, manifest = (json.loads(b, object_pairs_hook=unique_object) for b in (config_bytes, manifest_bytes))
        parents, rows = prior["projects"], proposed["projects"]
        keys = {p["key"] for p in parents}
        if (manifest["files"]["config.json"] != hashlib.sha256(config_bytes).hexdigest()
                or manifest["source_sha"] != prior["source_sha"] or not re.fullmatch("[a-f0-9]{40}", prior["source_sha"])
                or any(type(d["schema_version"]) is not int or d["schema_version"] != 1 for d in (manifest, prior))
                or prior["production_ready"] is not False or "fixture" in prior
                or prior["authority_path"] != (INSTALL_ROOT / "state/supervisor.sqlite").as_posix()
                or type(parents) is not list or len(parents) != 3 or len(keys) != len(parents)
                or type(rows) is not list or len(rows) != len(parents) + 1
                or keys != statuses.keys() or keys != assessments.keys()):
            raise OperatorError("incomplete or incompatible protected installation metadata")
        role = rows[-1]
        grant = _registered_assignment(proposed, role)
        expected = dict(prior, projects=[*parents, role], source_sha=grant["source_sha"])
        if (canonical_json(proposed) != canonical_json(expected) or grant["epoch"] != 2
                or preflight["project"] != role["key"] or preflight["active"] is not False
                or preflight["native_admission"] != "unchecked" or preflight["proposal_sha256"] != request_fingerprint(grant)
                or set(preflight["profile"]) != {"do-again.toml", "do-again-chat-route.json"}
                or not all(re.fullmatch("[a-f0-9]{40}", oid) for oid in preflight["profile"].values())):
            raise OperatorError("proposal must preserve every parent and add only the supplied delivery role")
        _compare_routes(proposed)
        for row in parents:
            _compare_parent(row, prior["source_sha"], statuses[row["key"]], assessments[row["key"]])
        external = dict(manifest=manifest_sha256, proposed=proposed, policy=preflight,
                        statuses=statuses, assessments=assessments)
        return dict(external_inputs_sha256=request_fingerprint(external),
                    host_inventory="unverified", registration_epoch="unverified", native_admission="unchecked",
                    installable=False, active=False)
    except (AttributeError, KeyError, IndexError, TypeError, ValueError, RecursionError):
        raise OperatorError("missing or invalid external migration evidence") from None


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


class DeliveryLimitReached(OperatorError):
    """The currently authorized assignment has no unspent deliveries."""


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
                or not 0 <= status["chat_remaining"] <= 64):
            raise OperatorError("delivery allowance is unavailable")
        if status["chat_remaining"] == 0:
            raise DeliveryLimitReached("delivery allowance is exhausted")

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

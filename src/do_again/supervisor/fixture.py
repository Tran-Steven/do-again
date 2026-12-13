"""Separate one-file fixture profile. No production authority or operator RPC."""
from __future__ import annotations

import hashlib
import os
import re
import threading
from pathlib import Path

from ..core import read_canary as c
from ..core.persistence import reserve_bytes
from ..core.schema import canonical_json, request_fingerprint
from .authority import project_identity
from .macos_execution import (
    EXECUTION_ROOT, SOCKET_ROOT, ExecutionBlocked, project_from_dict,
)
from .macos_server import worktree_authority
from .read_canary import read_once

ROOT = Path("/Library/Application Support/DoAgainReadFixture")
ACCOUNT = "_doagain_read"
ROLE = "isolated-read-fixture-v1"
MAIN = {"repo_head": c.HEAD, "repo_branch": "main"}


def check(value):
    if not value:
        raise ExecutionBlocked("isolated fixture binding or approval mismatch")


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def configuration(home: Path, operator: int, group: int, execution: int, source: str) -> dict:
    check(home.is_absolute() and home.resolve() == home and home != Path("/")
          and all(type(x) is int and x > 0 for x in (operator, group, execution))
          and re.fullmatch("[a-f0-9]{40}", source))
    root = home / ".do-again-read-fixture"
    repo = root / "fixture"
    check(repo.resolve() == repo)
    key = project_identity(repo)
    python = ROOT / "current/runtimes/python/bin/python3"
    git = ROOT / "current/runtimes/git/bin/git"
    project = dict(key=key, repo=str(repo), uid=execution, gid=execution, account=ACCOUNT,
                   worktree=str(EXECUTION_ROOT / key / "worktree"), executables=[str(python)],
                   source_sha=c.HEAD)
    project_from_dict(project).validate(operator)
    return dict(schema_version=1, kind=ROLE, operator_uid=operator, operator_gid=group,
                operator_home=str(home), projects=[project], source_sha=source, production_ready=False,
                python=str(python), git=str(git), authority_path=str(ROOT / "state/authority.sqlite"),
                socket=str(SOCKET_ROOT / (key[:24] + ".sock")), client_home=str(root / "client"),
                policy_sha256=sha(c.POLICY), settings_sha256=sha(c.SETTINGS), route_sha256=c.SHA256,
                branch=c.CONTROL, remote="origin", remote_sha256=sha(c.ORIGIN.encode()),
                gestures=1, service="once", startup="maintenance")


def validate_config(config: dict):
    item, = config["projects"]
    expected = configuration(Path(config["operator_home"]), config["operator_uid"],
                             config["operator_gid"], item["uid"], config["source_sha"])
    check(canonical_json(config) == canonical_json(expected))
    return project_from_dict(item)


def grant(config, request, *, manifest_sha256, native_proof_sha256, destination_sha256, control_tip):
    validate_config(config)
    for digest in (manifest_sha256, native_proof_sha256, destination_sha256):
        check(re.fullmatch(r"[0-9a-f]{64}", digest))
    check(re.fullmatch(r"[0-9a-f]{40}", control_tip))
    fingerprint = request_fingerprint(request)
    c.validate(request, request["request_id"], fingerprint, fresh=False)
    check(request["expected"]["repo_head"] == c.HEAD)
    return dict(kind=ROLE, config_sha256=request_fingerprint(config), request=request,
                request_fingerprint=fingerprint, manifest_sha256=manifest_sha256,
                native_proof_sha256=native_proof_sha256, destination_sha256=destination_sha256,
                control_tip=control_tip, epoch=2, gestures=1)


def validate_client(repo: Path, scope: tuple, status: dict) -> None:
    c.identity(*scope)
    binding = status.get("fixture", {})
    root = Path.home().resolve() / ".do-again-read-fixture"
    check(repo == root / "fixture" and repo.resolve() == repo
          and Path(os.environ.get("DO_AGAIN_HOME", "")) == root / "client"
          and (root / "client").resolve() == root / "client"
          and status.get("production_ready") is False and status.get("epoch") == 2
          and status.get("authority") == MAIN and status.get("unresolved_executions") == []
          and status.get("goal_revision") == request_fingerprint(binding)
          and binding.get("kind") == ROLE and binding.get("gestures") == 1
          and binding.get("request_fingerprint") == scope[1])
    c.validate(binding["request"], *scope)


class FixtureBroker:
    """Only an independently opened, fresh, single-epoch fixture can answer."""
    def __init__(self, config, registry, ledger, state, attest):
        self.project = validate_config(config)
        self.config = config
        self.registry = registry
        self.ledger = ledger
        self.state = state
        self.attest = attest
        self.lock = threading.Lock()

    def dispatch(self, packet, uid):
        check(type(uid) is int and uid == self.config["operator_uid"])
        with self.lock, self.registry.admit(self.project.repo, "isolated fixture") as admission:
            check(validate_config(self.config) == self.project)
            binding = self.attest()
            revision = request_fingerprint(binding)
            check(admission["epoch"] == binding["epoch"] == 2 and admission["goal_revision"] == revision
                  and binding["config_sha256"] == request_fingerprint(self.config))
            request = binding["request"]
            rid = request["request_id"]
            fingerprint = binding["request_fingerprint"]
            c.validate(request, rid, fingerprint)
            check(worktree_authority(self.project.worktree) == MAIN and request["expected"]["repo_head"] == c.HEAD)
            if packet == {"operation": "status"}:
                return dict(operator_intent="active", enforcement_verified=True, production_ready=False,
                            authority=dict(MAIN), goal_revision=revision, epoch=2, uid=self.project.uid,
                            source_sha=self.config["source_sha"], worktree=str(self.project.worktree),
                            fixture=binding, unresolved_executions=self.ledger.pending(self.project.key))
            read_packet = dict(operation="canary_read", request=request, request_fingerprint=fingerprint,
                               expected_epoch=2, goal_revision=revision)
            if canonical_json(packet) == canonical_json(read_packet):
                return read_once(self.project, self.ledger, read_packet)
            check(set(packet) == {"operation", "request_fingerprint", "goal_revision", "reservation_sha256"}
                  and packet["operation"] == "reserve_canary_notice"
                  and packet["request_fingerprint"] == fingerprint and packet["goal_revision"] == revision
                  and re.fullmatch(r"[0-9a-f]{64}", packet["reservation_sha256"]))
            check(self.ledger.lookup(self.project.key, rid, request_fingerprint(read_packet))
                  == c.expected_result(c.DATA))
            try:
                reserve_bytes(self.state / "gesture.json", canonical_json(packet) + b"\n")
            except OSError as exc:
                raise ExecutionBlocked("notice reservation uncertain or already spent") from exc
            return {"reserved": packet["reservation_sha256"]}

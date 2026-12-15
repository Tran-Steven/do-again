"""Separate one-file fixture profile. No production authority or operator RPC."""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sys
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


def existing_installation(home, operator, execution):
    """Read only the two small protected metadata files. No installed worker RPC."""
    from .macos_execution import INSTALL_ROOT, private_root_file

    paths = [INSTALL_ROOT / "current" / name for name in ("config.json", "manifest.json")]
    for path in paths:
        private_root_file(path)
        check(0 < path.stat().st_size <= 2 * 1024**2)
    config_bytes, manifest_bytes = (p.read_bytes() for p in paths)
    return parent_identity(home, operator, execution, config_bytes, manifest_bytes)


def parent_identity(home, operator, execution, config_bytes, manifest_bytes):
    from .macos_execution import INSTALL_ROOT

    config, manifest = json.loads(config_bytes), json.loads(manifest_bytes)
    items = config["projects"]
    check(manifest["files"]["config.json"] == sha(config_bytes)
          and config["source_sha"] == manifest["source_sha"]
          and config["production_ready"] is False and config["operator_uid"] == operator
          and config["operator_home"] == str(home)
          and config["authority_path"] == str(INSTALL_ROOT / "state/supervisor.sqlite")
          and len(items) == len({x["key"] for x in items}) == len({x["uid"] for x in items}) > 0)
    root = home / ".do-again-read-fixture"
    key = project_identity(root / "fixture")
    for row in items:
        old = Path(row["repo"])
        check(old.is_absolute() and old != root and root not in old.parents and old not in root.parents
              and sha(os.fsencode(old)) == row["key"] and not row["key"].startswith(key[:24])
              and row["worktree"] == str(EXECUTION_ROOT / row["key"] / "worktree")
              and row["account"] != ACCOUNT and execution not in (row["uid"], row["gid"]))
    return sha(manifest_bytes), config


def require_parent_maintenance(config):
    from .authority import AuthorityRegistry
    from .macos_execution import MacOSProcesses, private_root_file

    item = config["projects"][0]
    pin, previous = existing_installation(Path(config["operator_home"]), config["operator_uid"], item["uid"])
    check(pin == config["existing_manifest_sha256"])
    path = Path(previous["authority_path"])
    private_root_file(path)
    registry = AuthorityRegistry(path, owner_uid=0)
    processes = MacOSProcesses()
    snapshots = {}
    for row in previous["projects"]:
        status = registry.status(Path(row["repo"]))
        check(status["intent"] == "maintenance" and not processes.owned(row["uid"]))
        snapshots[row["key"]] = status
    return request_fingerprint(snapshots)


def configuration(home: Path, operator: int, group: int, execution: int, source: str, *, parent: str) -> dict:
    check(home.is_absolute() and home.resolve() == home and home != Path("/")
          and all(type(x) is int and x > 0 for x in (operator, group, execution))
          and re.fullmatch("[a-f0-9]{40}", source) and re.fullmatch("[a-f0-9]{64}", parent))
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
                gestures=1, service="once", startup="maintenance", existing_manifest_sha256=parent)


def validate_config(config: dict):
    item, = config["projects"]
    expected = configuration(Path(config["operator_home"]), config["operator_uid"],
                             config["operator_gid"], item["uid"], config["source_sha"],
                             parent=config["existing_manifest_sha256"])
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


def verify_git_path(git: Path):
    helper = git.with_name("git-remote-https")
    check(shutil.which("git") == str(git) and os.environ.get("GIT_EXEC_PATH") == str(git.parent)
          and os.environ.get("GIT_ALLOW_PROTOCOL") == "https" and os.environ.get("GIT_TERMINAL_PROMPT") == "0"
          and not helper.is_symlink() and helper.is_file() and os.access(helper, os.X_OK))


def verify_client_install(repo: Path, status: dict):
    from .macos_execution import private_root_file

    root = ROOT / "current"
    manifest_path, config_path = root / "manifest.json", root / "config.json"
    private_root_file(manifest_path)
    private_root_file(config_path)
    binding = status["fixture"]
    raw = manifest_path.read_bytes()
    check(sha(raw) == binding["manifest_sha256"])
    manifest = json.loads(raw)
    config = json.loads(config_path.read_bytes())
    project = validate_config(config)
    check(project.repo == repo and project.uid == status["uid"] and config["operator_uid"] == os.getuid()
          and config["source_sha"] == status["source_sha"] == manifest["source_sha"]
          and request_fingerprint(config) == binding["config_sha256"]
          and sys.flags.isolated and sys.flags.no_site and sys.flags.dont_write_bytecode
          and Path(sys.executable) == Path(config["python"])
          and Path(__file__) == root / "package/do_again/supervisor/fixture.py")
    verify_git_path(Path(config["git"]))
    for name in ("config.json", "policy.json", "runtimes/python/bin/python3", "runtimes/git/bin/git",
                 "runtimes/git/bin/git-remote-https",
                 "package/do_again/supervisor/fixture.py", "package/do_again/service/canary.py",
                 "package/do_again/service/canary_agent.py"):
        path = root / name
        private_root_file(path)
        with path.open("rb") as stream:
            check(hashlib.file_digest(stream, "sha256").hexdigest() == manifest["files"][name])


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
    verify_client_install(repo, status)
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

from __future__ import annotations

import os
from pathlib import Path

from ..core.schema import OperatorError, atomic_json, utc_now
from .isolated_cycle import HEAD_RE, _export, _git
from .isolated_planner import _ack_matches_plan, _execution_context, _receipt_digest
from ..core.control import read_journal
from .isolated_worker import _load_verified_receipt


def _private_state(state_dir: Path) -> None:
    state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    info = state_dir.stat()
    if hasattr(os, "getuid") and (
        info.st_uid != os.getuid() or info.st_mode & 0o077
    ):
        raise OperatorError("isolated development state must be user-private")


def _sandbox_path(state_dir: Path) -> Path:
    workspace = state_dir / "isolated-source"
    if workspace.is_symlink():
        raise OperatorError("isolated source must not be a symlink")
    return workspace


def _sandbox_record(state_dir: Path) -> tuple[Path, dict]:
    record_file = state_dir / "isolated-sandbox.json"
    if record_file.is_symlink() or not record_file.is_file():
        raise OperatorError("isolated source marker is missing or aliased")
    marker = read_journal(record_file, "isolated source marker")
    workspace = _sandbox_path(state_dir)
    if (not isinstance(marker, dict)
            or type(marker.get("schema_version")) is not int or marker["schema_version"] != 1
            or marker.get("remote_push_enabled") is not False
            or not all(isinstance(marker.get(k), str) and HEAD_RE.fullmatch(marker[k])
                       for k in ("initial_head", "original_head"))
            or marker.get("workspace") != str(workspace)
            or not workspace.is_dir()
            or not (workspace / ".git").is_dir()):
        raise OperatorError("isolated source does not match its durable marker")
    return workspace, marker


def create_isolated_sandbox(*, source_repo: Path, state_dir: Path) -> dict:
    if Path(source_repo).is_symlink() or Path(state_dir).is_symlink():
        raise OperatorError("sandbox paths must not be symlink aliases")
    source_repo = Path(source_repo).resolve()
    state_dir = Path(state_dir).resolve()
    if (source_repo == state_dir or source_repo in state_dir.parents
            or state_dir in source_repo.parents
            or not source_repo.is_dir() or not (source_repo / ".git").exists()):
        raise OperatorError("sandbox requires an independent source Git checkout")
    _private_state(state_dir)
    workspace = _sandbox_path(state_dir)
    record_file = state_dir / "isolated-sandbox.json"
    if record_file.exists() or record_file.is_symlink():
        existing, marker = _sandbox_record(state_dir)
        if marker.get("original_repo") != str(source_repo):
            raise OperatorError("isolated state is owned by a different source")
        if _git(existing, "status", "--porcelain", "--untracked-files=all").stdout.strip():
            raise OperatorError("existing isolated source has uncommitted changes")
        return {
            "state": "existing",
            "workspace": str(existing),
            "head": _git(existing, "rev-parse", "HEAD").stdout.decode().strip(),
            "original_repo_unchanged": True,
        }
    if workspace.exists() or workspace.is_symlink():
        raise OperatorError("isolated source exists without a durable marker")
    head = _git(source_repo, "rev-parse", "HEAD").stdout.decode().strip()
    workspace.mkdir(mode=0o700)
    _export(source_repo, workspace, head)
    if _git(source_repo, "rev-parse", "HEAD").stdout.decode().strip() != head:
        raise OperatorError("source HEAD changed during committed snapshot export")
    _git(workspace, "init", "-q", "-b", "isolated-development")
    _git(workspace, "add", "-f", "--all")
    _git(
        workspace, "-c", "user.name=Do Again Sandbox",
        "-c", "user.email=do-again@invalid.example",
        "commit", "-qm", "isolated source baseline")
    isolated_head = _git(workspace, "rev-parse", "HEAD").stdout.decode().strip()
    marker = {
        "schema_version": 1,
        "original_repo": str(source_repo),
        "original_head": head,
        "workspace": str(workspace),
        "initial_head": isolated_head,
        "created_at_utc": utc_now().isoformat(),
        "remote_push_enabled": False,
    }
    atomic_json(record_file, marker)
    return {
        "state": "created", "workspace": str(workspace),
        "head": isolated_head, "original_head": head,
        "original_repo_unchanged": True,
    }


def _verified_advance_inputs(agent, marker: dict, request_id: str, *, refresh: bool):
    state_dir = agent.state_dir
    receipt = _load_verified_receipt(agent, request_id, refresh=refresh)
    if receipt is None or receipt.get("state") != "succeeded":
        raise OperatorError("cannot advance without a successful isolated coding receipt")
    report = state_dir / "receipt-reports" / (request_id + ".json")
    if report.is_symlink() or not report.is_file():
        raise OperatorError("ChatGPT has not acknowledged the verified receipt")
    acknowledged = read_journal(report, "receipt acknowledgment")
    receipt_digest = _receipt_digest(receipt)
    if acknowledged.get("receipt_sha256") != receipt_digest:
        raise OperatorError("acknowledgment does not attest this exact receipt")
    patch = receipt["result"]["result"]["isolated_patch"]
    intent = read_journal(state_dir / "planning-intents" / (request_id + ".json"), "published planning intent")
    context = _execution_context(agent.control_worktree, agent.branch, agent.executor.image,
                                 Path(marker["original_repo"]))
    if (intent.get("source_head") != patch["source_head"] or intent.get("execution_context_sha256") != context
            or not _ack_matches_plan(acknowledged, intent, receipt)):
        raise OperatorError("acknowledgment does not attest the tested plan, route and receipt")
    return patch, receipt_digest, intent


def _verify_advance_commit(workspace, previous, patch, receipt_digest, request_id):
    commit = previous.get("sandbox_commit")
    if (previous.get("state") not in {"completed", "commit_prepared"}
            or previous.get("receipt_sha256") != receipt_digest
            or previous.get("request_id") != request_id or previous.get("source_head") != patch["source_head"]
            or previous.get("patch_sha256") != patch["patch_sha256"]
            or not isinstance(commit, str) or not HEAD_RE.fullmatch(commit)):
        raise OperatorError("prior isolated advancement is uncertain or changed")
    actual = _git(workspace, "show", "-s", "--format=%P%n%T", commit).stdout.decode().splitlines()
    if actual != [patch["source_head"], previous.get("sandbox_tree")]:
        raise OperatorError("advanced commit differs from the journal")
    return commit


def _recover_advance(workspace, journal, previous, patch, receipt_digest, request_id, head):
    commit = _verify_advance_commit(workspace, previous, patch, receipt_digest, request_id)
    prepared = previous["state"] == "commit_prepared"
    if prepared and head == patch["source_head"]:
        if (_git(workspace, "diff", "--name-only").stdout
                or _git(workspace, "ls-files", "--others", "--exclude-standard").stdout
                or _git(workspace, "write-tree").stdout.decode().strip() != previous["sandbox_tree"]):
            raise OperatorError("prepared isolated tree changed before recovery")
        _git(workspace, "update-ref", "HEAD", commit, head)
        previous["recovered_before_ref_update"] = True
    elif head != commit:
        raise OperatorError("prior isolated advancement is uncertain or changed")
    elif prepared:
        previous["recovered_after_ref_update"] = True
    if _git(workspace, "status", "--porcelain", "--untracked-files=all").stdout.strip():
        raise OperatorError("advanced workspace is dirty")
    if prepared:
        previous.update(state="completed", completed_at_utc=utc_now().isoformat())
        atomic_json(journal, previous)
    return {"state": "already_advanced", "request_id": request_id,
            "sandbox_commit": commit, "original_repo_unchanged": True,
            "production_deployed": False, "automatic_merge": False}


def advance_isolated_sandbox(agent, *, request_id: str) -> dict:
    state_dir = Path(agent.state_dir).resolve()
    workspace, marker = _sandbox_record(state_dir)
    if Path(agent.repo).resolve() != workspace:
        raise OperatorError("worker source is not the isolated development workspace")
    patch, receipt_digest, _ = _verified_advance_inputs(agent, marker, request_id, refresh=True)
    output = state_dir / "isolated-advances"
    if output.is_symlink():
        raise OperatorError("indirect isolated advancement")
    journal = output / (request_id + ".json")
    head = _git(workspace, "rev-parse", "HEAD").stdout.decode().strip()
    if journal.exists() or journal.is_symlink():
        previous = read_journal(journal, "isolated advancement")
        return _recover_advance(workspace, journal, previous, patch, receipt_digest, request_id, head)
    if head != patch["source_head"]:
        raise OperatorError("isolated source HEAD differs from tested patch base")
    if _git(workspace, "status", "--porcelain", "--untracked-files=all").stdout.strip():
        raise OperatorError("isolated source is dirty; no patch application")
    patch_file = state_dir / "isolated-patches" / patch["patch_file"]
    changed = set()
    for line in _git(workspace, "apply", "--numstat", str(patch_file)).stdout.decode().splitlines():
        values = line.split("\t", 2)
        if (len(values) != 3 or not values[0].isdigit()
                or not values[1].isdigit() or not values[2]):
            raise OperatorError("isolated patch has unsupported or binary changes")
        changed.add(values[2])
    if changed != set(patch["files"]):
        raise OperatorError("patch affects unapproved isolated source paths")
    _git(workspace, "apply", "--check", "--index", str(patch_file))
    output.mkdir(mode=0o700, exist_ok=True)
    progress = {
        "schema_version": 1, "state": "reserved",
        "request_id": request_id,
        "source_head": head,
        "patch_sha256": patch["patch_sha256"],
        "receipt_sha256": receipt_digest,
        "reserved_at_utc": utc_now().isoformat(),
    }
    atomic_json(journal, progress)
    _git(workspace, "apply", "--index", str(patch_file))
    staged = set(_git(workspace, "diff", "--cached", "--name-only").stdout.decode().splitlines())
    if staged != changed:
        raise OperatorError("staged isolated files differ from the tested patch")
    # Store the object ID durably before changing the private branch. A kill
    # after the compare-and-swap can then be distinguished from a foreign commit.
    tree = _git(workspace, "write-tree").stdout.decode().strip()
    commit = _git(
        workspace, "-c", "user.name=Do Again Sandbox",
        "-c", "user.email=do-again@invalid.example",
        "commit-tree", tree, "-p", head, "-m", "Do Again isolated verified change " + request_id,
    ).stdout.decode().strip()
    progress.update(state="commit_prepared", sandbox_tree=tree, sandbox_commit=commit)
    atomic_json(journal, progress)
    _git(workspace, "update-ref", "HEAD", commit, head)
    progress["state"] = "completed"
    progress["completed_at_utc"] = utc_now().isoformat()
    atomic_json(journal, progress)
    return {
        "state": "advanced", "request_id": request_id,
        "sandbox_commit": commit, "original_repo_unchanged": True,
        "production_deployed": False, "automatic_merge": False,
    }

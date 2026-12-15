"""Opt-in, unprivileged Git-backed isolated patch worker.

This is an experimental one-project executor, NOT the legacy shell runner,
the privileged V1A controller, or an autonomous ChatGPT planning service.
Git's remote control branch supplies scoped patch manifests and receives
idempotent claims/receipts using the existing Agent journal.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import stat

from ..core.agent import Agent
from ..core.control import control_stat, read_journal
from ..core.schema import OperatorError, atomic_json, request_fingerprint
from .isolated_cycle import FIXED_TEST_SUITES, IMAGE_RE, TEST_COMMANDS, run_isolated_cycle


def _valid_report(report, command) -> bool:
    metrics = {"passed", "skipped", "expected_failures", "elapsed_ms", "output_bytes"}
    if (not isinstance(report, dict) or set(report) != metrics | {"suite", "output_sha256"}
            or not all(type(report[k]) is int and report[k] >= 0 for k in metrics)
            or not report["passed"] or not 0 < report["output_bytes"] <= 1_048_576
            or not isinstance(report["output_sha256"], str)
            or not re.fullmatch(r"[a-f0-9]{64}", report["output_sha256"])
            or not isinstance(command, list) or not all(isinstance(item, str) for item in command)
            or tuple(command) not in TEST_COMMANDS):
        return False
    expected = next((key for key, cmd in FIXED_TEST_SUITES.items() if tuple(command) == cmd), "python")
    return report["suite"] == expected


def _verified_patch(agent, receipt, manifest):
    result = receipt.get("result")
    execution = result.get("result") if isinstance(result, dict) else None
    patch = execution.get("isolated_patch") if isinstance(execution, dict) else None
    if (not isinstance(patch, dict) or not isinstance(manifest, dict)
            or result.get("operation") != "isolated_patch"
            or result.get("request_fingerprint") != receipt["request_fingerprint"]
            or patch.get("manifest_sha256") != request_fingerprint(manifest)
            or type(execution.get("returncode")) is not int or execution["returncode"] != 0
            or patch.get("state") != "verified_isolated_patch"
            or patch.get("tested_offline") is not True or patch.get("automatic_merge") is not False
            or patch.get("production_deployed") is not False
            or not manifest.get("expected_head") or patch.get("source_head") != manifest["expected_head"]
            or patch.get("image_sha256") != agent.executor.image.rsplit(":", 1)[-1]
            or not _valid_report(patch.get("test_report"), manifest.get("test_command"))):
        raise OperatorError("success receipt lacks required isolated test attestation")
    changes = manifest.get("changes")
    if (not isinstance(changes, list) or not 1 <= len(changes) <= 10
            or not all(isinstance(item, dict) and isinstance(item.get("path"), str) for item in changes)
            or patch.get("files") != sorted(item["path"] for item in changes)):
        raise OperatorError("tested files differ from the authorized changes")
    name = patch.get("patch_file")
    digest = patch.get("patch_sha256")
    if (not isinstance(name, str) or not re.fullmatch(r"[a-f0-9]{24}[.]patch", name)
            or not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest)):
        raise OperatorError("success receipt references an invalid patch identity")
    path = agent.state_dir / "isolated-patches" / name
    if path.parent.is_symlink() or path.is_symlink() or not path.is_file():
        raise OperatorError("tested isolated patch is not available locally")
    with path.open("rb") as stream:
        data = stream.read(800_001)
    if (not 0 < len(data) <= 800000 or hashlib.sha256(data).hexdigest() != digest
            or name != digest[:24] + ".patch"):
        raise OperatorError("tested isolated patch digest mismatch")
    local = read_journal(path.with_suffix(".receipt.json"), "local isolated patch receipt")
    if request_fingerprint(local) != request_fingerprint(patch):
        raise OperatorError("isolated Git receipt differs from the local offline test result")


def _load_verified_receipt(agent, request_id: str, *, refresh: bool = True) -> dict | None:
    if not isinstance(request_id, str) or not re.fullmatch(r"isolated-[a-f0-9]{24}", request_id):
        raise OperatorError("invalid isolated receipt identity")
    if refresh:
        agent.sync()
    request_file = agent.requests_dir / (request_id + ".json")
    request = agent._isolated_record(request_file)
    if request.get("request_id") != request_id or request.get("operation") != "isolated_patch":
        raise OperatorError("control-branch request identity does not match")
    receipt = agent.receipt_payload(request_id)
    if receipt is None:
        return None
    if (not isinstance(receipt, dict) or receipt.get("request_id") != request_id
            or receipt.get("operation") != "isolated_patch"
            or receipt.get("request_fingerprint") != request_fingerprint(request)
            or receipt.get("state") not in ("succeeded", "failed", "blocked", "blocked_ambiguous_replay",
                                            "cancelled", "error")):
        raise OperatorError("Git receipt does not match the original isolated request")
    ledger = agent.state_dir / "ledger" / (request_id + ".json")
    if control_stat(agent.state_dir, ledger) is not None and agent.matching_receipt_ledger(request, receipt) is None:
        raise OperatorError("isolated receipt differs from its local execution ledger")
    if receipt["state"] == "succeeded":
        args = request.get("args")
        _verified_patch(agent, receipt, args.get("manifest") if isinstance(args, dict) else None)
    return receipt


class IsolatedPatchExecutor:
    """Never execute a caller-selected shell command or touch the live checkout."""

    def __init__(self, *, repo: Path, image: str, state_dir: Path):
        self.repo = Path(repo).resolve()
        self.state_dir = Path(state_dir).resolve()
        if not isinstance(image, str) or not IMAGE_RE.fullmatch(image):
            raise OperatorError("isolated worker requires immutable container image digest")
        self.image = image

    def execute(self, request: dict) -> dict:
        if (not isinstance(request, dict)
                or request.get("operation") != "isolated_patch"
                or not isinstance(request.get("args"), dict)
                or set(request["args"]) != {"manifest"}):
            raise OperatorError("isolated worker permits only an inline isolated_patch manifest")
        if request.get("expected") not in (None, {}):
            raise OperatorError("isolated patch uses the manifest's exact source HEAD fence")
        manifest = request["args"]["manifest"]
        if (not isinstance(manifest, dict)
                or len(json.dumps(manifest, separators=(",", ":")).encode()) > 500_000):
            raise OperatorError("isolated patch manifest is missing or oversized")
        receipt = run_isolated_cycle(
            self.repo, manifest, image=self.image,
            output_dir=self.state_dir / "isolated-patches",
        )
        return {
            "operation": "isolated_patch",
            "request_fingerprint": request_fingerprint(request),
            "result": {"returncode": 0, "isolated_patch": receipt},
        }


def _worker_paths(repo: Path, control_worktree: Path, state_dir: Path, branch: str,
                  remote: str = "origin", *, initialize: bool = False) -> tuple[Path, Path, Path, Path]:
    inputs = [Path(repo), Path(control_worktree), Path(state_dir)]
    # Resolve only AFTER checking the provided final path component. A
    # caller-selected alias must not redirect private worker state.
    if any(item.is_symlink() for item in inputs):
        raise OperatorError("isolated worker paths must not be symlink aliases")
    repo, control_worktree, state_dir = tuple(item.resolve() for item in inputs)
    if os.name != "posix" and os.name != "nt":
        raise OperatorError("unsupported isolated-worker platform")
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        raise OperatorError("isolated worker must not run as administrator/root")
    if (not repo.is_dir() or not (repo / ".git").exists()
            or not control_worktree.is_dir()
            or not (control_worktree / ".git").exists()
            or repo == control_worktree or state_dir == repo or repo in state_dir.parents
            or state_dir == control_worktree or control_worktree in state_dir.parents):
        raise OperatorError("isolated worker requires distinct source, control and private state")
    if (not isinstance(branch, str)
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]{2,80}", branch)
            or branch in {"main", "master", "operator-control"}
            or branch.startswith("refs/")
            or ".." in branch):
        raise OperatorError("worker requires a dedicated non-production control branch")
    if remote != "origin":
        raise OperatorError("experimental worker only accepts origin remote")
    if initialize:
        state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    info = state_dir.stat()
    if hasattr(os, "getuid") and (info.st_uid != os.getuid() or info.st_mode & 0o077):
        raise OperatorError("worker state must be private to the current user")
    policy_file = state_dir / "isolated-policy.json"
    policy = {
        "schema_version": 1,
        "allowed_operations": ["isolated_patch"],
        "max_request_ttl_seconds": 3600,
        "max_future_skew_seconds": 300,
        "poll_seconds": 5,
        "request_lock_stale_seconds": 7200,
        "remote_claims": True,
    }
    if not initialize or policy_file.exists() or policy_file.is_symlink():
        if request_fingerprint(read_journal(policy_file, "isolated policy")) != request_fingerprint(policy):
            raise OperatorError("existing isolated-worker policy differs; no overwrite")
    else:
        atomic_json(policy_file, policy)
        os.chmod(policy_file, stat.S_IRUSR | stat.S_IWUSR)
    return repo, control_worktree, state_dir, policy_file


def create_isolated_worker(*, repo: Path, control_worktree: Path, state_dir: Path,
                           branch: str, image: str, remote: str = "origin") -> Agent:
    """Build patch-only Agent without the disabled unrestricted runtime path.

    Requires an already configured isolated control worktree, deliberately
    separate from the legacy operator-control branch. No daemon installation,
    root permissions, browser session, or initial remote branch creation.
    """
    repo, control_worktree, state_dir, policy_file = _worker_paths(
        repo, control_worktree, state_dir, branch, remote, initialize=True)
    return Agent(
        repo=repo, control_worktree=control_worktree, branch=branch,
        remote=remote, policy_path=policy_file, state_dir=state_dir,
        executor=IsolatedPatchExecutor(repo=repo, image=image, state_dir=state_dir),
    )

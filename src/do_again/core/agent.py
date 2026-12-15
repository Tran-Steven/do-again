from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import signal
import shutil
import socket
import stat
import subprocess
import sys
import threading
import time
import traceback
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from ..platforms.process import pid_alive
from .broker_executor import BrokerExecutor
from .control import (
    CONTROL_RECORD_BYTES, LEDGER_RECORD_BYTES, cancellation_status, clean_control_head, control_git,
    control_records_at, control_stat, decode_record, file_stamp, push_control, read_journal, read_record_bytes,
    single_path_commit,
)
from .persistence import replace_bytes
from .progress import receipt_status
from .schema import (
    OperatorError,
    REQUEST_ID_RE,
    atomic_json,
    read_json,
    parse_utc,
    request_fingerprint,
    utc_now,
    validate_request,
)


_INVALID_REQUEST_ID = "request_id is missing or does not match the request filename"


def _ledger_bytes(value: dict) -> bytes:
    """Preflight the exact on-disk journal encoding before a write or callback."""
    try:
        text = json.dumps(value, indent=2, sort_keys=True, ensure_ascii=False, allow_nan=False) + "\n"
        raw = text.replace("\n", os.linesep).encode("utf-8")
    except (ValueError, TypeError, RecursionError) as exc:
        raise OperatorError("invalid execution ledger") from exc
    if len(raw) > LEDGER_RECORD_BYTES:
        raise OperatorError("execution ledger would exceed its byte limit")
    return raw


class Agent:
    def __init__(
        self,
        *,
        repo: Path,
        control_worktree: Path,
        branch: str,
        policy_path: Path,
        state_dir: Path,
        remote: str = "origin",
        receipt_callback: Callable[[dict[str, Any]], None] | None = None,
        executor: Any | None = None,
    ):
        self.repo = repo.resolve()
        self.control_worktree = control_worktree.resolve()
        self.branch = branch
        self.remote = remote
        self._sync_lock = threading.Lock()
        self._synced_head: str | None = None
        self._request_times: dict[Path, tuple[tuple, datetime]] = {}
        self.receipt_callback = receipt_callback
        self.policy_path = policy_path.resolve()
        self.state_dir = state_dir.resolve()
        self.policy = read_json(self.policy_path)
        self.executor = executor if executor is not None else BrokerExecutor(
            repo=self.repo,
            policy_path=self.policy_path,
            state_dir=self.state_dir,
        )
        requests = Path("automation/do_again/requests")
        self.requests_dir = self.control_worktree / requests
        self._configured_requests = control_worktree.absolute() / requests
        self.receipts_dir = (
            self.control_worktree / "automation/do_again/receipts"
        )
        self.invalid_dir = self.control_worktree / "automation/do_again/invalid"
        self.conflicts_dir = self.control_worktree / "automation/do_again/conflicts"
        self.claims_dir = self.control_worktree / "automation/do_again/claims"
        self.cancellations_dir = self.control_worktree / "automation/do_again/cancellations"
        self.ledger_dir = self.state_dir / "ledger"
        self.locks_dir = self.state_dir / "locks"
        self.stop_requested = False
        self.started = utc_now()
        self.instance_id = f"{socket.gethostname()}:{os.getpid()}:{int(self.started.timestamp())}:{uuid.uuid4().hex[:12]}"
        self.poll_seconds = max(1.0, float(self.policy.get("poll_seconds", 3)))

    def git(self, *args: str, timeout: float = 60) -> subprocess.CompletedProcess[str]:
        return control_git(self.control_worktree, *args, text=True, timeout=timeout)

    def _recover_stale_index_lock(self, error: str) -> bool:
        """Repair only a demonstrably orphaned Git worktree lock.

        Git's 'index.lock' error can persist after a killed/restarted process,
        permanently blocking Do Again while its liveness monitor keeps retrying.
        If ownership cannot be established, fail closed.
        """
        if not all(part in error.lower() for part in ("index.lock", "file exists")):
            return False
        lsof = shutil.which("lsof")
        if sys.platform not in {"darwin", "linux"} or not lsof:
            return False

        def identity(info):
            return (info.st_dev, info.st_ino, info.st_uid, info.st_mode, info.st_nlink,
                    info.st_size, info.st_mtime_ns, info.st_ctime_ns)

        def idle(lock):
            opened = subprocess.run(
                [lsof, "-n", "-P", "-Fp", "--", str(lock)],
                capture_output=True, text=True, timeout=8,
            )
            if opened.returncode != 1 or opened.stdout or opened.stderr:
                return False
            processes = subprocess.run(
                ["ps", "-axo", "pid=,comm="],
                capture_output=True, text=True, timeout=8,
            )
            if processes.returncode or processes.stderr:
                return False
            own_pid = str(os.getpid())
            present = False
            for line in processes.stdout.splitlines():
                fields = line.split(None, 1)
                if len(fields) != 2 or not fields[0].isdecimal():
                    return False
                if fields[0] == own_pid:
                    present = True
                binary = Path(fields[1].strip()).name
                if binary == "git" or binary.startswith("git-"):
                    return False
            return present

        try:
            location = self.git("rev-parse", "--git-path", "index.lock", timeout=8)
            git_dir = self.git("rev-parse", "--absolute-git-dir", timeout=8)
            if any(p.returncode or p.stderr or len(p.stdout.splitlines()) != 1 for p in (location, git_dir)):
                return False
            lock = self.control_worktree / location.stdout.rstrip("\n")
            parent = Path(git_dir.stdout.rstrip("\n"))
            if (lock != parent / "index.lock" or str(lock) not in error or parent.resolve(strict=True) != parent
                    or (self.control_worktree / ".git").is_symlink()):
                return False
            fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                directory = os.fstat(fd)
                before = os.lstat(lock.name, dir_fd=fd)
                if (directory.st_uid != os.geteuid() or not stat.S_ISREG(before.st_mode)
                        or before.st_uid != os.geteuid() or before.st_nlink != 1
                        or before.st_size != 0 or time.time() - before.st_mtime < 600 or not idle(lock)):
                    return False
                if (parent.resolve(strict=True) != parent or identity(directory) != identity(parent.lstat())
                        or identity(before) != identity(os.lstat(lock.name, dir_fd=fd))):
                    return False
                os.unlink(lock.name, dir_fd=fd)
            finally:
                os.close(fd)
        except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired):
            return False
        atomic_json(self.state_dir / "stale_git_lock_recovery.json", {
            "schema_version": 1,
            "state": "recovered",
            "kind": "orphaned_control_index_lock",
            "at_utc": utc_now().isoformat(),
            "control_worktree": str(self.control_worktree),
        })
        return True

    def require_git(self, *args: str, timeout: float = 60) -> str:
        proc = self.git(*args, timeout=timeout)
        if proc.returncode != 0:
            if self._recover_stale_index_lock(proc.stderr or proc.stdout):
                # Exactly one retry. Never retry a Git command following an
                # ambiguous timeout or if the prior attempt may have committed.
                proc = self.git(*args, timeout=timeout)
            if proc.returncode != 0:
                raise OperatorError(
                    f"git {' '.join(args)} failed rc={proc.returncode}: "
                    f"{(proc.stderr or proc.stdout).strip()}"
                )
        return proc.stdout

    def sync(self) -> str | None:
        """Explicit ordinary sync can publish a clean local fast-forward. Polling is separate."""
        return self._sync_control(fast_forward_only=self._isolated())

    def _require_clean_head(self, expected: str) -> None:
        clean_control_head(self.control_worktree, self.branch, expected)

    def _fast_forward(self, base: str, target: str) -> str:
        if self.git("merge-base", "--is-ancestor", base, target).returncode:
            raise OperatorError("control contains local-only commits; reconcile before publishing")
        self._require_clean_head(base)
        self.require_git("merge", "--ff-only", "--no-edit", "--no-autostash", "--no-overwrite-ignore", target)
        self._require_clean_head(target)
        return target

    def _remote_tip(self) -> str:
        remote_ref = f"refs/heads/{self.branch}"
        remote = self.require_git("ls-remote", "--heads", self.remote, remote_ref)
        head, _, ref = remote.strip().partition("\t")
        if ref != remote_ref or not re.fullmatch(r"[a-f0-9]{40}(?:[a-f0-9]{24})?", head):
            raise OperatorError(f"control branch {self.branch!r} is missing from remote {self.remote!r}")
        return head

    def _prior_receipt_commit(self, local: str, remote: str) -> tuple[Path, bytes] | None:
        """Recognize the previous publisher's one pending terminal receipt, never arbitrary local work."""
        if self.require_git("rev-list", "--parents", "-1", local).split() != [local, remote]:
            return None
        message = self.require_git("show", "-s", "--format=%B", local).rstrip("\n")
        match = re.fullmatch(r"Do Again receipt ([A-Za-z0-9._-]{8,160}): ([a-z_]+)", message)
        if not match:
            return None
        rid, state = match.groups()
        relative = self.receipt_relative(rid)
        paths = self.require_git("diff", "--no-renames", "--ignore-submodules=none", "--name-status",
                                 remote, local).splitlines()
        if paths != ["A\t" + relative.as_posix()]:
            return None
        request, receipt = self._receipt_pair(local, rid)
        ledger = self.matching_receipt_ledger(request, receipt)
        if (receipt["state"] != state or ledger is None
                or "receipt_notification" in ledger and not self._pending_notification(ledger)):
            return None
        blob = control_git(self.control_worktree, "cat-file", "blob", f"{local}:{relative.as_posix()}")
        return None if blob.returncode else (relative, blob.stdout)

    def synced_control_head(self) -> str | None:
        """Wait briefly for an overlapping poll rather than trusting an older success."""
        if not self._sync_lock.acquire(timeout=3):
            return None
        try:
            return self._synced_head
        finally:
            self._sync_lock.release()

    def _sync_control(self, *, fast_forward_only: bool, recover_receipt: bool = False) -> str | None:
        with self._sync_lock:
            self._synced_head = None
            self._synced_head = self._synchronize(fast_forward_only, recover_receipt)
            return self._synced_head if fast_forward_only else None

    def _synchronize(self, fast_forward_only: bool, recover_receipt: bool) -> str:
        local_head = self.require_git("rev-parse", "HEAD").strip()
        remote = self._remote_tip()
        if local_head != remote:
            self.require_git("fetch", "--quiet", "--no-tags", self.remote, f"refs/heads/{self.branch}")
            if self.require_git("rev-parse", "FETCH_HEAD").strip() != remote:
                raise OperatorError("control changed during synchronization")
            if ((not fast_forward_only or recover_receipt)
                    and self.git("merge-base", "--is-ancestor", remote, local_head).returncode == 0):
                record = self._prior_receipt_commit(local_head, remote) if fast_forward_only else None
                if fast_forward_only and record is None:
                    raise OperatorError("control contains local-only commits; reconcile before publishing")
                self._require_clean_head(local_head)
                if self.require_git("branch", "--show-current").strip() != self.branch:
                    raise OperatorError("cannot publish detached local control work")
                push_control(self.control_worktree, self.remote, self.branch, remote, local_head,
                             record=record, git=self.git, timeout=90)
                if self._remote_tip() != local_head:
                    raise OperatorError("publication is uncertain; inspect the remote control branch")
            else:
                return self._fast_forward(local_head, remote)
        self._require_clean_head(local_head)
        return local_head

    def publish_json(self, relative: Path, value: dict[str, Any], message: str) -> None:
        self._publish_pinned(self._pinned_head(), relative, value, message)

    def status_payload(self, state: str, **extra: Any) -> dict[str, Any]:
        return {
            "schema_version": 1,
            "state": state,
            "instance_id": self.instance_id,
            "host": socket.gethostname(),
            "pid": os.getpid(),
            "started_at_utc": self.started.astimezone(timezone.utc).isoformat(),
            "updated_at_utc": utc_now().isoformat(),
            "control_branch": self.branch,
            "remote": self.remote,
            "repo": str(self.repo),
            "control_worktree": str(self.control_worktree),
            **extra,
        }

    def publish_status(self, state: str, **extra: Any) -> None:
        self.publish_json(
            Path("automation/do_again/agent_status.json"),
            self.status_payload(state, **extra),
            f"Do Again {state}",
        )

    def ledger_path(self, request_id: str) -> Path:
        return self.ledger_dir / f"{request_id}.json"

    def receipt_relative(self, request_id: str) -> Path:
        return Path(f"automation/do_again/receipts/{request_id}.json")

    def _isolated(self) -> bool:
        return self.policy.get("allowed_operations") == ["isolated_patch"]

    def _control_stat(self, path: Path) -> os.stat_result | None:
        return control_stat(self.control_worktree, path)

    def _control_bytes(self, path: Path) -> bytes | None:
        before = self._control_stat(path)
        if before is None:
            return None
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or before.st_size > CONTROL_RECORD_BYTES:
            raise OperatorError("unsafe or oversized control evidence")
        try:
            data = read_record_bytes(path)
        except OSError:
            raise OperatorError("unreadable control evidence") from None
        after = self._control_stat(path)
        if (after is None or not os.path.samestat(before, after) or after.st_nlink != 1
                or before.st_mtime_ns != after.st_mtime_ns or before.st_ctime_ns != after.st_ctime_ns
                or len(data) != before.st_size or after.st_size != before.st_size):
            raise OperatorError("changed control evidence")
        return data

    def _control_record(self, path: Path) -> dict | None:
        data = self._control_bytes(path)
        if data is None:
            return None
        try:
            return decode_record(data)
        except (OperatorError, ValueError, RecursionError):
            raise OperatorError("malformed control evidence") from None

    def _request_bytes(self, path: Path) -> bytes:
        if path.parent != self.requests_dir or path.suffix != ".json":
            raise OperatorError("unexpected request path")
        data = self._control_bytes(path)
        if data is None:
            raise OperatorError("missing control request")
        return data

    def _isolated_record(self, path: Path) -> dict | None:
        if (path.parent not in {self.requests_dir, self.receipts_dir, self.claims_dir}
                or path.suffix != ".json" or not REQUEST_ID_RE.fullmatch(path.stem)):
            raise OperatorError("invalid isolated control identity")
        value = self._control_record(path)
        if value is None:
            if path.parent == self.requests_dir:
                raise OperatorError("missing isolated request")
            return None
        if (type(value.get("schema_version")) is not int
                or value["schema_version"] != 1 or value.get("request_id") != path.stem):
            raise OperatorError("invalid isolated control identity")
        if path.parent != self.claims_dir and value.get("operation") != "isolated_patch":
            raise OperatorError("invalid isolated operation")
        if path.parent == self.requests_dir:
            args = value.get("args")
            if not isinstance(args, dict) or set(args) != {"manifest"} or not isinstance(args["manifest"], dict):
                raise OperatorError("invalid isolated request")
            return value
        fingerprint = value.get("request_fingerprint")
        if not isinstance(fingerprint, str) or not re.fullmatch(r"[a-f0-9]{64}", fingerprint):
            raise OperatorError("invalid isolated evidence fingerprint")
        if path.parent == self.claims_dir:
            if (not isinstance(value.get("agent_instance_id"), str) or not value["agent_instance_id"]
                    or type(value.get("pid")) is not int or value["pid"] <= 0
                    or not isinstance(value.get("host"), str) or not value["host"]):
                raise OperatorError("invalid isolated claim")
            try:
                parse_utc(value.get("claimed_at_utc"))
            except (OperatorError, ValueError, OverflowError):
                raise OperatorError("invalid isolated claim timestamp") from None
        elif value.get("state") not in ("succeeded", "failed", "blocked", "error", "blocked_ambiguous_replay", "cancelled"):
            raise OperatorError("invalid isolated receipt")
        return value

    def _pinned_head(self) -> str:
        return self.sync() if self._isolated() else self._sync_control(fast_forward_only=True)

    def _records_at(self, head: str, rid: str, kinds=("requests", "receipts")) -> dict:
        return control_records_at(lambda *args: control_git(self.control_worktree, *args), head, rid, kinds)

    def _receipt_pair(self, head: str, rid: str, proposal: dict | None = None) -> tuple[dict, dict]:
        records = self._records_at(head, rid)
        request, saved = records.get("requests"), records.get("receipts")
        if proposal is not None and saved is not None and request_fingerprint(saved) != request_fingerprint(proposal):
            raise OperatorError("a different terminal receipt is already published")
        receipt = saved if saved is not None else proposal
        if (request is None or receipt is None or not receipt.get("request_fingerprint")
                or receipt.get("operation") != request.get("operation")
                or receipt_status(rid, request, receipt) == "conflict"):
            raise OperatorError("terminal receipt is missing or does not match its committed request")
        return request, receipt

    def _check_publication(self, base: str, relative: Path, value: dict) -> None:
        if isinstance(self.executor, BrokerExecutor) and (self.control_worktree / relative).parent == self.claims_dir:
            self.executor.check_authority()
        self._require_clean_head(base)

    def _observe_publication(self, base: str, commit: str, relative: Path) -> str:
        tip = self._remote_tip()
        if tip == commit:
            return self._fast_forward(base, commit)
        if tip == base:
            self._require_clean_head(base)
            return base
        return self._pinned_head()

    def _publish_pinned(self, base: str, relative: Path, value: dict, message: str) -> bool:
        target = self.control_worktree / relative
        existing = self._control_stat(target)
        immutable = target.parent in {self.requests_dir, self.receipts_dir, self.claims_dir}
        if self._isolated() and immutable and existing is not None:
            if request_fingerprint(self._isolated_record(target)) != request_fingerprint(value):
                raise OperatorError("isolated control evidence already exists with different contents")
        if target.parent == self.receipts_dir:
            self._receipt_pair(base, target.stem, value)
        elif target.parent == self.claims_dir:
            current = self._records_at(base, target.stem, ("requests", "receipts", "cancellations"))
            if request_fingerprint(current.get("requests")) != value["request_fingerprint"]:
                raise OperatorError("claim requires the exact committed request")
            if "receipts" in current or "cancellations" in current:
                return False
        raw = (json.dumps(value, indent=2, sort_keys=True, ensure_ascii=False, allow_nan=False) + "\n").encode()
        if immutable and len(raw) > CONTROL_RECORD_BYTES:
            raise OperatorError("control evidence is too large to verify")
        commit = single_path_commit(self.control_worktree, base, relative, raw, message, immutable=immutable)
        if commit == base:
            self._require_clean_head(base)
            return True

        self._check_publication(base, relative, value)
        if target.parent == self.claims_dir and not self._claimable(target.stem, value["request_fingerprint"]):
            return False
        push_control(self.control_worktree, self.remote, self.branch, base, commit,
                     record=(relative, raw), git=self.git, timeout=90)
        observed = self._observe_publication(base, commit, relative)
        if observed == commit:
            return True
        if target.parent == self.receipts_dir and observed != base:
            _, saved = self._receipt_pair(observed, target.stem)
            if request_fingerprint(saved) == request_fingerprint(value):
                return True
        if target.parent == self.claims_dir:
            if not self._claimable(target.stem, value["request_fingerprint"]):
                return False
            owner = self.claim_payload(target.stem)
            if (owner and owner.get("request_fingerprint") == value["request_fingerprint"]
                    and owner.get("agent_instance_id") != self.instance_id):
                return False
        raise OperatorError("publication is uncertain; inspect the remote control branch")

    def receipt_exists(self, request_id: str) -> bool:
        return self.receipt_payload(request_id) is not None

    def receipt_payload(self, request_id: str) -> dict[str, Any] | None:
        path = self.control_worktree / self.receipt_relative(request_id)
        return self._isolated_record(path) if self._isolated() else self._control_record(path)

    def claim_relative(self, request_id: str) -> Path:
        return Path(f"automation/do_again/claims/{request_id}.json")

    def claim_payload(self, request_id: str) -> dict[str, Any] | None:
        path = self.control_worktree / self.claim_relative(request_id)
        return self._isolated_record(path) if self._isolated() else self._control_record(path)

    def cancellation_relative(self, request_id: str) -> Path:
        return Path(f"automation/do_again/cancellations/{request_id}.json")

    def _cancellation_requested(self, request: dict) -> bool:
        status = cancellation_status(self.control_worktree, request["request_id"], request)
        if status not in ("absent", "requested"):
            raise OperatorError("invalid or conflicting cancellation evidence")
        return status == "requested"

    def _current_request(self, request_id: str, fingerprint: str) -> dict:
        path = self.requests_dir / f"{request_id}.json"
        current = self._isolated_record(path) if self._isolated() else self._control_record(path)
        if current is None:
            raise OperatorError("missing request before claim")
        if not isinstance(current, dict) or request_fingerprint(current) != fingerprint:
            raise OperatorError("request changed before claim")
        return current

    def _claimable(self, request_id: str, fingerprint: str) -> bool:
        current = self._current_request(request_id, fingerprint)
        return not self.receipt_exists(request_id) and not self._cancellation_requested(current)

    def _cancelled_receipt(self, request: dict, started_at: str) -> dict:
        return self.make_receipt(request=request, state="cancelled", started_at=started_at,
                                 error="cancelled before execution")

    def _can_confirm_cancellation(self, request_id: str, fingerprint: str) -> bool:
        self._pinned_head()
        current = self._current_request(request_id, fingerprint)
        if not self._cancellation_requested(current):
            raise OperatorError("cancellation changed before confirmation")
        if self._control_stat(self.control_worktree / self.receipt_relative(request_id)) is not None:
            return False
        if self._control_stat(self.control_worktree / self.claim_relative(request_id)) is None:
            return True
        owner = self.claim_payload(request_id)
        return bool(owner and owner.get("agent_instance_id") == self.instance_id
                    and owner.get("request_id") == request_id and owner.get("request_fingerprint") == fingerprint)

    def acquire_remote_claim(self, request: dict[str, Any]) -> bool:
        if isinstance(self.executor, BrokerExecutor):
            if self.executor.repo != self.repo:
                raise OperatorError("broker and agent repositories differ")
            self.executor.check_authority()
        request_id = str(request["request_id"])
        fingerprint = request_fingerprint(request)
        relative = self.claim_relative(request_id)

        base = self._pinned_head()
        if not self._claimable(request_id, fingerprint):
            return False
        existing = self.claim_payload(request_id)
        if existing is not None:
            existing_fingerprint = str(existing.get("request_fingerprint") or "")
            if existing_fingerprint != fingerprint:
                self.publish_conflict(
                    request=request,
                    reason="request_id conflicts with a durable remote claim",
                    existing_fingerprint=existing_fingerprint or None,
                    claim_base=base,
                )
                return False
            return existing.get("agent_instance_id") == self.instance_id

        payload = {
            "schema_version": 1,
            "request_id": request_id,
            "request_fingerprint": fingerprint,
            "agent_instance_id": self.instance_id,
            "host": socket.gethostname(),
            "pid": os.getpid(),
            "claimed_at_utc": utc_now().isoformat(),
        }
        if not self._publish_pinned(base, relative, payload, f"Do Again claim {request_id}"):
            return False
        return self._claimable(request_id, fingerprint) and self.claim_payload(request_id) == payload

    def conflict_relative(self, request_id: str, fingerprint: str) -> Path:
        return Path(
            f"automation/do_again/conflicts/{request_id}/{fingerprint[:16]}.json"
        )

    def publish_conflict(
        self,
        *,
        request: dict[str, Any],
        reason: str,
        existing_fingerprint: str | None,
        claim_base: str | None = None,
    ) -> bool:
        """Publish one conflict per distinct cause, not once per polling tick."""
        fingerprint = request_fingerprint(request)
        request_id = str(request.get("request_id") or "")
        relative = self.conflict_relative(request_id, fingerprint)
        old = self.control_worktree / relative

        def same_published_conflict() -> bool:
            existing = self._control_record(old)
            return (
                isinstance(existing, dict)
                and existing.get("request_fingerprint") == fingerprint
                and existing.get("existing_fingerprint") == existing_fingerprint
                and existing.get("reason") == reason
            )

        # The common case must be a local no-op: 100+ polling passes must
        # not perform repeated remote requests or generate Git commits.
        if same_published_conflict():
            return False
        # Fetch authoritative control state once when a conflict is first
        # encountered or its root fingerprint/reason changed.
        if claim_base is None:
            claim_base = self._pinned_head()
            if same_published_conflict():
                return False
        payload = {
            "schema_version": 1,
            "state": "blocked_request_id_reuse",
            "request_id": request_id,
            "request_fingerprint": fingerprint,
            "existing_fingerprint": existing_fingerprint,
            "reason": reason,
            "observed_at_utc": utc_now().isoformat(),
            "agent_instance_id": self.instance_id,
        }
        message = f"Do Again conflict {request_id}"
        self._publish_pinned(claim_base, relative, payload, message)
        atomic_json(
            self.state_dir / "stale_request_blocked.json",
            {
                "request_id": request_id,
                "request_fingerprint": fingerprint,
                "existing_fingerprint": existing_fingerprint,
                "reason": reason,
                "recorded_at_utc": payload["observed_at_utc"],
            },
        )
        return True

    def invalid_relative(self, path: Path) -> Path:
        if path.parent != self.requests_dir or path.suffix != ".json":
            raise OperatorError("unexpected request path")
        name = path.name
        if not REQUEST_ID_RE.fullmatch(path.stem):
            name = "invalid-" + hashlib.sha256(os.fsencode(name)).hexdigest() + ".json"
        return Path("automation/do_again/invalid") / (name + ".json")

    def publish_invalid_request(self, path: Path, error: Exception | str, *, observed: bytes | None = None) -> bool:
        relative = self.invalid_relative(path)
        data = self._control_bytes(path) if observed is None else observed
        if data is None:
            return False
        if len(data) > CONTROL_RECORD_BYTES:
            raise OperatorError("oversized control request")
        digest = hashlib.sha256(data).hexdigest()
        existing = self._control_record(self.control_worktree / relative)
        if existing is not None and existing.get("sha256") == digest:
            return False
        payload = {
            "schema_version": 1,
            "state": "invalid_request",
            "request_file": relative.stem,
            "sha256": digest,
            "size_bytes": len(data),
            "error": _INVALID_REQUEST_ID if error == _INVALID_REQUEST_ID else "request must be a valid JSON object",
            "observed_at_utc": utc_now().isoformat(),
            "agent_instance_id": self.instance_id,
        }
        self.publish_json(relative, payload, f"Do Again invalid request {relative.stem}")
        return True

    def request_lock_path(self, request_id: str) -> Path:
        return self.locks_dir / f"{request_id}.lock"

    @staticmethod
    def _pid_alive(pid: int) -> bool:
        return pid_alive(pid)

    def acquire_request_lock(self, request_id: str) -> bool:
        self.locks_dir.mkdir(parents=True, exist_ok=True)
        lock = self.request_lock_path(request_id)
        for _ in range(2):
            try:
                lock.mkdir()
            except FileExistsError:
                owner_path = lock / "owner.json"
                owner: dict[str, Any] | None = None
                try:
                    value = read_json(owner_path)
                    owner = value if isinstance(value, dict) else None
                except Exception:
                    owner = None

                stale = False
                if owner:
                    owner_host = str(owner.get("host") or "")
                    try:
                        owner_pid = int(owner.get("pid") or 0)
                    except (TypeError, ValueError):
                        owner_pid = 0
                    if owner_host == socket.gethostname():
                        stale = not self._pid_alive(owner_pid)
                    else:
                        try:
                            age = max(0.0, time.time() - lock.stat().st_mtime)
                        except OSError:
                            age = 0.0
                        stale = age > float(
                            self.policy.get("request_lock_stale_seconds", 7200)
                        )
                else:
                    try:
                        age = max(0.0, time.time() - lock.stat().st_mtime)
                    except OSError:
                        age = 0.0
                    stale = age > 30.0

                if not stale:
                    return False
                try:
                    owner_path.unlink()
                except FileNotFoundError:
                    pass
                try:
                    lock.rmdir()
                except OSError:
                    return False
                continue

            atomic_json(
                lock / "owner.json",
                {
                    "instance_id": self.instance_id,
                    "host": socket.gethostname(),
                    "pid": os.getpid(),
                    "request_id": request_id,
                    "acquired_at_utc": utc_now().isoformat(),
                },
            )
            return True
        return False

    def release_request_lock(self, request_id: str) -> None:
        lock = self.request_lock_path(request_id)
        try:
            (lock / "owner.json").unlink()
        except FileNotFoundError:
            pass
        try:
            lock.rmdir()
        except (FileNotFoundError, OSError):
            pass

    def local_ledger(self, request_id: str) -> dict[str, Any] | None:
        path = self.ledger_path(request_id)
        if control_stat(self.state_dir, path) is None:
            return None
        return read_journal(path, "execution ledger", limit=LEDGER_RECORD_BYTES)

    def write_ledger(self, request_id: str, value: dict[str, Any]) -> None:
        if (
            self.receipt_callback is not None
            and value.get("state") == "terminal"
            and isinstance(value.get("receipt"), dict)
            and "receipt_notification" not in value
        ):
            value = dict(value)
            value["receipt_notification"] = {
                "state": "pending",
                "request_fingerprint": value.get("request_fingerprint"),
            }
        replace_bytes(self.ledger_path(request_id), _ledger_bytes(value))

    def matching_receipt_ledger(
        self,
        request: dict[str, Any],
        receipt: dict[str, Any],
    ) -> dict[str, Any] | None:
        request_id = str(request.get("request_id") or "")
        try:
            ledger = self.local_ledger(request_id)
        except (OSError, json.JSONDecodeError):
            return None
        if (
            ledger is None
            or ledger.get("state") != "terminal"
            or receipt.get("request_id") != request_id
            or request_fingerprint(ledger.get("receipt")) != request_fingerprint(receipt)
            or not self._request_matches_fingerprint(
                request, str(ledger.get("request_fingerprint") or "")
            )
            or not self._request_matches_fingerprint(
                request, str(receipt.get("request_fingerprint") or "")
            )
        ):
            return None
        return ledger

    def recover_receipt_notification(
        self,
        request: dict[str, Any],
        receipt: dict[str, Any],
    ) -> None:
        if self.receipt_callback is None:
            return
        ledger = self.matching_receipt_ledger(request, receipt)
        if ledger is None:
            return
        if "receipt_notification" in ledger:
            if self._pending_notification(ledger):
                self.notify_receipt(receipt)
            return
        try:
            progress = read_json(self.state_dir / "operator_progress.json")
        except (OSError, json.JSONDecodeError):
            return
        continuation = request.get("continuation")
        if (
            not isinstance(progress, dict)
            or not isinstance(continuation, dict)
            or progress.get("request_id") != request.get("request_id")
            or not self._request_matches_fingerprint(
                request, str(progress.get("request_fingerprint") or "")
            )
            or progress.get("goal_id") != continuation.get("goal_id")
            or progress.get("goal_state") not in (
                "in_progress", "waiting_for_execution", "waiting_for_ci"
            )
            or not isinstance(progress.get("acknowledged_receipts", []), list)
            or request.get("request_id") in progress.get("acknowledged_receipts", [])
        ):
            return
        report_path = self.state_dir / "receipt_notification_recovery.json"
        report = {
            "schema_version": 1,
            "state": "blocked_legacy_delivery_unknown",
            "request_id": request.get("request_id"),
            "request_fingerprint": ledger.get("request_fingerprint"),
            "goal_id": progress.get("goal_id"),
            "reason": (
                "Published legacy receipt has no durable notification state; "
                "inspect the bound conversation before continuing the goal"
            ),
        }
        try:
            previous = read_json(report_path)
        except (OSError, json.JSONDecodeError):
            previous = {}
        if isinstance(previous, dict) and all(
            previous.get(key) == value for key, value in report.items()
        ):
            return
        atomic_json(report_path, {**report, "recorded_at_utc": utc_now().isoformat()})

    def record_operator_progress(
        self,
        request: dict[str, Any],
        *,
        request_id: str,
        fingerprint: str,
    ) -> None:
        continuation = request.get("continuation")
        if not isinstance(continuation, dict):
            return
        acknowledged = list(continuation.get("acknowledged_receipts", []))
        if acknowledged:
            head = self._pinned_head()
            current = self._records_at(head, request_id, ("requests",))
            if request_fingerprint(current.get("requests")) != fingerprint or request_fingerprint(request) != fingerprint:
                raise OperatorError("continuation differs from the published request")
            for rid in acknowledged:
                self._receipt_pair(head, rid)
            self._require_clean_head(head)
        atomic_json(
            self.state_dir / "operator_progress.json",
            {
                "schema_version": 1,
                "request_id": request_id,
                "request_fingerprint": fingerprint,
                "acknowledged_receipts": acknowledged,
                "goal_state": continuation.get("goal_state", "in_progress"),
                "goal_id": continuation.get("goal_id"),
                "summary": continuation.get("summary"),
                **({"review_notice": continuation["review_notice"]} if "review_notice" in continuation else {}),
                "recorded_at_utc": utc_now().isoformat(),
            },
        )

    @staticmethod
    def _request_matches_fingerprint(request: dict[str, Any], fingerprint: str) -> bool:
        if request_fingerprint(request) == fingerprint:
            return True
        legacy = dict(request)
        for field in ("args", "expected", "limits"):
            legacy.setdefault(field, {})
        return request_fingerprint(legacy) == fingerprint

    def make_receipt(
        self,
        *,
        request: dict[str, Any],
        state: str,
        started_at: str,
        result: dict[str, Any] | None = None,
        error: str | None = None,
        traceback_text: str | None = None,
    ) -> dict[str, Any]:
        payload = {
            "schema_version": 1,
            "request_id": request.get("request_id"),
            "request_fingerprint": request_fingerprint(request),
            "operation": request.get("operation"),
            "state": state,
            "started_at_utc": started_at,
            "finished_at_utc": utc_now().isoformat(),
            "agent_instance_id": self.instance_id,
            "host": socket.gethostname(),
            "result": result,
            "error": error,
            "traceback": traceback_text,
        }
        continuation = request.get("continuation")
        if isinstance(continuation, dict):
            payload["operator_progress"] = continuation
        return payload

    def result_succeeded(self, payload: dict[str, Any]) -> bool:
        result = payload.get("result")
        if payload.get("operation") == "git_publication_reconcile":
            return (isinstance(result, dict)
                    and result.get("state") == "succeeded"
                    and result.get("returncode") == 0
                    and result.get("reconciled_read_only") is True)
        if not isinstance(result, dict):
            return True
        if "returncode" in result:
            return result.get("returncode") == 0 and not result.get("timed_out")
        if "retarget" in result:
            retarget = result.get("retarget")
            build = result.get("build")
            return (
                isinstance(build, dict)
                and build.get("returncode") == 0
                and isinstance(retarget, dict)
                and retarget.get("returncode") == 0
            )
        return True

    def publish_receipt(self, receipt: dict[str, Any]) -> None:
        request_id = str(receipt["request_id"])
        self.publish_json(
            self.receipt_relative(request_id),
            receipt,
            f"Do Again receipt {request_id}: {receipt['state']}",
        )

    @staticmethod
    def _pending_notification(ledger: dict) -> bool:
        return ledger.get("receipt_notification") == {
            "state": "pending", "request_fingerprint": ledger.get("request_fingerprint")
        }

    def notify_receipt(self, receipt: dict[str, Any]) -> None:
        if self.receipt_callback is None:
            return
        request_id = str(receipt.get("request_id") or "")
        ledger = self.local_ledger(request_id)
        if (
            ledger is None
            or ledger.get("state") != "terminal"
            or request_fingerprint(ledger.get("receipt")) != request_fingerprint(receipt)
        ):
            return
        if not self._pending_notification(ledger):
            return
        request, saved = self._receipt_pair(self._pinned_head(), request_id)
        if (request_fingerprint(saved) != request_fingerprint(receipt)
                or self.matching_receipt_ledger(request, saved) != ledger):
            raise OperatorError("notification requires the original published receipt")
        notification = dict(ledger["receipt_notification"], state="accepted",
                            accepted_at_utc=utc_now().isoformat(timespec="microseconds"))
        accepted = dict(ledger, receipt_notification=notification)
        _ledger_bytes(accepted)
        try:
            self.receipt_callback(receipt)
            notification["accepted_at_utc"] = utc_now().isoformat()
            self.write_ledger(request_id, accepted)
        except Exception as exc:
            atomic_json(
                self.state_dir / "receipt_callback_error.json",
                {
                    "request_id": receipt.get("request_id"),
                    "error": f"{type(exc).__name__}: {exc}",
                    "recorded_at_utc": utc_now().isoformat(),
                },
            )

    def schedule_self_restart(self) -> None:
        label = str(
            self.policy.get("agent_launchd_label", "io.github.tran-steven.do-again")
        ).strip()
        prefixes = tuple(str(value) for value in self.policy.get("launchctl_label_prefixes", []))
        if not prefixes or not label.startswith(prefixes):
            raise OperatorError("agent launchd label is not approved")
        target = f"gui/{os.getuid()}/{label}"
        subprocess.Popen(
            ["/bin/launchctl", "kickstart", "-k", target],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
        )

    def process_path(self, path: Path, *, expected_fingerprint: str | None = None) -> bool:
        if path.parent != self.requests_dir and path.absolute().parent == self._configured_requests:
            path = self.requests_dir / path.name
        if self._isolated():
            if path.parent != self.requests_dir:
                raise OperatorError("unexpected isolated request path")
            raw = self._isolated_record(path)
            fingerprint = request_fingerprint(raw)
        else:
            observed = self._request_bytes(path)
            try:
                raw = decode_record(observed)
                fingerprint = request_fingerprint(raw)
            except (ValueError, RecursionError, OperatorError):
                if expected_fingerprint is not None:
                    raise OperatorError("scoped request is unreadable") from None
                return self.publish_invalid_request(path, "malformed request", observed=observed)
            if not REQUEST_ID_RE.fullmatch(path.stem) or raw.get("request_id") != path.stem:
                if expected_fingerprint is not None:
                    raise OperatorError("scoped request identity mismatch")
                return self.publish_invalid_request(path, _INVALID_REQUEST_ID, observed=observed)
        if expected_fingerprint is not None and fingerprint != expected_fingerprint:
            raise OperatorError("scoped request fingerprint mismatch")
        request_id = raw["request_id"]
        existing_receipt = self.receipt_payload(request_id)
        if existing_receipt is not None:
            existing_fingerprint = str(
                existing_receipt.get("request_fingerprint") or ""
            )
            if self._request_matches_fingerprint(raw, existing_fingerprint):
                self.recover_receipt_notification(raw, existing_receipt)
                return False
            return self.publish_conflict(
                request=raw,
                reason="request_id already has a receipt for different request content",
                existing_fingerprint=existing_fingerprint or None,
            )

        if not self.acquire_request_lock(request_id):
            return False

        try:
            existing_receipt = self.receipt_payload(request_id)
            if existing_receipt is not None:
                existing_fingerprint = str(
                    existing_receipt.get("request_fingerprint") or ""
                )
                if self._request_matches_fingerprint(raw, existing_fingerprint):
                    self.recover_receipt_notification(raw, existing_receipt)
                    return False
                return self.publish_conflict(
                    request=raw,
                    reason="request_id already has a receipt for different request content",
                    existing_fingerprint=existing_fingerprint or None,
                )

            ledger = self.local_ledger(request_id)
            if ledger is not None:
                ledger_fingerprint = str(
                    ledger.get("request_fingerprint") or ""
                )
                if ledger_fingerprint and not self._request_matches_fingerprint(raw, ledger_fingerprint):
                    return self.publish_conflict(
                        request=raw,
                        reason="request_id conflicts with durable local ledger content",
                        existing_fingerprint=ledger_fingerprint,
                    )

                ledger_state = ledger.get("state")
                stored_receipt = ledger.get("receipt")
                if ledger_state == "terminal" and isinstance(stored_receipt, dict):
                    matched = self.matching_receipt_ledger(raw, stored_receipt)
                    if matched is None:
                        return self.publish_conflict(
                            request=raw,
                            reason="request_id conflicts with stored terminal receipt content",
                            existing_fingerprint=str(stored_receipt.get("request_fingerprint") or "") or None,
                        )
                    if matched != ledger or "receipt_notification" in ledger and not self._pending_notification(ledger):
                        raise OperatorError("missing published receipt requires reconciliation")
                    if self.receipt_callback is not None and "receipt_notification" not in ledger:
                        self.write_ledger(request_id, ledger)
                    self.publish_receipt(stored_receipt)
                    self.notify_receipt(stored_receipt)
                    return True
                if ledger_state == "started":
                    started_at = str(
                        ledger.get("started_at_utc") or utc_now().isoformat()
                    )
                    receipt = self.make_receipt(
                        request=raw,
                        state="blocked_ambiguous_replay",
                        started_at=started_at,
                        error=(
                            "A prior agent instance began this request but did not "
                            "durably record its completion. Refusing automatic replay."
                        ),
                    )
                    self.write_ledger(
                        request_id,
                        {
                            "state": "terminal",
                            "request_fingerprint": fingerprint,
                            "receipt": receipt,
                        },
                    )
                    self.publish_receipt(receipt)
                    self.notify_receipt(receipt)
                    return True
                raise OperatorError("unrecognized execution ledger requires reconciliation")

            claimed = not self._cancellation_requested(raw) and self.acquire_remote_claim(raw)
            if self._cancellation_requested(raw):
                if not self._can_confirm_cancellation(request_id, fingerprint):
                    return False
                receipt = self._cancelled_receipt(raw, utc_now().isoformat())
                self.write_ledger(
                    request_id,
                    {
                        "state": "terminal",
                        "request_fingerprint": fingerprint,
                        "receipt": receipt,
                    },
                )
                self.publish_receipt(receipt)
                self.notify_receipt(receipt)
                return True

            if not claimed:
                return False

            started_at = utc_now().isoformat()
            try:
                validate_request(
                    raw,
                    max_ttl_seconds=int(self.policy.get("max_request_ttl_seconds", 3600)),
                    max_future_skew_seconds=int(self.policy.get("max_future_skew_seconds", 300)),
                )
                self.record_operator_progress(
                    raw,
                    request_id=request_id,
                    fingerprint=fingerprint,
                )
                self.write_ledger(
                    request_id,
                    {
                        "state": "started",
                        "request_fingerprint": fingerprint,
                        "started_at_utc": started_at,
                        "agent_instance_id": self.instance_id,
                    },
                )
                if self._cancellation_requested(raw):
                    receipt = self._cancelled_receipt(raw, started_at)
                else:
                    payload = self.executor.execute(raw)
                    receipt_state = "succeeded" if self.result_succeeded(payload) else "failed"
                    receipt = self.make_receipt(
                        request=raw,
                        state=receipt_state,
                        started_at=started_at,
                        result=payload,
                    )
            except OperatorError as exc:
                receipt = self.make_receipt(
                    request=raw,
                    state="blocked",
                    started_at=started_at,
                    error=f"{type(exc).__name__}: {exc}",
                )
            except Exception as exc:
                receipt = self.make_receipt(
                    request=raw,
                    state="error",
                    started_at=started_at,
                    error=f"{type(exc).__name__}: {exc}",
                    traceback_text=traceback.format_exc()[-12000:],
                )

            self.write_ledger(
                request_id,
                {
                    "state": "terminal",
                    "request_fingerprint": fingerprint,
                    "receipt": receipt,
                },
            )
            self.publish_receipt(receipt)
            self.notify_receipt(receipt)
            try:
                self.publish_status(
                    "ready",
                    last_request_id=request_id,
                    last_request_state=receipt["state"],
                )
            except Exception:
                pass
            payload_result = receipt.get("result")
            if (
                receipt.get("state") == "succeeded"
                and isinstance(payload_result, dict)
                and isinstance(payload_result.get("result"), dict)
                and payload_result["result"].get("restart_after_receipt") is True
            ):
                self.schedule_self_restart()
            return True
        finally:
            self.release_request_lock(request_id)

    def request_paths(self) -> list[Path]:
        """Reuse only sort times. Execution always reopens the request and validates its identity."""
        directories = (self.requests_dir, self.receipts_dir, self.invalid_dir,
                       self.conflicts_dir, self.claims_dir, self.cancellations_dir)
        for directory in directories:
            info = self._control_stat(directory)
            if info is not None and not stat.S_ISDIR(info.st_mode):
                raise OperatorError("invalid control directory")
        for directory in directories:
            directory.mkdir(parents=True, exist_ok=True)
        values = []
        isolated = self._isolated()
        head = None if isolated else self.synced_control_head()
        times = {}
        far_future = datetime.max.replace(tzinfo=timezone.utc)
        for path in self.requests_dir.glob("*.json"):
            info = self._control_stat(path) if head else None
            key = None
            if info is not None and stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                key = (head, file_stamp(info))
                cached = self._request_times.get(path)
                if cached and cached[0] == key:
                    times[path] = cached
                    values.append((cached[1], path.name, path))
                    continue
            data = None if isolated else self._request_bytes(path)
            try:
                value = self._isolated_record(path) if isolated else decode_record(data)
                issued_raw = value.get("issued_at_utc")
                issued = parse_utc(issued_raw) if issued_raw else far_future
            except (OperatorError, ValueError, RecursionError, OverflowError):
                if isolated:
                    raise OperatorError("unreadable isolated request") from None
                issued = far_future
            if key is not None:
                times[path] = (key, issued)
            values.append((issued, path.name, path))
        self._request_times = times
        values.sort()
        return [path for _, _, path in values]

    def run(self, once: bool = False, *, only_request: tuple[str, str] | None = None) -> int:
        if only_request is not None and (
            not once or not REQUEST_ID_RE.fullmatch(only_request[0]) or not only_request[1]
        ):
            raise OperatorError("scoped execution requires one request identity")
        if isinstance(self.executor, BrokerExecutor):
            if self.executor.repo != self.repo:
                raise OperatorError("broker and agent repositories differ")
            self.executor.check_authority()
        self.ledger_dir.mkdir(parents=True, exist_ok=True)
        try:
            self.publish_status("ready")
        except Exception as exc:
            print(f"do-again initial status publish failed: {exc}", file=sys.stderr, flush=True)
        while not self.stop_requested:
            try:
                if only_request is not None or self._isolated():
                    self._pinned_head()
                else:
                    self._sync_control(fast_forward_only=True, recover_receipt=True)
                if only_request is not None:
                    request_id, fingerprint = only_request
                    self.process_path(self.requests_dir / (request_id + ".json"),
                                      expected_fingerprint=fingerprint)
                    return 0
                did_work = False
                for path in self.request_paths():
                    if self.stop_requested:
                        break
                    if self.process_path(path):
                        did_work = True
                if once:
                    return 0
                if not did_work:
                    time.sleep(self.poll_seconds)
            except Exception as exc:
                print(f"do-again loop error: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
                if once:
                    return 1
                time.sleep(max(3.0, self.poll_seconds))
        try:
            self.publish_status("stopped")
        except Exception:
            pass
        return 0


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    parser.add_argument("--repo", required=True)
    parser.add_argument("--control-worktree", required=True)
    parser.add_argument("--branch", default="operator-control")
    parser.add_argument("--remote", default="origin")
    parser.add_argument("--policy", required=True)
    parser.add_argument("--state-dir", required=True)
    parser.add_argument("--once", action="store_true")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    agent = Agent(
        repo=Path(args.repo),
        control_worktree=Path(args.control_worktree),
        branch=args.branch,
        remote=args.remote,
        policy_path=Path(args.policy),
        state_dir=Path(args.state_dir),
    )

    def stop_handler(signum: int, frame: Any) -> None:
        agent.stop_requested = True

    signal.signal(signal.SIGTERM, stop_handler)
    signal.signal(signal.SIGINT, stop_handler)
    return agent.run(once=args.once)


if __name__ == "__main__":
    raise SystemExit(main())

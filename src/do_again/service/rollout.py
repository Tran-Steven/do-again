from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import time
import uuid
from pathlib import Path
from typing import Any, Callable

from ..core.control import LEDGER_RECORD_BYTES, read_record, read_record_bytes
from ..core.progress import TERMINAL_STATES, receipt_status
from ..core.schema import OperatorError, atomic_json, utc_now
from ..platforms.process import pid_alive
from .runtime import (
    RuntimeLayout,
    ServiceError,
    ensure_packaged_runtime,
    find_repo,
    restart_service,
    runtime_layout,
    service_status,
    stop_service,
)
from .session_summary import delivery_snapshot


def _tree_hash(root: Path) -> str | None:
    if not os.path.lexists(root):
        return None
    if root.is_symlink() or root.parent.is_symlink() or not root.is_dir():
        raise ServiceError("invalid runtime package root")
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*")):
        if path.is_symlink() or path.name == "__pycache__" or path.suffix in {".pyc", ".pyo"}:
            raise ServiceError("unexpected runtime link or bytecode")
        if path.is_dir():
            continue
        rel = path.relative_to(root).as_posix().encode("utf-8")
        digest.update(len(rel).to_bytes(4, "big"))
        digest.update(rel)
        try:
            data = read_record_bytes(path)
        except (OperatorError, OSError) as exc:
            raise ServiceError("invalid runtime file") from exc
        digest.update(len(data).to_bytes(8, "big"))
        digest.update(data)
    return digest.hexdigest()


def _json(path: Path) -> dict[str, Any]:
    try:
        return read_record(path)
    except (OSError, ValueError, OperatorError, RecursionError):
        return {}


def _records(directory: Path, invalid: list[str]) -> list[Path]:
    try:
        if directory.is_symlink():
            raise OperatorError("indirect control directory")
        return sorted(p for p in directory.iterdir() if p.name.endswith(".json"))
    except FileNotFoundError:
        return []
    except (OSError, OperatorError):
        invalid.append(directory.name)
        return []


def _request_state(layout: RuntimeLayout) -> dict[str, Any]:
    control = layout.control_worktree
    requests = control / "automation/do_again/requests"
    receipts = control / "automation/do_again/receipts"
    pending: list[str] = []
    started: set[str] = set()
    invalid: list[str] = []
    if (not control.is_dir() or control.is_symlink() or (control / "automation").is_symlink()
            or requests.parent.is_symlink() or receipts.is_symlink()):
        invalid.append("control")
    else:
        for request in _records(requests, invalid):
            rid = request.stem
            result = receipts / request.name
            if not os.path.lexists(result):
                pending.append(rid)
                continue
            try:
                receipt = read_record(result)
                if (receipt.get("request_id") != rid or receipt.get("state") not in TERMINAL_STATES
                        or receipt_status(rid, read_record(request), receipt) != "matched"):
                    raise OperatorError("unverified receipt")
            except (OSError, ValueError, OperatorError, RecursionError):
                invalid.append(f"receipts/{request.name}")
    # Agent.write_ledger is authoritative. Inspect independently of requests
    # and receipts: a crash or partial publication can leave an orphan record.
    # Retain conservative compatibility with the former preflight directory.
    for directory in (layout.state_dir / "ledger", layout.state_dir / "requests"):
        for path in _records(directory, invalid):
            try:
                record = read_record(path, limit=LEDGER_RECORD_BYTES)
                if record.get("state") not in ("started", "terminal"):
                    raise ValueError("invalid execution record")
                if record["state"] == "started":
                    started.add(path.stem)
            except (OSError, ValueError, OperatorError, RecursionError):
                invalid.append(f"{directory.name}/{path.name}")
    return {"pending_requests": pending, "started_requests": sorted(started),
            "invalid_execution_records": invalid}


def _process_rows() -> list[dict[str, Any]]:
    windows = os.name == "nt"
    if windows:
        powershell = shutil.which("powershell.exe") or shutil.which("powershell")
        if not powershell:
            raise ServiceError("process inventory unavailable")
        proc = subprocess.run(
            [powershell, "-NoProfile", "-NonInteractive", "-Command",
             "Get-CimInstance Win32_Process | ForEach-Object { "
             "'{0}|{1}|{2}' -f $_.ProcessId,$_.ParentProcessId,$_.CommandLine }"],
            text=True, capture_output=True, check=False, timeout=15,
        )
    else:
        proc = subprocess.run(
            ["ps", "-axo", "pid=,ppid=,state=,command="],
            text=True, capture_output=True, check=False, timeout=15,
        )
    if proc.returncode or not proc.stdout.strip():
        raise ServiceError("process inventory unavailable")
    rows = []
    for line in proc.stdout.splitlines():
        parts = line.split("|", 2) if windows else line.strip().split(None, 3)
        if len(parts) != (3 if windows else 4) or not parts[0].isdigit() or not parts[1].isdigit():
            raise ServiceError("incomplete process inventory")
        rows.append({"pid": int(parts[0]), "ppid": int(parts[1]),
                     "state": "" if windows else parts[2], "command": parts[-1]})
    return rows


def _descendants(pid: int | None, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if not pid:
        return []
    children: list[dict[str, Any]] = []
    frontier = {pid}
    seen = {pid}
    while frontier:
        next_frontier: set[int] = set()
        for row in rows:
            if row["ppid"] in frontier and row["pid"] not in seen:
                children.append(row)
                seen.add(row["pid"])
                next_frontier.add(row["pid"])
        frontier = next_frontier
    return children


def _shared_browser_child_pids(rows: list[dict[str, Any]], *, repo: Path) -> set[int]:
    """Recognize our dedicated persistent Chrome, never arbitrary Chrome or executor work.

    A managed browser is allowed to survive this one project's restart only
    when another live Do Again project owns a browser lease. Normal child
    scripts and test/browser processes remain upgrade blockers.
    """
    root = Path(os.environ.get("DO_AGAIN_HOME", str(Path.home() / ".do_again"))).expanduser().resolve()
    browser_root = root / "browser"
    state = _json(browser_root / "state.json")
    try:
        browser_pid = int(state.get("pid") or 0)
        port = int(state.get("port") or 0)
    except (ValueError, TypeError):
        return set()
    if not browser_pid or not port:
        return set()
    expected_profile = (browser_root / "profile").resolve()
    if str(state.get("profile_dir") or "") != str(expected_profile):
        return set()
    process = next((row for row in rows if row["pid"] == browser_pid), None)
    if process is None:
        return set()
    command = str(process["command"])
    if (
        "--user-data-dir=" + str(expected_profile) not in command
        or "--remote-debugging-port=" + str(port) not in command
        or "Chrome" not in command
        or not pid_alive(browser_pid)
    ):
        return set()
    other_live_leases = False
    for lease_path in (browser_root / "leases").glob("*.json"):
        lease = _json(lease_path)
        lease_repo = str(lease.get("repo") or "")
        lease_pid = lease.get("daemon_pid")
        try:
            other_pid = int(lease_pid or 0)
        except (ValueError, TypeError):
            continue
        if (
            lease.get("active") is True
            and lease_repo
            and lease_repo != str(repo.resolve())
            and other_pid > 0
            and pid_alive(other_pid)
        ):
            other_live_leases = True
            break
    if not other_live_leases:
        return set()
    return {browser_pid, *(row["pid"] for row in _descendants(browser_pid, rows))}


def assess_upgrade(repo: Path, *, process_rows: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    layout = runtime_layout(repo)
    status = service_status(repo)
    request_state = _request_state(layout)
    delivery, pending_outbox = delivery_snapshot(layout)
    blockers = []
    try:
        rows = process_rows if process_rows is not None else _process_rows()
    except (OSError, ServiceError, subprocess.SubprocessError, ValueError):
        rows = []
        blockers.append({"kind": "process_inventory_unavailable"})
    descendants = _descendants(status.get("pid"), rows)
    # A zombie has already exited and cannot be executing user work. macOS can
    # briefly retain reaped Git children as "(git)" between quiescence checks;
    # treating those rows as live executor work can indefinitely starve a safe
    # upgrade. Rows without a state field remain blocking for compatibility
    # with injected/platform process inventories.
    descendants = [
        row for row in descendants
        if not str(row.get("state") or "").upper().startswith("Z")
    ]
    shared_browser_pids = _shared_browser_child_pids(rows, repo=repo)
    ignored_browser_children = [row for row in descendants if row["pid"] in shared_browser_pids]
    descendants = [row for row in descendants if row["pid"] not in shared_browser_pids]

    if not status.get("installed"):
        blockers.append({"kind": "service_not_installed", "detail": "keep the runtime held pending guarded migration"})
    elif status.get("running") is not True and (status.get("running") is not False
                                                or status.get("stopped", True) is not True):
        blockers.append({"kind": "service_stop_unconfirmed"})
    if request_state["pending_requests"]:
        blockers.append({"kind": "pending_requests", "request_ids": request_state["pending_requests"]})
    if request_state["started_requests"]:
        blockers.append({"kind": "started_requests", "request_ids": request_state["started_requests"]})
    if request_state["invalid_execution_records"]:
        blockers.append({"kind": "invalid_execution_records", "records": request_state["invalid_execution_records"]})
    if descendants:
        blockers.append({
            "kind": "executor_children",
            "processes": [
                {"pid": row["pid"], "ppid": row["ppid"]}
                for row in descendants
            ],
        })
    if delivery["browser_pending_receipts"]:
        blockers.append({
            "kind": "browser_delivery_pending",
            "request_ids": pending_outbox,
            "state": delivery["browser_delivery_state"],
        })
    if os.path.lexists(layout.state_dir / "browser_submission_uncertain.json"):
        blockers.append({"kind": "browser_submission_uncertain"})
    if delivery["browser_delivery_held"]:
        blockers.append({"kind": "browser_delivery_unsettled", "state": delivery["browser_delivery_state"]})

    live_package = layout.runtime_source / "do_again"
    return {
        "repo": str(repo),
        "service": status,
        "safe": not blockers,
        "blockers": blockers,
        "pending_requests": request_state["pending_requests"],
        "started_requests": request_state["started_requests"],
        "outbox_pending": pending_outbox,
        "runtime_hash": _tree_hash(live_package),
        "ignored_shared_browser_children": [row["pid"] for row in ignored_browser_children],
        "features": {
            "liveness": (live_package / "service" / "liveness.py").is_file(),
            "rollout": (live_package / "service" / "rollout.py").is_file(),
        },
    }


def _stage_source(layout: RuntimeLayout, transaction_id: str) -> tuple[Path, str]:
    if Path(transaction_id).name != transaction_id or transaction_id in {"", ".", ".."}:
        raise ServiceError("invalid runtime staging identity")
    stage_root = layout.root / "runtime-staging" / transaction_id
    stage_package = stage_root / "do_again"
    if layout.root.is_symlink() or stage_root.parent.is_symlink() or os.path.lexists(stage_root):
        raise ServiceError("runtime staging destination is occupied or indirect")
    try:
        stage_root.mkdir(mode=0o700, parents=True)
        ensure_packaged_runtime(stage_root, install=True)
    except (OSError, OperatorError) as exc:
        raise ServiceError("could not stage a verified runtime") from exc
    expected_hash = _tree_hash(stage_package)
    if not expected_hash:
        raise ServiceError("staged runtime hash could not be computed")
    required = [
        stage_package / "service" / "daemon.py",
        stage_package / "service" / "liveness.py",
        stage_package / "service" / "rollout.py",
    ]
    missing = [str(p.relative_to(stage_package)) for p in required if not p.is_file()]
    if missing:
        raise ServiceError(f"staged runtime is missing required features: {', '.join(missing)}")
    return stage_package, expected_hash


def _incident(layout: RuntimeLayout, value: dict[str, Any]) -> None:
    ledger = layout.state_dir / "incidents"
    ledger.mkdir(parents=True, exist_ok=True)
    fingerprint = hashlib.sha256(
        f"runtime-upgrade:{value.get('stage')}:{value.get('error_type')}".encode("utf-8")
    ).hexdigest()[:20]
    payload = {
        "schema_version": 1,
        "fingerprint": fingerprint,
        "kind": "runtime_upgrade",
        "recorded_at_utc": utc_now().isoformat(),
        "stage": value.get("stage"),
        "error_type": value.get("error_type"),
        "action": value.get("action"),
    }
    atomic_json(ledger / f"runtime-upgrade-{fingerprint}.json", payload)


def _effective_upgrade_blockers(preflight: dict[str, Any], *, offline: bool) -> list[dict[str, Any]]:
    blockers = list(preflight.get("blockers", []))
    if not offline:
        return blockers
    if preflight["service"].get("running") is not False or preflight["service"].get("stopped", True) is not True:
        return [{"kind": "offline_requires_stopped_service"}]
    # Queued requests without a started local ledger do not execute while
    # the service remains stopped. Every other in-flight/uncertain signal
    # remains a hard block, including started requests and browser outbox.
    return [b for b in blockers if b.get("kind") != "pending_requests"]


def staged_upgrade(
    path: str | Path = ".",
    *,
    apply: bool = False,
    offline: bool = False,
    process_rows: list[dict[str, Any]] | None = None,
    stop: Callable[[str | Path], dict[str, Any]] = stop_service,
    restart: Callable[[str | Path], dict[str, Any]] = restart_service,
) -> dict[str, Any]:
    repo = find_repo(path)
    layout = runtime_layout(repo)
    preflight = assess_upgrade(repo, process_rows=process_rows)
    effective_blockers = _effective_upgrade_blockers(preflight, offline=offline)
    result: dict[str, Any] = {
        "preflight": preflight, "applied": False,
        "deferred": bool(effective_blockers), "offline": offline,
        "effective_blockers": effective_blockers,
    }
    if not apply or effective_blockers:
        return result

    from ..supervisor.admission import reject_legacy_runtime
    try:
        reject_legacy_runtime(repo)
    except OperatorError as exc:
        result.update(deferred=True, effective_blockers=[*effective_blockers, {"kind":"production_admission", "detail":str(exc)}])
        return result

    from ..core.persistence import exclusive_guard
    try:
        with exclusive_guard(layout.state_dir / "runtime_upgrade.lock", time.monotonic()) as acquired:
            if not acquired:
                raise ServiceError("another runtime upgrade is in progress")
            return _apply_upgrade(layout, result, stop, restart)
    except (OSError, OperatorError) as exc:
        raise ServiceError("runtime upgrade state is unavailable; inspect before retrying") from exc


def _apply_upgrade(layout: RuntimeLayout, result: dict, stop: Callable, restart: Callable) -> dict:
    from ..core.control import read_journal
    repo, preflight, offline = layout.repo, result["preflight"], result["offline"]
    tx_path = layout.state_dir / "runtime_upgrade.json"
    if os.path.lexists(tx_path):
        prior = read_journal(tx_path, "runtime upgrade")
        if prior.get("repo") != str(repo) or prior.get("state") not in (
                "verified", "deferred", "deferred_after_stop", "rolled_back", "failed_before_stop"):
            raise ServiceError("unresolved runtime upgrade; inspect runtime_upgrade.json before retrying")

    transaction_id = f"upgrade-{uuid.uuid4().hex[:16]}"
    live_package = layout.runtime_source / "do_again"
    original = live_package.lstat()
    previous_hash = preflight.get("runtime_hash") or _tree_hash(live_package)
    stage_package, expected_hash = _stage_source(layout, transaction_id)
    staged = stage_package.lstat()
    backup_package = layout.root / "runtime-backups" / transaction_id / "do_again"
    failed_package = layout.root / "runtime-failed" / transaction_id / "do_again"

    transaction = {
        "schema_version": 1,
        "transaction_id": transaction_id,
        "state": "staged",
        "repo": str(repo),
        "created_at_utc": utc_now().isoformat(),
        "expected_runtime_hash": expected_hash,
        "previous_runtime_hash": previous_hash,
        "offline": offline,
        "queued_requests_preserved": list(preflight.get("pending_requests", [])) if offline else [],
        "stage_package": str(stage_package),
        "backup_package": str(backup_package),
        "failed_package": str(failed_package),
        "backup_created": False, "swapped": False, "restart_attempted": False,
    }

    def record(state, **fields):
        transaction.update(state=state, **fields)
        atomic_json(tx_path, transaction)

    def verify(package, identity, expected):
        measured = _tree_hash(package)
        if (not expected or measured != expected
                or not os.path.samestat(identity, package.lstat())):
            raise ServiceError("runtime package identity or hash changed")
        return measured

    def stopped(status):
        return (status.get("installed") is True and status.get("running") is False
                and status.get("stopped", True) is True and not status.get("pid"))

    def reserve(package):
        if package.parent.parent.is_symlink():
            raise ServiceError("indirect runtime recovery directory")
        package.parent.mkdir(mode=0o700, parents=True)

    def move(source, target, identity):
        if (source.parent.is_symlink() or target.parent.is_symlink() or os.path.lexists(target)
                or not os.path.samestat(identity, source.lstat())):
            raise ServiceError("runtime move would affect an unrelated package")
        os.replace(source, target)

    def resume_original():
        nonlocal quiescent
        if was_running:
            record("restarting_previous")
        verify(live_package, original, previous_hash)
        if was_running:
            quiescent = False
            if restart(repo).get("running") is not True:
                raise ServiceError("previous service restart was not confirmed")
            transaction["previous_restart_confirmed"] = True

    quiescent = False
    record("staged")
    try:
        second = assess_upgrade(repo)
        second_blockers = _effective_upgrade_blockers(second, offline=offline)
        if second_blockers:
            record("deferred", blockers=second_blockers, deferred_at_utc=utc_now().isoformat())
            return {"preflight": second, "applied": False, "deferred": True, "transaction_id": transaction_id}

        was_running = second["service"].get("running")
        if type(was_running) is not bool or was_running is not preflight["service"].get("running"):
            raise ServiceError("service state changed during staging")
        verify(live_package, original, previous_hash)
        verify(stage_package, staged, expected_hash)
        reserve(backup_package)
        record("stopping" if was_running else "checking_stopped", service_was_running=was_running)
        if was_running:
            stop(repo)
        post_stop = assess_upgrade(repo)
        if not stopped(post_stop["service"]):
            raise ServiceError("service stop was not confirmed")
        quiescent = True
        record("service_stopped")
        unsafe_after_stop = _effective_upgrade_blockers(post_stop, offline=offline)
        if unsafe_after_stop:
            resume_original()
            record("deferred_after_stop", blockers=unsafe_after_stop)
            return {"preflight": post_stop, "applied": False, "deferred": True, "transaction_id": transaction_id}

        verify(live_package, original, previous_hash)
        verify(stage_package, staged, expected_hash)
        record("backing_up")
        move(live_package, backup_package, original)
        record("backed_up", backup_created=True)
        verify(backup_package, original, previous_hash)
        move(stage_package, live_package, staged)
        record("runtime_swapped", swapped=True, swapped_at_utc=utc_now().isoformat())
        verification = {
            "daemon": (live_package / "service" / "daemon.py").is_file(),
            "liveness": (live_package / "service" / "liveness.py").is_file(),
            "rollout": (live_package / "service" / "rollout.py").is_file(),
        }
        if not all(verification.values()):
            raise ServiceError("post-upgrade runtime feature verification failed")
        record("restarting" if was_running else "checking_service")
        live_hash = verify(live_package, staged, expected_hash)
        verification.update(runtime_hash=live_hash, hash_matches=live_hash == expected_hash)
        transaction["restart_attempted"] = was_running
        quiescent = False
        try:
            if was_running:
                restart(repo)
        finally:
            observed = service_status(repo)
            running = observed.get("running")
            transaction["observed_running"] = running if type(running) is bool else None
            quiescent = stopped(observed)
        if running is not was_running or observed.get("installed") is not True or (not was_running and not quiescent):
            raise ServiceError("service state after upgrade was not confirmed")
        verify(live_package, staged, expected_hash)
        verification["service"] = observed

        record("verified", verified_at_utc=utc_now().isoformat(), verification=verification)
        result.update(
            applied=True,
            deferred=False,
            transaction_id=transaction_id,
            verification=verification,
        )
        return result
    except Exception as exc:
        stage = transaction["state"]
        rollback_error = None
        if stage in {"staged", "deferred"}:
            state, action = "failed_before_stop", "Upgrade failed before stopping or moving the runtime."
        elif not quiescent:
            state = "recovery_required"
            action = "A stopped service could not be confirmed. No automatic rollback. Inspect runtime_upgrade.json."
        else:
            try:
                if transaction["backup_created"]:
                    verify(backup_package, original, previous_hash)
                    record("restoring_previous", stage=stage)
                    if transaction["swapped"]:
                        reserve(failed_package)
                        move(live_package, failed_package, staged)
                    move(backup_package, live_package, original)
                resume_original()
                state = "rolled_back"
                action = "Previous runtime verified" + (" and restarted." if was_running else ". Service left stopped.")
            except Exception as rollback_exc:
                rollback_error = type(rollback_exc).__name__
                state = "rollback_failed"
                action = "ROLLBACK FAILED: inspect runtime_upgrade.json and runtime directories before intervention."
        record(state, stage=stage, error_type=type(exc).__name__, rollback_error=rollback_error,
               action=action, failed_at_utc=utc_now().isoformat())
        _incident(layout, transaction)
        raise ServiceError(action) from exc

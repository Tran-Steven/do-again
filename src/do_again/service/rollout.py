from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any, Callable

from ..core.control import LEDGER_RECORD_BYTES, read_record, read_record_bytes, record_stamp
from ..core.persistence import exclusive_guard
from ..core.progress import receipt_status
from ..core.schema import OperatorError, request_fingerprint
from ..platforms.process import pid_alive
from .runtime import RuntimeLayout, ServiceError, _legacy_disabled, find_repo, runtime_layout, service_status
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
    root = control / "automation/do_again"
    pending: list[str] = []
    claimed: list[str] = []
    started: set[str] = set()
    invalid: list[str] = []
    if (not control.is_dir() or any(path.is_symlink() for path in (control, root.parent, root))):
        invalid.append("control")
    else:
        requests, receipts, claims = (
            {path.name: path for path in _records(root / kind, invalid)}
            for kind in ("requests", "receipts", "claims")
        )
        for name in sorted(requests.keys() | receipts.keys() | claims.keys()):
            rid = name[:-5]
            if name in requests and name not in receipts:
                pending.append(rid)
            if name in claims and name not in receipts:
                claimed.append(rid)
            try:
                if name not in requests:
                    raise OperatorError("orphan control evidence")
                request = read_record(requests[name])
                if request.get("request_id") != rid:
                    raise OperatorError("mismatched request identity")
                if name in claims:
                    claim = read_record(claims[name])
                    if claim.get("request_id") != rid or claim.get("request_fingerprint") != request_fingerprint(request):
                        raise OperatorError("unverified claim")
                if name in receipts:
                    receipt = read_record(receipts[name])
                    if (receipt_status(rid, request, receipt) != "matched"
                            or receipt.get("state") == "blocked_ambiguous_replay"):
                        raise OperatorError("unverified receipt")
            except (OSError, ValueError, OperatorError, RecursionError):
                invalid.append(f"control/{name}")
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
    return {"pending_requests": pending, "claimed_requests": claimed, "started_requests": sorted(started),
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
    if browser_pid <= 0 or not 0 < port < 65536:
        return set()
    expected_profile = (browser_root / "profile").resolve()
    if str(state.get("profile_dir") or "") != str(expected_profile):
        return set()
    process = next((row for row in rows if row["pid"] == browser_pid), None)
    if process is None:
        return set()
    command = str(process["command"])
    if (
        command.count("--user-data-dir=") != 1 or command.count("--remote-debugging-port=") != 1
        or not re.search(r"(?:^|\s)--user-data-dir=" + re.escape(str(expected_profile)) + r"(?=\s|$)", command)
        or not re.search(rf"(?:^|\s)--remote-debugging-port={port}(?=\s|$)", command)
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


def _unsettled_upgrade(layout: RuntimeLayout, runtime_hash: str | None) -> bool:
    path = layout.state_dir / "runtime_upgrade.json"
    try:
        if not record_stamp(path):
            return False
        prior = read_record(path)
    except (OSError, ValueError, OperatorError, RecursionError):
        return True
    state = prior.get("state")
    digest = "expected_runtime_hash" if state == "verified" else "previous_runtime_hash"
    return (type(prior.get("schema_version")) is not int or prior["schema_version"] != 1
            or prior.get("repo") != str(layout.repo) or not runtime_hash or prior.get(digest) != runtime_hash
            or state not in ("verified", "deferred", "deferred_after_stop", "rolled_back", "failed_before_stop"))


def _busy_or_unknown(path: Path) -> bool:
    try:
        if not record_stamp(path):
            return False
        with exclusive_guard(path, 0, create=False) as acquired:
            return not acquired
    except (OSError, OperatorError, ImportError, AttributeError, NotImplementedError):
        return True


def _confirmed_stopped(status: dict) -> bool:
    return (status.get("running") is False and status.get("stopped") is True
            and status.get("pid") is None)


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

    if status.get("installed") is not True:
        blockers.append({"kind": "service_not_installed", "detail": "keep the runtime held pending guarded migration"})
    elif status.get("running") is True:
        if type(status.get("pid")) is not int or status["pid"] <= 0:
            blockers.append({"kind": "service_pid_unavailable"})
    elif not _confirmed_stopped(status):
        blockers.append({"kind": "service_stop_unconfirmed"})
    if request_state["claimed_requests"]:
        blockers.append({"kind": "unsettled_claims", "request_ids": request_state["claimed_requests"]})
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
    runtime_hash = _tree_hash(live_package)
    if not runtime_hash:
        blockers.append({"kind": "runtime_package_missing"})
    if _unsettled_upgrade(layout, runtime_hash):
        blockers.append({"kind": "unresolved_runtime_upgrade"})
    for name in ("browser_monitor", "runtime_upgrade"):
        if _busy_or_unknown(layout.state_dir / (name + ".lock")):
            blockers.append({"kind": name + "_busy_or_unknown"})
    return {
        "repo": str(repo),
        "service": status,
        "safe": not blockers,
        "blockers": blockers,
        "pending_requests": request_state["pending_requests"],
        "started_requests": request_state["started_requests"],
        "outbox_pending": pending_outbox,
        "runtime_hash": runtime_hash,
        "ignored_shared_browser_children": [row["pid"] for row in ignored_browser_children],
        "features": {
            "liveness": (live_package / "service" / "liveness.py").is_file(),
            "rollout": (live_package / "service" / "rollout.py").is_file(),
        },
    }


def _effective_upgrade_blockers(preflight: dict[str, Any], *, offline: bool) -> list[dict[str, Any]]:
    blockers = list(preflight.get("blockers", []))
    if not offline:
        return blockers
    if not _confirmed_stopped(preflight["service"]):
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
    stop: Callable | None = None,
    restart: Callable | None = None,
) -> dict[str, Any]:
    """Preserve the inspection API and its legacy call signature without staging or restarting."""
    repo = find_repo(path)
    preflight = assess_upgrade(repo, process_rows=process_rows)
    blockers = _effective_upgrade_blockers(preflight, offline=offline)
    if apply and not blockers:
        detail = "copied runtime upgrades are retired pending immutable deployment"
        try:
            _legacy_disabled(repo)
        except ServiceError as exc:
            detail = str(exc)
        blockers.append({"kind": "production_admission", "detail": detail})
    return {
        "preflight": preflight, "applied": False, "deferred": bool(blockers),
        "offline": offline, "effective_blockers": blockers,
    }

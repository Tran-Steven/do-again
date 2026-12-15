from __future__ import annotations

import argparse
import os
from secrets import token_hex
import re
import signal
import stat
import time
import sys
import threading
from pathlib import Path
from typing import Any, Callable

from ..browser import (
    BrowserAuthRequired,
    BrowserError,
    activate_project,
    deactivate_project,
    ensure_browser_running,
    notify_receipts,
    stop_if_unused,
)
from ..core.agent import Agent
from ..core.control import CONTROL_RECORD_BYTES, LEDGER_RECORD_BYTES, project_settings, read_journal
from ..core.persistence import exclusive_guard, reserve_bytes, sync_directory
from ..core.schema import OperatorError, atomic_json, canonical_json, request_fingerprint, utc_now
from ..core.schema import valid_record_id as _valid_receipt_id
from ..browser import cdp
from ..browser.errors import BrowserSubmissionUncertain
from ..browser.notifications import challenge, marker_for
from ..browser import runtime as browser_runtime
from ..browser.runtime import _file_lock
from .runtime import RuntimeLayout, browser_lease_pid, runtime_layout
from .liveness import check_liveness
from . import receipt_proof, wakes
from ..supervisor import admission


DELIVERY_HISTORY_BYTES = 64 * CONTROL_RECORD_BYTES


def parse_args(argv: list[str] | None = None, *, worker_only: bool = False) -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    parser.add_argument("--repo", required=True)
    parser.add_argument("--control-worktree", required=True)
    parser.add_argument("--branch", default="operator-control")
    parser.add_argument("--remote", default="origin")
    parser.add_argument("--policy", required=True)
    parser.add_argument("--state-dir", required=True)
    parser.add_argument("--once", action="store_true")
    if not worker_only:
        parser.add_argument("--reviewed-read-canary", nargs=2, metavar=("REQUEST_ID", "SHA256"))
    return parser.parse_args(argv)


def _browser_state_file(state_dir: Path) -> Path:
    return state_dir / "browser_status.json"


def _browser_outbox_dir(state_dir: Path) -> Path:
    return state_dir / "browser_outbox"


def _record_browser_state(
    state_dir: Path,
    state: str,
    *,
    error: str | None = None,
) -> None:
    outbox = _browser_outbox_dir(state_dir)
    pending = sum(1 for _ in outbox.glob("*.json")) if not outbox.is_symlink() and outbox.is_dir() else 0
    atomic_json(
        _browser_state_file(state_dir),
        {
            "state": state,
            "error": error,
            "pending_receipts": pending,
            "recorded_at_utc": utc_now().isoformat(),
        },
    )


def _receipt_fingerprint(receipt: dict[str, Any]) -> str:
    return request_fingerprint(receipt)


def _delivery_history(state_dir: Path) -> dict:
    value = _optional_record(state_dir / "browser_deliveries.json", limit=DELIVERY_HISTORY_BYTES)
    if value is None:
        return {"receipts": {}}
    receipts = value.get("receipts")
    if (type(value.get("schema_version")) is not int or value["schema_version"] != 1
            or not isinstance(receipts, dict) or any(
                not isinstance(key, str) or not isinstance(fingerprint, str)
                or not re.fullmatch(r"[0-9a-f]{64}", fingerprint)
                for key, fingerprint in receipts.items())):
        raise BrowserError("invalid durable browser delivery record")
    return value


def _delivered_receipts(state_dir: Path) -> dict[str, str]:
    return _delivery_history(state_dir)["receipts"]


def _stored_reply(repo: Path, receipts: list[dict], state: dict, stored: dict) -> None:
    source, mode = _confirmation_source(repo, receipts, state)
    if (not isinstance(source, dict) or not isinstance(stored, dict)
            or stored.get("receipts") != source.get("receipt_fingerprints")
            or stored.get("request_fingerprints") != source.get("request_fingerprints")
            or stored.get("journal_sha256") != request_fingerprint(state)
            or request_fingerprint(stored.get("journal")) != stored.get("journal_sha256")):
        raise BrowserSubmissionUncertain("delivery fingerprint lacks a matching committed confirmation")
    headers = {"receipts", "request_fingerprints", "journal", "journal_sha256"}
    record = {k: v for k, v in stored.items() if k not in headers}
    receipt_proof.validate_confirmation(repo, receipts, source, mode, record)


def _confirmed_callback(repo: Path | None, state_dir: Path, rid: str, snapshot: dict) -> None:
    history = snapshot.get("confirmations")
    if repo is None or not isinstance(history, dict):
        raise BrowserSubmissionUncertain("missing prior confirmation")
    matches = [(seal, entry) for seal, entry in history.items()
               if isinstance(entry, dict) and isinstance(entry.get("receipts"), dict)
               and rid in entry["receipts"]]
    if len(matches) != 1:
        raise BrowserSubmissionUncertain("missing or ambiguous prior confirmation")
    seal, entry = matches[0]
    state = entry.get("journal")
    if not isinstance(state, dict) or not isinstance(state.get("request_ids"), list):
        raise BrowserSubmissionUncertain("missing journal at callback recovery")
    ids = state["request_ids"]
    if rid not in ids or not 1 <= len(ids) <= 20 or any(not isinstance(r, str) or not _valid_receipt_id(r) for r in ids):
        raise BrowserSubmissionUncertain("invalid confirmed receipt list")
    receipts = []
    for item in ids:
        row = _terminal_receipt(state_dir, item)
        if _receipt_fingerprint(row) != snapshot["receipts"].get(item):
            raise BrowserSubmissionUncertain("confirmed terminal ledger changed")
        receipts.append(row)
    _stored_reply(repo, receipts, state, entry)
    if state.get("ack_probe", state)["reservation_sha256"] != seal:
        raise BrowserSubmissionUncertain("confirmation belongs to a different reservation")


def _require_unheld(state_dir: Path, request_id: str) -> Path:
    hold = state_dir / "browser_delivery_holds" / (request_id + ".json")
    if hold.parent.is_symlink() or hold.is_symlink() or hold.exists():
        raise BrowserSubmissionUncertain("delivery confirmation requires independent reconciliation")
    return hold


def _queue_receipt(state_dir: Path, receipt: dict[str, Any], *, repo: Path | None = None) -> Path | None:
    request_id = str(receipt.get("request_id") or "")
    if not _valid_receipt_id(request_id):
        raise BrowserError("cannot queue browser receipt with invalid request_id")
    fingerprint = _receipt_fingerprint(receipt)
    with _file_lock(state_dir / "browser_outbox.lock", timeout=30.0):
        hold = _require_unheld(state_dir, request_id)
        snapshot = _delivery_history(state_dir)
        delivered = snapshot["receipts"].get(request_id)
        if delivered is not None:
            if delivered != fingerprint:
                raise BrowserError("browser receipt conflicts with its delivered content")
            try:
                _confirmed_callback(repo, state_dir, request_id, snapshot)
            except (BrowserError, KeyError, ValueError, TypeError, OSError, AttributeError):
                record = dict(schema_version=1, request_id=request_id, receipt_fingerprint=fingerprint,
                              state="uncertain_prior_delivery")
                reserve_bytes(hold, canonical_json(record) + b"\n")
                raise BrowserSubmissionUncertain("unproven prior callback acceptance, never replay") from None
            return None
        outbox = _browser_outbox_dir(state_dir)
        outbox.mkdir(parents=True, exist_ok=True)
        path = outbox / f"{request_id}.json"
        if path.exists():
            if _receipt_fingerprint(_read_outbox(path)) != fingerprint:
                raise BrowserError("browser receipt conflicts with its queued content")
            return path
        atomic_json(path, receipt, max_bytes=CONTROL_RECORD_BYTES)
        return path


def _pending_outbox(state_dir: Path) -> list[Path]:
    outbox = _browser_outbox_dir(state_dir)
    if outbox.is_symlink() or outbox.exists() and not outbox.is_dir():
        raise BrowserError("indirect or invalid browser outbox")
    if not outbox.exists():
        return []
    rows = []
    for path in outbox.iterdir():
        if path.suffix != ".json":
            continue
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not _valid_receipt_id(path.stem):
            raise BrowserError("invalid pending browser receipt")
        rows.append((info.st_mtime_ns, path.name, path))
    return [path for _, _, path in sorted(rows)]


def _read_outbox(path: Path, *, limit: int = CONTROL_RECORD_BYTES) -> dict[str, Any]:
    try:
        return read_journal(path, "browser delivery evidence", limit=limit)
    except OperatorError as exc:
        raise BrowserError("invalid browser delivery evidence") from exc


def _optional_record(path: Path, *, limit: int = CONTROL_RECORD_BYTES) -> dict | None:
    if path.parent.is_symlink():
        raise BrowserError("indirect browser evidence")
    try:
        path.lstat()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise BrowserError("inaccessible browser delivery evidence") from exc
    return _read_outbox(path, limit=limit)


def _terminal_receipt(state_dir: Path, rid: str) -> dict:
    path = state_dir / "ledger" / f"{rid}.json"
    ledger = _optional_record(path, limit=LEDGER_RECORD_BYTES)
    if ledger is None or ledger.get("state") != "terminal":
        raise BrowserSubmissionUncertain("queued receipt has no terminal ledger")
    receipt = ledger.get("receipt")
    if not isinstance(receipt, dict) or receipt.get("request_id") != rid:
        raise BrowserSubmissionUncertain("terminal ledger contains a different receipt")
    request = receipt.get("request_fingerprint")
    detail = receipt.get("result")
    if (not isinstance(request, str) or not re.fullmatch("[0-9a-f]{64}", request)
            or ledger.get("request_fingerprint") != request
            or (isinstance(detail, dict) and detail.get("request_fingerprint", request) != request)):
        raise BrowserSubmissionUncertain("queued receipt or request fingerprint differs from the terminal ledger")
    return receipt


def _match_terminal(state_dir: Path, receipt: dict) -> None:
    terminal = _terminal_receipt(state_dir, receipt["request_id"])
    if _receipt_fingerprint(terminal) != _receipt_fingerprint(receipt):
        raise BrowserSubmissionUncertain("queued receipt differs from the terminal ledger")


def _delivery_generation(repo: Path, agent: Agent | None) -> tuple[str, int]:
    if agent is not None and agent.stop_requested is True:
        raise BrowserError("receipt delivery interrupted by shutdown")
    return wakes.generation(admission.require_active(repo, timeout=3.0))


def _delivery_guard(repo: Path, state: Path, agent: Agent | None, receipts: list[dict],
                    generation: tuple[str, int]) -> Callable[[], tuple[str, int]]:
    if agent is not None:
        config = project_settings(repo)
        current = wakes.checkout_guard(agent, repo, agent.control_worktree, state, config, receipts=receipts)

    def check() -> tuple[str, int]:
        if (agent is not None and (project_settings(repo) != config or not current())
                or _delivery_generation(repo, agent) != generation):
            raise BrowserError("receipt authority changed before dispatch")
        return generation

    return check


def _drain_browser_outbox(repo: Path, state_dir: Path, *, agent: Agent | None = None) -> int:
    with _file_lock(state_dir / "browser_delivery.lock", timeout=600.0):
        if agent is None:
            return _drain_browser_outbox_locked(repo, state_dir)
        pending = _pending_outbox(state_dir)
        if not pending:
            return _drain_browser_outbox_locked(repo, state_dir, agent=agent)
        if not _uncertain_delivery_path(state_dir).exists() and not agent.synced_control_head():
            return 0
        path = state_dir / "browser_delivery_retry.json"
        retry = _optional_record(path, limit=4096)
        if retry is not None and (type(retry.get("schema_version")) is not int or retry["schema_version"] != 1
                                  or not isinstance(retry.get("anchor"), str) or not _valid_receipt_id(retry["anchor"])
                                  or not isinstance(retry.get("browser_retry"), dict)
                                  or retry["browser_retry"].get("key") != request_fingerprint([str(repo.resolve()), retry["anchor"]])):
            raise BrowserError("incomplete receipt recovery window")
        if retry is None or not any(item.stem == retry["anchor"] for item in pending):
            retry = {"schema_version": 1, "anchor": pending[0].stem}
        key = request_fingerprint([str(repo.resolve()), retry["anchor"]])
        now = time.time()
        if wakes.deferred(retry, "browser_retry", key, now):
            return 0
        passive = wakes.passive(retry, now, first=15)
        wakes.postpone(retry, "browser_retry", key, now, 300, first=15)
        atomic_json(path, retry, max_bytes=4096)
        try:
            delivered = _drain_browser_outbox_locked(repo, state_dir, agent=agent, reuse_only=passive)
        except BrowserAuthRequired:
            retry["browser_probe_error"] = "BrowserAuthRequired"
            retry["browser_retry"]["retry_at"] = max(retry["browser_retry"]["retry_at"], now + 60)
            atomic_json(path, retry, max_bytes=4096)
            raise
        if delivered:
            path.unlink()
            sync_directory(state_dir)
        return delivered


def _uncertain_delivery_path(state_dir: Path) -> Path:
    return state_dir / "browser_submission_uncertain.json"


def _read_uncertain_delivery(state_dir: Path) -> dict[str, Any]:
    value = _optional_record(_uncertain_delivery_path(state_dir))
    if value is None:
        return {}
    if not isinstance(value.get("request_ids"), list):
        raise BrowserError("invalid durable browser submission uncertainty record")
    return value


def _confirmation_source(repo: Path, receipts: list[dict], state: dict):
    receipt_proof.validate(repo, receipts, state, "notification")
    probe_started = any(key.startswith("ack_probe") for key in state)
    mode = "probe" if probe_started else "notification"
    source = state.get("ack_probe") if probe_started else state
    if probe_started and source is not None:
        receipt_proof.validate(repo, receipts, source, mode)
        if (state.get("ack_probe_token") != source["reservation_id"]
                or source["chat_url"] != state["chat_url"]
                or source["dispatch"]["observed_route"] != state["dispatch"]["observed_route"]):
            raise BrowserSubmissionUncertain("probe binding differs from the original notification")
    return source, mode


def _acknowledge_uncertain_batch(
    state_dir: Path, paths: list[Path], *, repo: Path, confirmation: receipt_proof.Confirmation | None = None
) -> None:
    with _file_lock(state_dir / "browser_outbox.lock", timeout=30.0):
        state = _read_uncertain_delivery(state_dir)
        expected = state.get("receipt_fingerprints") or {}
        snapshot = _delivery_history(state_dir)
        delivered = snapshot["receipts"]
        if (not paths or state.get("request_ids") != [p.stem for p in paths]
                or set(expected) != set(state["request_ids"])
                or any(path != _browser_outbox_dir(state_dir) / (path.stem + ".json") for path in paths)):
            raise BrowserSubmissionUncertain("no matching reservation for receipt confirmation")
        fingerprints = {}
        for path in paths:
            if path.exists():
                fingerprint = _receipt_fingerprint(_read_outbox(path))
            elif expected.get(path.stem) and delivered.get(path.stem) == expected[path.stem]:
                fingerprint = expected[path.stem]
            else:
                raise BrowserSubmissionUncertain("browser receipt disappeared before delivery was recorded")
            if expected.get(path.stem) not in {None, fingerprint}:
                raise BrowserSubmissionUncertain("browser receipt changed after dispatch")
            if delivered.get(path.stem) not in {None, fingerprint}:
                raise BrowserError("browser receipt conflicts with its delivered content")
            fingerprints[path.stem] = fingerprint
        receipts = []
        for path in paths:
            terminal = _terminal_receipt(state_dir, path.stem)
            if _receipt_fingerprint(terminal) != fingerprints[path.stem]:
                raise BrowserSubmissionUncertain("terminal ledger changed during delivery cleanup")
            receipts.append(terminal)
        source, mode = _confirmation_source(repo, receipts, state)
        if source is None:
            raise BrowserSubmissionUncertain("no matching probe reservation")
        ledger = state_dir / "browser_deliveries.json"
        history = snapshot.get("confirmations", {})
        seal = source["reservation_sha256"]
        if not isinstance(history, dict):
            raise BrowserSubmissionUncertain("invalid confirmation history")
        if any(delivered.get(rid) != digest for rid, digest in fingerprints.items()):
            if (confirmation is None or source.get("reservation_sha256") != confirmation.reservation_sha256
                    or request_fingerprint(source) != confirmation.source_sha256
                    or source.get("receipt_fingerprints") != fingerprints):
                raise BrowserSubmissionUncertain("receipt acknowledgment lacks matching proof")
            receipt_proof.validate_confirmation(repo, receipts, source, mode, confirmation.record)
            if seal in history:
                raise BrowserSubmissionUncertain("conflicting confirmation history")
            history[seal] = dict(confirmation.record, receipts=fingerprints,
                                 request_fingerprints=source["request_fingerprints"],
                                 journal=state, journal_sha256=request_fingerprint(state))
            delivered.update(fingerprints)
            atomic_json(ledger, {
                "schema_version": 1, "receipts": delivered, "confirmations": history,
                "last_dispatch": state["dispatch"], "last_confirmation": confirmation.record,
            }, max_bytes=DELIVERY_HISTORY_BYTES)
        else:
            _stored_reply(repo, receipts, state, history.get(seal))
        for path in paths:
            path.unlink(missing_ok=True)
        sync_directory(_browser_outbox_dir(state_dir))
        _uncertain_delivery_path(state_dir).unlink(missing_ok=True)
        sync_directory(state_dir)
    _record_browser_state(state_dir, "queued" if _pending_outbox(state_dir) else "ready")


def _check_unreserved_outbox(state_dir: Path) -> list[Path]:
    with _file_lock(state_dir / "browser_outbox.lock", timeout=30.0):
        delivered = _delivered_receipts(state_dir)
        pending = _pending_outbox(state_dir)
        for path in pending:
            _require_unheld(state_dir, path.stem)
            fingerprint = delivered.get(path.stem)
            if fingerprint is None:
                continue
            if _receipt_fingerprint(_read_outbox(path)) != fingerprint:
                raise BrowserError("browser receipt conflicts with its delivered content")
            raise BrowserSubmissionUncertain("delivered item remains queued without its recovery journal")
        return pending[:20]


def _pre_dispatch(state_dir: Path, paths: list[Path], receipts: list[dict],
                  write, *, original: dict | None = None) -> None:
    with _file_lock(state_dir / "browser_outbox.lock", timeout=5.0):
        if request_fingerprint(_read_uncertain_delivery(state_dir)) != request_fingerprint(original or {}):
            raise BrowserSubmissionUncertain("receipt reservation changed before dispatch")
        if len(paths) != len(receipts) or any(_receipt_fingerprint(_read_outbox(path)) != _receipt_fingerprint(receipt)
                                            for path, receipt in zip(paths, receipts, strict=True)):
            raise BrowserSubmissionUncertain("receipt contents changed before dispatch")
        for receipt in receipts:
            _require_unheld(state_dir, receipt["request_id"])
            _match_terminal(state_dir, receipt)
        delivered = _delivered_receipts(state_dir)
        if any(path.stem in delivered for path in paths):
            raise BrowserSubmissionUncertain("receipt was already recorded")
        write()


def _before_press(repo: Path, state_dir: Path, paths: list[Path], receipts: list[dict],
                  reserved: dict | None, guard: Callable[[], tuple[str, int]]) -> bool:
    if not reserved:
        return False

    def check() -> None:
        source, _ = _confirmation_source(repo, receipts, reserved)
        if source is None or source["dispatch"].get("authority_sha256") != request_fingerprint(guard()):
            raise BrowserSubmissionUncertain("receipt authority differs from its reservation")

    _pre_dispatch(state_dir, paths, receipts, check, original=reserved)
    return True


def _start_probe(repo: Path, state_dir: Path, state: dict, paths: list[Path],
                 receipts: list[dict], target, agent: Agent | None, generation: tuple[str, int]) -> None:
    guard = _delivery_guard(repo, state_dir, agent, receipts, generation)
    token = token_hex(16)
    branch = state["dispatch"]["control_branch"]
    prompt, _ = challenge(receipts, branch, token, "probe")
    proof = {"control_branch": branch, "authority_sha256": request_fingerprint(generation)}
    reserved = None
    pending = dict(state, ack_probe_token=token, ack_probe_phase="uncertain")
    path = _uncertain_delivery_path(state_dir)

    def prepare() -> None:
        guard()
        atomic_json(path, pending, max_bytes=CONTROL_RECORD_BYTES)

    _pre_dispatch(state_dir, paths, receipts, prepare, original=state)

    def persist_probe() -> None:
        def write() -> None:
            nonlocal reserved
            guard()
            receipt_proof.validate(repo, receipts, state, "notification")
            if proof.get("observed_route") != state["dispatch"]["observed_route"]:
                raise BrowserSubmissionUncertain("probe route differs from the original")
            row = receipt_proof.reservation(repo, receipts, token, "probe", state["chat_url"], proof, time.time())
            reserved = dict(pending, ack_probe=row)
            atomic_json(path, reserved, max_bytes=CONTROL_RECORD_BYTES)

        _pre_dispatch(state_dir, paths, receipts, write, original=pending)

    try:
        browser_runtime.send_message(
            target, prompt, wait_for_response=False, expected_chat_url=state["chat_url"],
            required_route=state["dispatch"]["required_route"], before_dispatch=persist_probe, evidence=proof,
            before_press=lambda: _before_press(repo, state_dir, paths, receipts, reserved, guard),
            verify_reservation=True,
        )
    except Exception as exc:
        raise BrowserSubmissionUncertain(
            "Read-only receipt reconciliation outcome is uncertain; never replay"
        ) from exc
    raise BrowserSubmissionUncertain("Awaiting one read-only receipt acknowledgment")


def _reconcile_uncertain_delivery(repo: Path, state_dir: Path, state: dict[str, Any], *,
                                   agent: Agent | None = None, reuse_only: bool = False) -> int:
    """A possibly-sent message must never be automatically submitted twice."""
    ids = state["request_ids"]
    if (not 1 <= len(ids) <= 20
            or any(not isinstance(rid, str) or not _valid_receipt_id(rid) for rid in ids)
            or len(set(ids)) != len(ids)
            or state.get("batch_marker") != marker_for(ids)
            or not isinstance(state.get("receipt_fingerprints"), dict)
            or set(state["receipt_fingerprints"]) != set(ids)):
        raise BrowserSubmissionUncertain("incomplete browser batch identity; manual reconciliation required")
    paths = [_browser_outbox_dir(state_dir) / f"{rid}.json" for rid in ids]
    expected = state["receipt_fingerprints"]
    delivered = _delivered_receipts(state_dir)
    if all(expected[rid] and delivered.get(rid) == expected[rid] for rid in ids):
        _acknowledge_uncertain_batch(state_dir, paths, repo=repo)
        return len(paths)
    if any(not p.exists() for p in paths):
        raise BrowserSubmissionUncertain("uncertain browser delivery was modified outside reconciliation")
    receipts = [_read_outbox(path) for path in paths]
    for rid, receipt in zip(ids, receipts):
        if rid != receipt.get("request_id") or expected[rid] != _receipt_fingerprint(receipt):
            raise BrowserSubmissionUncertain("browser receipt changed after dispatch")
        _match_terminal(state_dir, receipt)

    source, mode = _confirmation_source(repo, receipts, state)
    probe_started = mode == "probe"
    target = None
    if source is not None:
        generation = _delivery_generation(repo, agent)
        port = browser_runtime.running_port() if reuse_only else int(ensure_browser_running(verify_auth=True)["port"])
        if port is not None:
            target = browser_runtime._find_chatgpt_target(port, state["chat_url"])
    if target is not None:
        confirmation = receipt_proof.stable_reply(repo, target, receipts, source, mode)
        if confirmation is not None:
            _acknowledge_uncertain_batch(state_dir, paths, repo=repo, confirmation=confirmation)
            return len(paths)
    age = time.time() - state["first_seen_epoch"]
    if age >= 300:
        if (not probe_started and target is not None
                and state["dispatch"].get("authority_sha256") == request_fingerprint(generation)):
            snapshot = browser_runtime._assistant_snapshot(target)
            if snapshot.get("busy") is False and snapshot.get("url") == state["chat_url"]:
                _start_probe(repo, state_dir, state, paths, receipts, target, agent, generation)
        incident = state_dir / "incidents" / "browser-submission-unacknowledged.json"
        if not incident.exists():
            atomic_json(incident, {
                "schema_version": 1,
                "kind": "browser_submission_unacknowledged",
                "first_seen_epoch": state["first_seen_epoch"],
                "request_ids": ids,
                "action": "Inspect the exact bound ChatGPT conversation; do not replay until delivery is conclusively resolved",
            })
    raise BrowserSubmissionUncertain("Awaiting a stable acknowledgment to the reserved receipt turn")


def _drain_browser_outbox_locked(repo: Path, state_dir: Path, *, agent: Agent | None = None,
                                  reuse_only: bool = False) -> int:
    uncertain = _read_uncertain_delivery(state_dir)
    if uncertain:
        return _reconcile_uncertain_delivery(repo, state_dir, uncertain, agent=agent, reuse_only=reuse_only)
    paths = _check_unreserved_outbox(state_dir)
    if not paths:
        _record_browser_state(state_dir, "ready")
        return 0

    receipts = [_read_outbox(path) for path in paths]
    ids = [str(r.get("request_id") or "") for r in receipts]
    if any(rid != path.stem or not _valid_receipt_id(rid) for rid, path in zip(ids, paths)):
        raise BrowserSubmissionUncertain("browser outbox item does not match its request ID")
    for receipt in receipts:
        _match_terminal(state_dir, receipt)
    token = token_hex(16)
    generation = _delivery_generation(repo, agent)
    guard = _delivery_guard(repo, state_dir, agent, receipts, generation)
    dispatch = {"authority_sha256": request_fingerprint(generation)}
    reserved = None
    journal = _uncertain_delivery_path(state_dir)

    def poll_head(control: Path, branch: str, remote: str) -> str | None:
        if (agent is None or agent.stop_requested or agent.repo != repo or agent.state_dir != state_dir
                or agent.control_worktree != control or agent.branch != branch or agent.remote != remote):
            return None
        guard()
        return agent.synced_control_head()

    def before_open(chat_url: str) -> None:
        def reserve() -> None:
            guard()
            wakes.reserve_target(state_dir, str(repo.resolve()), generation[0], chat_url)

        _pre_dispatch(state_dir, paths, receipts, reserve)

    def before_press() -> bool:
        return _before_press(repo, state_dir, paths, receipts, reserved, guard)

    def record_dispatch(chat_url: str) -> None:
        def write() -> None:
            nonlocal reserved
            guard()
            if agent is not None and agent.branch != dispatch.get("control_branch"):
                raise BrowserError("receipt control branch changed before dispatch")
            reserved = receipt_proof.reservation(repo, receipts, token, "notification", chat_url, dispatch, time.time())
            reserve_bytes(journal, canonical_json(reserved) + b"\n")

        _pre_dispatch(state_dir, paths, receipts, write)

    try:
        outcome = notify_receipts(repo, receipts, before_dispatch=record_dispatch, before_open=before_open,
                                  before_press=before_press, reservation_id=token, evidence=dispatch,
                                  poll_head=poll_head, reuse_only=reuse_only)
    except BrowserError as exc:
        if not journal.exists() and (
            isinstance(exc, BrowserAuthRequired)
            or "ChatGPT is still generating; retry delivery later" in str(exc)
        ):
            _record_browser_state(state_dir, "recovering", error=str(exc))
            if isinstance(exc, BrowserAuthRequired):
                raise
            return 0
        raise
    if not journal.exists():
        reserve_bytes(journal, canonical_json({
            "schema_version": 2, "state": "unverified", "request_ids": ids, "batch_marker": marker_for(ids),
            "receipt_fingerprints": {rid: _receipt_fingerprint(r) for rid, r in zip(ids, receipts)},
            "reason": "no matching dispatch evidence",
        }) + b"\n")
    if not isinstance(outcome, dict) or outcome.get("response") != "submitted":
        raise BrowserSubmissionUncertain("Visible receipt text lacks a verified matching reservation")
    raise BrowserSubmissionUncertain("Receipt submitted but its corresponding answer is not yet verified")


def _browser_tick(agent: Agent, repo: Path, state_dir: Path, *, continuous: bool) -> float:
    try:
        delivered = _drain_browser_outbox(repo, state_dir, agent=agent)
        if continuous and not delivered and not _pending_outbox(state_dir):
            check_liveness(repo, agent.control_worktree, state_dir, agent=agent)
        return 3.0 if delivered else 30.0
    except Exception as exc:
        state = "recovering"
        if isinstance(exc, BrowserSubmissionUncertain):
            state = "submission_uncertain"
        elif isinstance(exc, cdp.CdpTimeoutError):
            state = "browser_unresponsive"
        elif isinstance(exc, BrowserAuthRequired):
            state = "auth_required"
        _record_browser_state(state_dir, state, error=f"{type(exc).__name__}: {exc}")
        if not continuous:
            print(f"do-again browser delivery pending ({state}). Inspect browser status.", file=sys.stderr)
        return 60.0 if state == "auth_required" else 15.0


def _browser_monitor(*, agent: Agent, repo: Path, state_dir: Path,
                     stop_event: threading.Event, work_event: threading.Event) -> None:
    while not stop_event.is_set():
        work_event.wait(_browser_tick(agent, repo, state_dir, continuous=True))
        work_event.clear()


def main(argv: list[str] | None = None, *, worker_only: bool = False) -> int:
    args = parse_args(argv, worker_only=worker_only)
    repo = Path(args.repo).resolve()
    scope = getattr(args, "reviewed_read_canary", None)
    try:
        if scope is None:
            admission.require_active(repo, timeout=3.0)
        else:
            admission.require_active(repo, timeout=3.0, canary=tuple(scope))
    except OperatorError:
        if scope is not None:
            return 2
        raise
    from . import canary
    state_dir = Path(args.state_dir).resolve()
    layout = runtime_layout(repo)
    if scope is not None:
        return canary.run(args, layout)
    if canary.reserved(state_dir) or (isinstance(layout.state_dir, Path) and canary.reserved(layout.state_dir)):
        return 2
    if layout.embedded_chat:
        raise OperatorError("embedded Chat projects cannot run an ordinary daemon")
    if not layout.browser_enabled:
        return _serve(args, layout, state_dir)
    if worker_only:
        raise OperatorError("the standalone worker cannot bypass the configured browser monitor")
    if (Path(args.control_worktree).resolve() != layout.control_worktree or state_dir != layout.state_dir
            or args.branch != layout.branch or args.remote != layout.remote
            or Path(args.policy).absolute() != layout.policy_path):
        raise OperatorError("browser monitor requires the configured control checkout, state, branch, remote and policy")
    state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    with exclusive_guard(state_dir / "browser_monitor.lock", time.monotonic()) as acquired:
        if not acquired:
            raise OperatorError("a browser monitor already owns this project")
        if browser_lease_pid(layout) is not None:
            raise OperatorError("a previous browser monitor still owns this project")
        return _serve(args, layout, state_dir)


def _serve(args: argparse.Namespace, layout: RuntimeLayout, state_dir: Path) -> int:
    repo, browser_enabled = layout.repo, layout.browser_enabled
    browser_monitor_stop = threading.Event()
    browser_work = threading.Event()
    browser_thread: threading.Thread | None = None

    def receipt_callback(receipt: dict[str, Any]) -> None:
        if _queue_receipt(state_dir, receipt, repo=repo) is None:
            return
        _record_browser_state(state_dir, "queued")
        browser_work.set()

    agent = Agent(
        repo=repo,
        control_worktree=Path(args.control_worktree),
        branch=args.branch,
        remote=args.remote,
        policy_path=Path(args.policy),
        state_dir=state_dir,
        receipt_callback=receipt_callback if browser_enabled else None,
    )

    def stop_handler(signum: int, frame: Any) -> None:
        agent.stop_requested = True
        browser_monitor_stop.set()
        browser_work.set()

    signal.signal(signal.SIGTERM, stop_handler)
    signal.signal(signal.SIGINT, stop_handler)

    leased = False
    try:
        if browser_enabled and not args.once:
            activate_project(repo)
            leased = True
            monitor = threading.Thread(
                target=_browser_monitor, name="do-again-browser-monitor", daemon=True,
                kwargs=dict(agent=agent, repo=repo, state_dir=state_dir,
                            stop_event=browser_monitor_stop, work_event=browser_work),
            )
            monitor.start()
            browser_thread = monitor
        result = agent.run(once=args.once)
        if (browser_enabled and args.once and not browser_monitor_stop.is_set()
                and (_pending_outbox(state_dir) or _read_uncertain_delivery(state_dir))):
            if browser_lease_pid(layout) is not None:
                raise OperatorError("browser owner changed during the supervised pass")
            activate_project(repo)
            leased = True
            _browser_tick(agent, repo, state_dir, continuous=False)
        return result
    finally:
        stop_handler(0, None)
        if browser_thread is not None:
            browser_thread.join(timeout=2.0)
        if leased:
            try:
                if browser_lease_pid(layout) != os.getpid():
                    raise OperatorError("browser lease changed during shutdown")
                deactivate_project(repo)
                stop_if_unused()
            except Exception as exc:
                print(f"do-again browser cleanup needs inspection ({type(exc).__name__})", file=sys.stderr)


if __name__ == "__main__":
    raise SystemExit(main())

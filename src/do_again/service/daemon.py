from __future__ import annotations

import argparse
from secrets import token_hex
import re
import signal
import time
import sys
import threading
from pathlib import Path
from typing import Any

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
from ..core.control import CONTROL_RECORD_BYTES, LEDGER_RECORD_BYTES, read_journal
from ..core.persistence import reserve_bytes, sync_directory
from ..core.schema import OperatorError, atomic_json, canonical_json, request_fingerprint, utc_now
from ..browser import cdp
from ..browser.errors import BrowserSubmissionUncertain
from ..browser.notifications import challenge, marker_for
from ..browser import runtime as browser_runtime
from ..browser.runtime import _file_lock
from .runtime import runtime_layout
from .liveness import check_liveness
from . import receipt_proof
from ..supervisor import admission


DELIVERY_HISTORY_BYTES = 64 * CONTROL_RECORD_BYTES


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    parser.add_argument("--repo", required=True)
    parser.add_argument("--control-worktree", required=True)
    parser.add_argument("--branch", default="operator-control")
    parser.add_argument("--remote", default="origin")
    parser.add_argument("--policy", required=True)
    parser.add_argument("--state-dir", required=True)
    parser.add_argument("--once", action="store_true")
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
    pending = len(list(outbox.glob("*.json"))) if outbox.is_dir() else 0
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


def _valid_receipt_id(request_id: str) -> bool:
    return bool(re.fullmatch(r"[A-Za-z0-9._-]{1,160}", request_id)) and request_id not in {".", ".."}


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


def _queue_receipt(state_dir: Path, receipt: dict[str, Any], *, repo: Path | None = None) -> Path | None:
    request_id = str(receipt.get("request_id") or "")
    if not _valid_receipt_id(request_id):
        raise BrowserError("cannot queue browser receipt with invalid request_id")
    fingerprint = _receipt_fingerprint(receipt)
    with _file_lock(state_dir / "browser_outbox.lock", timeout=30.0):
        hold = state_dir / "browser_delivery_holds" / (request_id + ".json")
        if hold.exists() or hold.is_symlink() or hold.parent.is_symlink():
            raise BrowserSubmissionUncertain("delivery confirmation requires independent reconciliation")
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
    if not outbox.is_dir():
        return []
    return sorted(outbox.glob("*.json"), key=lambda path: (path.stat().st_mtime_ns, path.name))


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


def _drain_browser_outbox(repo: Path, state_dir: Path, *, agent: Agent | None = None) -> int:
    with _file_lock(state_dir / "browser_delivery.lock", timeout=600.0):
        return _drain_browser_outbox_locked(repo, state_dir, agent=agent)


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
            hold = state_dir / "browser_delivery_holds" / path.name
            if hold.exists() or hold.is_symlink() or hold.parent.is_symlink():
                raise BrowserSubmissionUncertain("cannot replay unresolved delivery")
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
            _match_terminal(state_dir, receipt)
        delivered = _delivered_receipts(state_dir)
        if any(path.stem in delivered for path in paths):
            raise BrowserSubmissionUncertain("receipt was already recorded")
        write()


def _start_probe(repo: Path, state_dir: Path, state: dict, paths: list[Path],
                 receipts: list[dict], target) -> None:
    token = token_hex(16)
    branch = state["dispatch"]["control_branch"]
    prompt, _ = challenge(receipts, branch, token, "probe")
    proof = {"control_branch": branch}
    pending = dict(state, ack_probe_token=token, ack_probe_phase="uncertain")
    path = _uncertain_delivery_path(state_dir)
    _pre_dispatch(state_dir, paths, receipts, lambda: atomic_json(path, pending, max_bytes=CONTROL_RECORD_BYTES),
                  original=state)

    def persist_probe() -> None:
        def write() -> None:
            admission.require_active(repo, timeout=3.0)
            receipt_proof.validate(repo, receipts, state, "notification")
            if proof.get("observed_route") != state["dispatch"]["observed_route"]:
                raise BrowserSubmissionUncertain("probe route differs from the original")
            row = receipt_proof.reservation(repo, receipts, token, "probe", state["chat_url"], proof, time.time())
            atomic_json(path, dict(pending, ack_probe=row), max_bytes=CONTROL_RECORD_BYTES)

        _pre_dispatch(state_dir, paths, receipts, write, original=pending)

    try:
        browser_runtime.send_message(
            target, prompt, wait_for_response=False, expected_chat_url=state["chat_url"],
            required_route=state["dispatch"]["required_route"], before_dispatch=persist_probe, evidence=proof,
            verify_reservation=True,
        )
    except Exception as exc:
        raise BrowserSubmissionUncertain(
            "Read-only receipt reconciliation outcome is uncertain; never replay"
        ) from exc
    raise BrowserSubmissionUncertain("Awaiting one read-only receipt acknowledgment")


def _reconcile_uncertain_delivery(repo: Path, state_dir: Path, state: dict[str, Any]) -> int:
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
    admission.require_active(repo, timeout=3.0)
    activate_project(repo)
    session = ensure_browser_running(verify_auth=True)
    target = browser_runtime._find_chatgpt_target(int(session["port"]), state["chat_url"])
    if target is not None and source is not None:
        confirmation = receipt_proof.stable_reply(repo, target, receipts, source, mode)
        if confirmation is not None:
            _acknowledge_uncertain_batch(state_dir, paths, repo=repo, confirmation=confirmation)
            return len(paths)
    age = time.time() - state["first_seen_epoch"]
    if age >= 300:
        if not probe_started and target is not None:
            snapshot = browser_runtime._assistant_snapshot(target)
            if snapshot.get("busy") is False and snapshot.get("url") == state["chat_url"]:
                _start_probe(repo, state_dir, state, paths, receipts, target)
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


def _drain_browser_outbox_locked(repo: Path, state_dir: Path, *, agent: Agent | None = None) -> int:
    uncertain = _read_uncertain_delivery(state_dir)
    if uncertain:
        return _reconcile_uncertain_delivery(repo, state_dir, uncertain)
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
    dispatch = {}
    journal = _uncertain_delivery_path(state_dir)

    def poll_head(control: Path, branch: str, remote: str) -> str | None:
        if (agent is None or agent.stop_requested or agent.repo != repo or agent.state_dir != state_dir
                or agent.control_worktree != control or agent.branch != branch or agent.remote != remote):
            return None
        admission.require_active(repo, timeout=3.0)
        return agent.synced_control_head()

    def record_dispatch(chat_url: str) -> None:
        def write() -> None:
            admission.require_active(repo, timeout=3.0)
            row = receipt_proof.reservation(repo, receipts, token, "notification", chat_url, dispatch, time.time())
            reserve_bytes(journal, canonical_json(row) + b"\n")

        _pre_dispatch(state_dir, paths, receipts, write)

    admission.require_active(repo, timeout=3.0)
    activate_project(repo)
    ensure_browser_running(verify_auth=True)
    try:
        outcome = notify_receipts(repo, receipts, before_dispatch=record_dispatch,
                                  reservation_id=token, evidence=dispatch, poll_head=poll_head)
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


def _browser_monitor(
    *,
    agent: Agent,
    repo: Path,
    state_dir: Path,
    stop_event: threading.Event,
    work_event: threading.Event,
) -> None:
    while not stop_event.is_set():
        try:
            delivered = _drain_browser_outbox(repo, state_dir, agent=agent)
            if not delivered and not _pending_outbox(state_dir):
                check_liveness(repo, agent.control_worktree, state_dir, agent=agent)
            delay = 3.0 if delivered else 30.0
        except BrowserSubmissionUncertain as exc:
            _record_browser_state(state_dir, "submission_uncertain", error=str(exc))
            delay = 15.0
        except cdp.CdpTimeoutError as exc:
            _record_browser_state(state_dir, "browser_unresponsive", error=str(exc))
            delay = 15.0
        except BrowserAuthRequired as exc:
            _record_browser_state(state_dir, "auth_required", error=str(exc))
            delay = 60.0
        except BrowserError as exc:
            _record_browser_state(state_dir, "recovering", error=str(exc))
            delay = 15.0
        except Exception as exc:
            _record_browser_state(
                state_dir,
                "recovering",
                error=f"{type(exc).__name__}: {exc}",
            )
            delay = 15.0

        work_event.wait(delay)
        work_event.clear()


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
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
    browser_enabled = layout.browser_enabled
    if browser_enabled and not args.once and (
        Path(args.control_worktree).resolve() != layout.control_worktree
        or state_dir != layout.state_dir or args.branch != layout.branch or args.remote != layout.remote
    ):
        raise OperatorError("browser monitor requires the configured control checkout, state, branch and remote")

    browser_monitor_stop = threading.Event()
    browser_work = threading.Event()
    browser_thread: threading.Thread | None = None

    def receipt_callback(receipt: dict[str, Any]) -> None:
        if not browser_enabled:
            return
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

    if browser_enabled:
        activate_project(repo)
        _record_browser_state(state_dir, "starting")
        try:
            ensure_browser_running(verify_auth=True)
            _record_browser_state(state_dir, "ready")
        except BrowserAuthRequired as exc:
            _record_browser_state(state_dir, "auth_required", error=str(exc))
            print(
                "do-again browser authentication requires interaction; "
                "run do-again setup in the project to re-authenticate.",
                file=sys.stderr,
                flush=True,
            )
        except BrowserError as exc:
            _record_browser_state(state_dir, "recovering", error=str(exc))
            print(
                f"do-again browser unavailable; background recovery will continue: {exc}",
                file=sys.stderr,
                flush=True,
            )

        browser_thread = threading.Thread(
            target=_browser_monitor,
            kwargs={
                "agent": agent,
                "repo": repo,
                "state_dir": state_dir,
                "stop_event": browser_monitor_stop,
                "work_event": browser_work,
            },
            name="do-again-browser-monitor",
            daemon=True,
        )
        if not args.once:
            browser_thread.start()
        else:
            browser_thread = None

    def stop_handler(signum: int, frame: Any) -> None:
        agent.stop_requested = True
        browser_monitor_stop.set()
        browser_work.set()

    signal.signal(signal.SIGTERM, stop_handler)
    signal.signal(signal.SIGINT, stop_handler)

    try:
        result = agent.run(once=args.once)
        if browser_enabled and args.once and _pending_outbox(state_dir):
            try:
                _drain_browser_outbox(repo, state_dir, agent=agent)
            except Exception:
                pass
        return result
    finally:
        agent.stop_requested = True
        browser_monitor_stop.set()
        browser_work.set()
        if browser_thread is not None:
            browser_thread.join(timeout=2.0)
        if browser_enabled:
            try:
                deactivate_project(repo)
                stop_if_unused()
            except Exception:
                pass


if __name__ == "__main__":
    raise SystemExit(main())

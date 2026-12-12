from __future__ import annotations

import argparse
import json
import hashlib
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
    notify_receipt,
    notify_receipts,
    stop_if_unused,
)
from ..core.agent import Agent
from ..core.schema import atomic_json, utc_now
from ..browser import cdp
from ..browser.errors import BrowserSubmissionUncertain
from ..browser import runtime as browser_runtime
from ..browser.runtime import _file_lock
from .runtime import runtime_layout
from .liveness import check_liveness


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    parser.add_argument("--repo", required=True)
    parser.add_argument("--control-worktree", required=True)
    parser.add_argument("--branch", default="operator-control")
    parser.add_argument("--remote", default="origin")
    parser.add_argument("--policy", required=True)
    parser.add_argument("--state-dir", required=True)
    parser.add_argument("--once", action="store_true")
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
    payload = json.dumps(receipt, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _delivered_receipts(state_dir: Path) -> dict[str, str]:
    path = state_dir / "browser_deliveries.json"
    if not path.exists():
        return {}
    value = _read_outbox(path)
    receipts = value.get("receipts")
    if value.get("schema_version") != 1 or not isinstance(receipts, dict) or any(
        not isinstance(key, str)
        or not isinstance(fingerprint, str)
        or not re.fullmatch(r"[0-9a-f]{64}", fingerprint)
        for key, fingerprint in receipts.items()
    ):
        raise BrowserError("invalid durable browser delivery record")
    return receipts


def _valid_receipt_id(request_id: str) -> bool:
    return bool(re.fullmatch(r"[A-Za-z0-9._-]{1,160}", request_id)) and request_id not in {".", ".."}


def _queue_receipt(state_dir: Path, receipt: dict[str, Any]) -> Path | None:
    request_id = str(receipt.get("request_id") or "")
    if not _valid_receipt_id(request_id):
        raise BrowserError("cannot queue browser receipt with invalid request_id")
    fingerprint = _receipt_fingerprint(receipt)
    with _file_lock(state_dir / "browser_outbox.lock", timeout=30.0):
        delivered = _delivered_receipts(state_dir).get(request_id)
        if delivered is not None:
            if delivered != fingerprint:
                raise BrowserError("browser receipt conflicts with its delivered content")
            return None
        outbox = _browser_outbox_dir(state_dir)
        outbox.mkdir(parents=True, exist_ok=True)
        path = outbox / f"{request_id}.json"
        if path.exists():
            if _receipt_fingerprint(_read_outbox(path)) != fingerprint:
                raise BrowserError("browser receipt conflicts with its queued content")
            return path
        atomic_json(path, receipt)
        return path


def _pending_outbox(state_dir: Path) -> list[Path]:
    outbox = _browser_outbox_dir(state_dir)
    if not outbox.is_dir():
        return []
    return sorted(outbox.glob("*.json"), key=lambda path: (path.stat().st_mtime_ns, path.name))


def _read_outbox(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise BrowserError(f"invalid browser outbox item {path}: {exc}") from exc
    if not isinstance(value, dict):
        raise BrowserError(f"browser outbox item must be an object: {path}")
    return value


def _drain_browser_outbox(repo: Path, state_dir: Path) -> int:
    with _file_lock(state_dir / "browser_delivery.lock", timeout=600.0):
        return _drain_browser_outbox_locked(repo, state_dir)


def _uncertain_delivery_path(state_dir: Path) -> Path:
    return state_dir / "browser_submission_uncertain.json"


def _read_uncertain_delivery(state_dir: Path) -> dict[str, Any]:
    try:
        value = json.loads(_uncertain_delivery_path(state_dir).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    if not isinstance(value, dict) or not isinstance(value.get("request_ids"), list):
        raise BrowserError("invalid durable browser submission uncertainty record")
    return value


def _acknowledge_uncertain_batch(
    state_dir: Path, paths: list[Path], *, probe_confirmed: bool = False
) -> None:
    with _file_lock(state_dir / "browser_outbox.lock", timeout=30.0):
        state = _read_uncertain_delivery(state_dir)
        expected = state.get("receipt_fingerprints") or {}
        delivered = _delivered_receipts(state_dir)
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
        if probe_confirmed:
            state["confirmation"] = {
                "kind": "bound_read_only_probe",
                "dispatch": state["ack_probe_dispatch"],
                "reply_sha256": hashlib.sha256(state["ack_probe_token"].encode()).hexdigest(),
            }
        if state and (probe_confirmed or state.get("receipt_fingerprints") != fingerprints):
            state["receipt_fingerprints"] = fingerprints
            atomic_json(_uncertain_delivery_path(state_dir), state)
        delivered.update(fingerprints)
        atomic_json(state_dir / "browser_deliveries.json", {
            "schema_version": 1,
            "receipts": delivered,
            "last_dispatch": state.get("dispatch"),
            "last_confirmation": state.get("confirmation", {"kind": "receipt_marker"}),
        })
        for path in paths:
            path.unlink(missing_ok=True)
        _uncertain_delivery_path(state_dir).unlink(missing_ok=True)
    _record_browser_state(state_dir, "queued" if _pending_outbox(state_dir) else "ready")


def _prune_delivered_outbox(state_dir: Path) -> int:
    removed = 0
    with _file_lock(state_dir / "browser_outbox.lock", timeout=30.0):
        delivered = _delivered_receipts(state_dir)
        for path in _pending_outbox(state_dir):
            fingerprint = delivered.get(path.stem)
            if fingerprint is None:
                continue
            if _receipt_fingerprint(_read_outbox(path)) != fingerprint:
                raise BrowserError("browser receipt conflicts with its delivered content")
            path.unlink()
            removed += 1
    return removed


def _ack_probe(state: dict[str, Any], branch: str) -> tuple[str, str]:
    binding = {key: state[key] for key in (
        "chat_url", "batch_marker", "first_seen_epoch", "receipt_fingerprints"
    )}
    token = "DO_AGAIN_RECEIPT_ACK token=" + _receipt_fingerprint(dict(binding, branch=branch))[:24]
    prompt = (
        "READ-ONLY DELIVERY RECONCILIATION. A previously attempted receipt "
        "notification may or may not have been delivered. Do not repeat any "
        "prior actions, create Do Again requests, submit job applications, "
        "or modify files in this turn. Inspect the durable receipt(s) on "
        + branch + ": " + ", ".join(state["request_ids"]) + ". "
        "Acknowledge that you have checked their current terminal states "
        "by replying with exactly " + token + " and nothing else. "
        "The daemon will then independently continue its existing goal."
    )
    return token, prompt


def _probe_confirmed(target, state, branch, required_route) -> bool:
    # Old intents without pre-gesture proof stay unresolved. Never probe twice.
    proof = state.get("ack_probe_dispatch") or {}
    prior = proof.get("prior_user_turns") if isinstance(proof, dict) else None
    if type(prior) is not int or prior < 0:
        return False
    token, prompt = _ack_probe(state, branch)
    if (state.get("ack_probe_token") != token
            or proof.get("prompt_sha256") != hashlib.sha256(prompt.encode()).hexdigest()):
        return False
    try:
        browser_runtime.check_destination(state["chat_url"], proof.get("chat_url", ""))
        for sample in range(2):
            if sample:
                time.sleep(1)
            answer = browser_runtime._answer_state(target, prompt, prior + 1)
            browser_runtime.check_destination(state["chat_url"], answer.get("url", ""))
            if (answer.get("busy") is not False or answer.get("following") != 1
                    or browser_runtime._normalize_assistant_text(answer.get("latest")) != token
                    or browser_runtime.observe_route(answer, required_route) != proof.get("observed_route")):
                return False
    except BrowserError:
        return False
    return True


def _reconcile_uncertain_delivery(repo: Path, state_dir: Path, state: dict[str, Any]) -> int:
    """A possibly-sent message must never be automatically submitted twice."""
    ids = state["request_ids"]
    if (not 1 <= len(ids) <= 20
            or any(not isinstance(rid, str) or not _valid_receipt_id(rid) for rid in ids)
            or len(set(ids)) != len(ids)
            or state.get("batch_marker") != "DO_AGAIN_RECEIPTS_READY request_ids=" + ",".join(ids)
            or not isinstance(state.get("receipt_fingerprints"), dict)
            or set(state["receipt_fingerprints"]) != set(ids)):
        raise BrowserSubmissionUncertain("incomplete browser batch identity; manual reconciliation required")
    paths = [_browser_outbox_dir(state_dir) / f"{rid}.json" for rid in ids]
    expected = state.get("receipt_fingerprints") or {}
    delivered = _delivered_receipts(state_dir)
    if ids and all(expected.get(rid) and delivered.get(rid) == expected[rid] for rid in ids):
        _acknowledge_uncertain_batch(state_dir, paths)
        return len(paths)
    if any(not p.exists() for p in paths):
        raise BrowserSubmissionUncertain(
            "Uncertain browser delivery was modified outside reconciliation; inspect the bound chat and outbox"
        )
    for path in paths:
        if expected[path.stem] != _receipt_fingerprint(_read_outbox(path)):
            raise BrowserSubmissionUncertain("browser receipt changed after dispatch")
    record = browser_runtime.project_record(repo)
    chat_url = str(record.get("chat_url") or "")
    if not browser_runtime._chat_id(chat_url) or chat_url != str(state.get("chat_url") or ""):
        raise BrowserSubmissionUncertain(
            "Uncertain browser receipt is bound to a different conversation; manual reconciliation required"
        )
    activate_project(repo)
    session = ensure_browser_running(verify_auth=True)
    target = browser_runtime._find_chatgpt_target(int(session["port"]), chat_url)
    if target is not None and browser_runtime._page_contains(target, str(state["batch_marker"])):
        # Exact original user-message evidence; never resubmit it.
        _acknowledge_uncertain_batch(state_dir, paths)
        return len(paths)
    age = time.time() - float(state.get("first_seen_epoch", time.time()))
    branch = str(record.get("control_branch", "operator-control"))
    required_route = browser_runtime.project_route(repo)
    dispatch = state.get("dispatch") or {}
    if (not isinstance(dispatch, dict) or dispatch.get("control_branch") != branch
            or "required_route" not in dispatch
            or dispatch["required_route"] != required_route):
        raise BrowserSubmissionUncertain("unverified project branch or Chat route during reconciliation")
    if any(key.startswith("ack_probe_") for key in state):
        if target is not None and _probe_confirmed(target, state, branch, required_route):
            _acknowledge_uncertain_batch(state_dir, paths, probe_confirmed=True)
            return len(paths)
    elif age >= 300 and target is not None:
        snapshot = browser_runtime._assistant_snapshot(target)
        if snapshot.get("busy") is False and snapshot.get("url") == chat_url:
            # Reserve the sole read-only probe before any browser interaction.
            # A crash at either boundary cannot grant another attempt.
            token, prompt = _ack_probe(state, branch)
            proof = {}
            state = dict(state, ack_probe_token=token, ack_probe_at=time.time(),
                         ack_probe_phase="uncertain", ack_probe_dispatch=proof)

            def persist_probe() -> None:
                atomic_json(_uncertain_delivery_path(state_dir), state)

            persist_probe()
            try:
                browser_runtime.send_message(
                    target, prompt, wait_for_response=False, expected_chat_url=chat_url,
                    required_route=required_route, before_dispatch=persist_probe, evidence=proof,
                )
            except Exception as exc:
                state["ack_probe_error"] = type(exc).__name__
                atomic_json(_uncertain_delivery_path(state_dir), state)
                raise BrowserSubmissionUncertain(
                    "Read-only receipt reconciliation probe outcome is uncertain; never replay"
                ) from exc
            state["ack_probe_phase"] = "submitted_unverified"
            atomic_json(_uncertain_delivery_path(state_dir), state)
            raise BrowserSubmissionUncertain(
                "Awaiting one-time read-only receipt acknowledgment, without original notification replay"
            )
    if age >= 300:
        incident = state_dir / "incidents" / "browser-submission-unacknowledged.json"
        incident.parent.mkdir(parents=True, exist_ok=True)
        if not incident.exists():
            atomic_json(incident, {
                "schema_version": 1,
                "kind": "browser_submission_unacknowledged",
                "first_seen_epoch": state.get("first_seen_epoch"),
                "request_ids": ids,
                "action": "Inspect the exact bound ChatGPT conversation; do not replay until delivery is conclusively resolved",
            })
    raise BrowserSubmissionUncertain(
        "Browser receipt submission remains uncertain; waiting for exact user-message marker in bound chat"
    )


def _drain_browser_outbox_locked(repo: Path, state_dir: Path) -> int:
    uncertain = _read_uncertain_delivery(state_dir)
    if uncertain:
        return _reconcile_uncertain_delivery(repo, state_dir, uncertain)
    pruned = _prune_delivered_outbox(state_dir)
    paths = _pending_outbox(state_dir)
    if not paths:
        _record_browser_state(state_dir, "ready")
        return pruned

    activate_project(repo)
    ensure_browser_running(verify_auth=True)

    batch_paths = paths[:20]
    receipts = [_read_outbox(path) for path in batch_paths]
    ids = [str(r.get("request_id") or "") for r in receipts]

    if any(rid != path.stem or not _valid_receipt_id(rid) for rid, path in zip(ids, batch_paths)):
        raise BrowserSubmissionUncertain("browser outbox item does not match its request ID")

    dispatch = {}

    def record_dispatch(chat_url: str) -> None:
        atomic_json(_uncertain_delivery_path(state_dir), {
            "schema_version": 1,
            "request_ids": ids,
            "receipt_fingerprints": {
                request_id: _receipt_fingerprint(receipt)
                for request_id, receipt in zip(ids, receipts)
            },
            "batch_marker": "DO_AGAIN_RECEIPTS_READY request_ids=" + ",".join(ids),
            "chat_url": chat_url,
            "dispatch": dispatch,
            "first_seen_epoch": time.time(),
            "state": "dispatching",
        })

    try:
        outcome = notify_receipts(repo, receipts, before_dispatch=record_dispatch, evidence=dispatch)
        if not isinstance(outcome, dict) or outcome.get("response") != "already_delivered":
            # A browser submitted result is just a click, not in-chat proof.
            raise BrowserSubmissionUncertain(
                "Browser submitted receipt batch but its user-message marker is not yet verified"
            )
    except BrowserError as exc:
        if not _uncertain_delivery_path(state_dir).exists() and (
            isinstance(exc, BrowserAuthRequired)
            or "ChatGPT is still generating; retry delivery later" in str(exc)
        ):
            _record_browser_state(state_dir, "recovering", error=str(exc))
            if isinstance(exc, BrowserAuthRequired):
                raise
            return 0
        raise

    _acknowledge_uncertain_batch(state_dir, batch_paths)
    return pruned + len(batch_paths)


def _browser_monitor(
    *,
    repo: Path,
    state_dir: Path,
    stop_event: threading.Event,
    work_event: threading.Event,
) -> None:
    while not stop_event.is_set():
        try:
            delivered = _drain_browser_outbox(repo, state_dir)
            if not delivered and not _pending_outbox(state_dir):
                with _file_lock(state_dir / "browser_delivery.lock", timeout=600.0):
                    check_liveness(repo, runtime_layout(repo).control_worktree, state_dir)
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
    from ..supervisor.admission import require_active
    require_active(repo)
    state_dir = Path(args.state_dir).resolve()
    layout = runtime_layout(repo)
    browser_enabled = layout.browser_enabled

    browser_monitor_stop = threading.Event()
    browser_work = threading.Event()
    browser_thread: threading.Thread | None = None

    def receipt_callback(receipt: dict[str, Any]) -> None:
        if not browser_enabled:
            return
        if _queue_receipt(state_dir, receipt) is None:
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
                _drain_browser_outbox(repo, state_dir)
            except Exception:
                pass
        return result
    finally:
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

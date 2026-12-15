"""Opt-in, one reviewed request and one lifetime browser gesture. No daemon loop."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
import secrets
import sys
import time

from ..browser import runtime as browser
from ..browser.notifications import challenge
from ..core import read_canary
from ..core.persistence import reserve_bytes
from ..core.schema import OperatorError, canonical_json, request_fingerprint
from ..supervisor import admission
from . import receipt_proof
from .canary_agent import CanaryAgent, exact_json, fixture_head, ordinary_file


def reserved(state: Path) -> bool:
    path = state / "read-canary"
    return path.exists() or path.is_symlink()


def _context(agent: CanaryAgent) -> dict:
    agent.executor.check_authority()
    status = agent.executor.status
    record = browser.project_record(agent.repo)
    url = record.get("chat_url", "")
    head = fixture_head(agent.repo)
    remote = agent.require_git("remote", "get-url", agent.remote).strip()
    if (not re.fullmatch("[0-9a-f]{40}", str(status.get("source_sha")))
            or not status.get("goal_revision") or type(status.get("epoch")) is not int
            or status.get("unresolved_executions") != [] or record.get("active")
            or status.get("authority") != {"repo_head": head, "repo_branch": "main"}
            or agent.request["expected"]["repo_head"] != head
            or not browser._chat_id(url) or record.get("repo") != str(agent.repo)
            or record.get("control_branch") != agent.branch or record.get("remote_url") != remote
            or agent.require_git("remote", "get-url", "--push", "--all", agent.remote).strip() != remote
            or browser.project_route(agent.repo) != read_canary.ROUTE):
        raise OperatorError("canary authority, fixture, route or destination is not bound")
    if "fixture" in status:
        from ..supervisor.fixture import sha
        if (remote != read_canary.ORIGIN or agent.branch != read_canary.CONTROL or head != read_canary.HEAD
                or sha(url.encode()) != status["fixture"]["destination_sha256"]
                or ordinary_file(agent.policy_path) != read_canary.POLICY
                or ordinary_file(agent.repo / "do-again.toml") != read_canary.SETTINGS
                or {p.name for p in agent.repo.iterdir()} != {".git", "do-again.toml", read_canary.NAME}):
            raise OperatorError("sealed fixture client binding changed")
    return {
        "schema_version": 1, "request_id": agent.scope[0], "request_fingerprint": agent.scope[1],
        "authority_sha256": request_fingerprint(status), "goal_revision": status["goal_revision"],
        "policy_sha256": hashlib.sha256(ordinary_file(agent.policy_path, 1024 * 1024)).hexdigest(),
        "project": str(agent.repo), "head": head, "branch": agent.branch, "chat_url": url,
        "remote_sha256": hashlib.sha256(remote.encode()).hexdigest(), "source_sha": status["source_sha"],
        "route_sha256": read_canary.SHA256, "control_worktree": str(agent.control_worktree),
    }


def _target(url: str):
    status = browser.browser_status()
    if (status.get("running") is not True or status.get("authenticated") is not True
            or status.get("auth_required") is not False):
        raise OperatorError("canary requires an existing authenticated browser")
    port = status["port"]
    target = browser._find_chatgpt_target(port, url)
    if target is None:
        raise OperatorError("canary requires the existing bound tab")
    target, _ = browser.wait_for_authenticated(port, chat_url=url, target=target, timeout=5.0)
    state = browser._composer_state(target, "")
    browser.check_destination(url, state.get("url", ""))
    browser.observe_route(state, read_canary.ROUTE)
    if (state.get("empty") is not True or state.get("busy") is not False
            or browser._context_limit_warning(target)):
        raise OperatorError("canary target is unavailable")
    return target


def _execute(agent: CanaryAgent, binding: dict) -> dict:
    rid, fingerprint = agent.scope
    agent.sync()
    intent = agent.history / "intent.json"
    started = agent.history / "started.json"
    claim = agent.control_worktree / agent.claim_relative(rid)
    receipt = agent.control_worktree / agent.receipt_relative(rid)
    records = (started, claim, receipt, agent.ledger_path(rid), agent.history / "gesture.json")
    if not intent.exists() and any(path.exists() or path.is_symlink() for path in records):
        raise OperatorError("unowned canary history")
    exact_json(intent, binding)
    if not receipt.exists():
        read_canary.validate(agent.request, rid, fingerprint)
        if started.exists() and agent.local_ledger(rid) is None:
            raise OperatorError("incomplete canary execution")
        if claim.exists() and (agent.local_ledger(rid) or {}).get("state") != "terminal":
            raise OperatorError("indeterminate prior claim")
        _target(binding["chat_url"])
        if agent.run(once=True, only_request=agent.scope) != 0:
            raise OperatorError("scoped canary did not settle")
    result = agent.terminal()
    exact_json(agent.history / "queued.json", {
        "request_fingerprint": fingerprint, "receipt_fingerprint": request_fingerprint(result),
    })
    return result


def _deliver(agent: CanaryAgent, binding: dict, receipt: dict) -> None:
    path = agent.history / "gesture.json"
    confirmed = agent.history / "confirmed.json"
    url = binding["chat_url"]
    if not path.exists():
        if confirmed.exists():
            raise OperatorError("confirmation lacks gesture evidence")
        read_canary.validate(agent.request, *agent.scope)
        target = _target(url)
        token = secrets.token_hex(16)
        prompt, _ = challenge([receipt], agent.branch, token, "canary")
        proof = {"control_branch": agent.branch}
        reserved = None

        def check_binding() -> None:
            if _context(agent) != binding or agent.terminal() != receipt:
                raise OperatorError("canary context changed before dispatch")
            read_canary.validate(agent.request, *agent.scope)

        def reserve() -> None:
            nonlocal reserved
            check_binding()
            row = receipt_proof.reservation(agent.repo, [receipt], token, "canary", url, proof, time.time())
            reserve_bytes(path, canonical_json(row) + b"\n")
            if "fixture" in agent.executor.status:
                agent.executor.reserve_notice(row["reservation_sha256"])
            reserved = row

        def before_press() -> bool:
            if reserved is None or ordinary_file(path) != canonical_json(reserved) + b"\n":
                return False
            check_binding()
            return True

        browser.send_message(target, prompt, wait_for_response=False, expected_chat_url=url,
                             required_route=read_canary.ROUTE, before_dispatch=reserve, evidence=proof,
                             before_press=before_press, verify_reservation=True)
    row = json.loads(ordinary_file(path))
    _, expected = receipt_proof.validate(agent.repo, [receipt], row, "canary")
    result = {"request_fingerprint": agent.scope[1], "receipt_fingerprint": request_fingerprint(receipt),
              "reservation_sha256": row["reservation_sha256"],
              "reply_sha256": hashlib.sha256(expected.encode()).hexdigest()}
    if confirmed.exists():
        saved = json.loads(ordinary_file(confirmed))
        receipt_proof.validate_confirmation(agent.repo, [receipt], row, "canary", saved.get("proof"))
        if saved.get("result") != result:
            raise OperatorError("inconsistent confirmation")
        return
    observed = receipt_proof.stable_reply(agent.repo, _target(url), [receipt], row, "canary")
    if (observed is None or _context(agent) != binding or agent.terminal() != receipt
            or observed.source_sha256 != request_fingerprint(json.loads(ordinary_file(path)))):
        raise OperatorError("missing stable canary acknowledgment")
    exact_json(confirmed, {"result": result, "proof": observed.record})


def run(args, layout) -> int:
    try:
        if (not args.once or not args.reviewed_read_canary or not layout.browser_enabled
                or layout.state_dir != Path(args.state_dir).resolve()
                or layout.control_worktree != Path(args.control_worktree).resolve()
                or layout.policy_path != Path(args.policy).resolve()
                or layout.branch != args.branch or layout.remote != args.remote):
            raise OperatorError("canary requires an explicit reviewed scope in the original layout")
        scope = tuple(args.reviewed_read_canary)
        read_canary.identity(*scope)
        status = admission.require_active(layout.repo, timeout=3.0, canary=scope)
        with browser._file_lock(layout.state_dir / "canary-owner.lock", timeout=1.0):
            agent = CanaryAgent(layout, scope, status)
            if agent.history.is_symlink():
                raise OperatorError("indirect canary history")
            binding = _context(agent)
            receipt = _execute(agent, binding)
            _deliver(agent, binding, receipt)
    except Exception as error:
        print("Read canary unresolved (" + type(error).__name__ + ")", file=sys.stderr)
        return 2
    print("Read canary acknowledgment verified")
    return 0

from __future__ import annotations

import re
from pathlib import Path

from ..browser import runtime
from ..core.schema import OperatorError, atomic_json, request_fingerprint, utc_now
from .isolated_planner import _clean_head, _digest, _dispatch_matches, _execution_context, _require_prior_ack
from .isolated_flow import run_isolated_once
from .isolated_sandbox import (
    _private_state, _sandbox_record, _verified_advance_inputs, _verify_advance_commit, advance_isolated_sandbox,
    create_isolated_sandbox,
)
from ..core.control import read_journal
from .isolated_worker import _load_verified_receipt, create_isolated_worker


def run_isolated_auto(*, source_repo: Path, control_worktree: Path,
                      state_dir: Path, branch: str, image: str,
                      goal: str, files: list[str], test_command: list[str],
                      cycles: int = 3, _guard=None) -> dict:
    if (not isinstance(cycles, int) or isinstance(cycles, bool)
            or not 1 <= cycles <= 10):
        raise OperatorError("isolated autonomous trial allows 1 to 10 bounded cycles")
    if not isinstance(goal, str) or not 1 <= len(goal.strip()) <= 2000:
        raise OperatorError("isolated autonomous goal is invalid")
    if Path(source_repo).is_symlink() or Path(state_dir).is_symlink():
        raise OperatorError("isolated autonomous paths must not be aliases")
    source_repo = Path(source_repo).resolve()
    state_dir = Path(state_dir).resolve()
    _private_state(state_dir)
    with runtime._file_lock(state_dir / "isolated-auto.lock", timeout=5.0):
        return _run_locked(
            source_repo=source_repo, control_worktree=control_worktree,
            state_dir=state_dir, branch=branch, image=image,
            goal=goal, files=files, test_command=test_command,
            cycles=cycles, guard=_guard)


def _result(ledger: dict, request_id: str | None = None) -> dict:
    finished = ledger["state"] == "completed"
    result = {
        "state": "completed_bounded_cycles" if finished else ledger["state"],
        "completed_cycles": ledger["completed_cycles"], "original_repo_modified": False,
        "production_deployed": False, "automatic_merge": False,
    }
    if finished:
        result.update(sandbox_head=ledger["commits"][-1], commits=list(ledger["commits"]))
    else:
        result.update(request_id=request_id)
    return result


def _ledger_state(path, identity):
    if not path.exists() and not path.is_symlink():
        ledger = {
            "schema_version": 2, "identity": identity, "state": "running",
            "completed_cycles": 0, "active_request_id": None, "requests": [],
            "commits": [], "started_at_utc": utc_now().isoformat(),
        }
        atomic_json(path, ledger)
        return ledger
    ledger = read_journal(path, "isolated auto ledger")
    count = ledger.get("completed_cycles")
    active, state = ledger.get("active_request_id"), ledger.get("state")
    if (type(ledger.get("schema_version")) is not int or ledger["schema_version"] != 2
            or request_fingerprint(ledger.get("identity")) != request_fingerprint(identity)
            or type(count) is not int or not 0 <= count <= identity["cycles"]
            or state not in ("planning", "awaiting_receipt", "running", "advancing", "completed",
                             "failed", "model_declared_complete")
            or "active_request_id" not in ledger or (active is not None) != (state == "advancing")
            or (state == "completed" and count != identity["cycles"])
            or (count == identity["cycles"] and state not in ("running", "completed"))
            or any(not isinstance(ledger.get(key), list) or len(ledger[key]) != count
                   or not all(isinstance(item, str) for item in ledger[key])
                   or len(set(ledger[key])) != count for key in ("commits", "requests"))):
        raise OperatorError("isolated auto configuration differs from durable progress")
    return ledger


def _request_path(state_dir, request_id):
    if not isinstance(request_id, str) or not re.fullmatch(r"isolated-[a-f0-9]{24}", request_id):
        raise OperatorError("invalid isolated progress request")
    return state_dir / "planning-intents" / (request_id + ".json")


def _verify_history(agent, marker, ledger):
    identity = ledger["identity"]
    parent = marker["initial_head"]
    for rid, commit in zip(ledger["requests"], ledger["commits"], strict=True):
        _request_path(agent.state_dir, rid)
        patch, digest, intent = _verified_advance_inputs(agent, marker, rid, refresh=False)
        record = read_journal(agent.state_dir / "isolated-advances" / (rid + ".json"), "completed advance")
        actual = _verify_advance_commit(agent.repo, record, patch, digest, rid)
        if (record["state"] != "completed" or actual != commit or patch["source_head"] != parent
                or not _bound_intent(intent, identity, rid, parent)):
            raise OperatorError("isolated progress differs from the verified chain")
        parent = actual
    active = ledger["active_request_id"]
    if active:
        intent = read_journal(_request_path(agent.state_dir, active), "active isolated intent")
        if (active in ledger["requests"] or intent.get("state") != "published"
                or not _bound_intent(intent, identity, active, parent)):
            raise OperatorError("active isolated plan differs from durable progress")
    elif _clean_head(agent.repo) != parent:
        raise OperatorError("private source moved after durable auto progress")
    if ledger["state"] in ("model_declared_complete", "failed", "awaiting_receipt"):
        rid = ledger.get("last_request_id")
        intent = read_journal(_request_path(agent.state_dir, rid), "last isolated intent")
        expected = "goal_complete" if ledger["state"] == "model_declared_complete" else "published"
        if intent.get("state") != expected or not _bound_intent(intent, identity, rid, parent):
            raise OperatorError("terminal isolated plan is unverified")
        if ledger["state"] == "failed":
            receipt = _load_verified_receipt(agent, rid, refresh=False)
            if not receipt or receipt["state"] == "succeeded":
                raise OperatorError("failed isolated outcome lacks confirming evidence")
            _require_prior_ack(agent, intent)


def _bound_intent(intent, identity, rid, parent):
    return (intent.get("request_id") == rid and intent.get("source_head") == parent
            and intent.get("task_sha256") == identity["goal_sha256"]
            and intent.get("execution_context_sha256") == identity["execution_context_sha256"]
            and intent.get("conversation_id") == identity["conversation_id"]
            and intent.get("required_chat_route") == identity["required_chat_route"]
            and _dispatch_matches(intent))


def _run_locked(*, source_repo: Path, control_worktree: Path,
                state_dir: Path, branch: str, image: str, goal: str,
                files: list[str], test_command: list[str], cycles: int, guard=None) -> dict:
    chat = runtime.project_record(source_repo).get("chat_url") or ""
    if not isinstance(chat, str) or not runtime._chat_id(chat):
        raise OperatorError("isolated auto requires a bound project conversation")
    identity = {
        "source_repo": str(source_repo), "branch": branch, "image": image, "cycles": cycles,
        "files": files, "test_command": test_command, "goal_sha256": _digest(goal.strip()),
        "execution_context_sha256": _execution_context(control_worktree, branch, image, source_repo),
        "conversation_id": runtime._chat_id(chat), "required_chat_route": runtime.project_route(source_repo),
    }
    if guard is not None:
        guard()
    ledger_path = state_dir / "isolated-auto.json"
    if not ledger_path.exists() and not ledger_path.is_symlink():
        create_isolated_sandbox(source_repo=source_repo, state_dir=state_dir)
    sandbox, marker = _sandbox_record(state_dir)
    if marker.get("original_repo") != str(source_repo):
        raise OperatorError("isolated state is owned by a different source")
    identity["original_head"] = marker["original_head"]
    identity["initial_head"] = marker["initial_head"]
    ledger = _ledger_state(ledger_path, identity)
    agent = create_isolated_worker(repo=sandbox, control_worktree=control_worktree, state_dir=state_dir,
                                   branch=branch, image=image)
    _verify_history(agent, marker, ledger)
    if ledger["state"] in ("model_declared_complete", "failed", "completed"):
        return _result(ledger, ledger.get("last_request_id"))

    def check_assignment():
        if guard is not None:
            guard()
        runtime.check_project_target(source_repo, chat, identity["required_chat_route"])
        if request_fingerprint(read_journal(ledger_path, "isolated auto ledger")) != request_fingerprint(ledger):
            raise OperatorError("isolated auto ledger changed during the active cycle")

    while ledger["completed_cycles"] < cycles:
        check_assignment()
        request_id = ledger["active_request_id"]
        if request_id is None:
            ledger["state"] = "planning"
            atomic_json(ledger_path, ledger)
            result = run_isolated_once(
                repo=sandbox, chat_repo=source_repo, control_worktree=control_worktree,
                state_dir=state_dir, branch=branch, image=image,
                goal=goal, files=files, test_command=test_command, _guard=check_assignment)
            check_assignment()
            request_id = result["request_id"]
            if result["state"] != "completed":
                ledger.update(state=result["state"], last_request_id=request_id)
                if result["state"] in ("model_declared_complete", "failed"):
                    ledger["finished_at_utc"] = utc_now().isoformat()
                atomic_json(ledger_path, ledger)
                return _result(ledger, request_id)
            ledger.update(active_request_id=request_id, state="advancing")
            atomic_json(ledger_path, ledger)
        check_assignment()
        advanced = advance_isolated_sandbox(agent, request_id=request_id)
        check_assignment()
        if advanced["state"] not in {"advanced", "already_advanced"}:
            raise OperatorError("verified isolated patch did not advance")
        ledger["commits"].append(advanced["sandbox_commit"])
        ledger["requests"].append(request_id)
        ledger.update(completed_cycles=len(ledger["requests"]), active_request_id=None,
                      state="running", updated_at_utc=utc_now().isoformat())
        atomic_json(ledger_path, ledger)
    check_assignment()
    ledger.update(state="completed", finished_at_utc=utc_now().isoformat())
    atomic_json(ledger_path, ledger)
    return _result(ledger)

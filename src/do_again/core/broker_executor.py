"""Agent execution uses the authenticated project broker, never a local fallback."""
from __future__ import annotations

import math
from pathlib import Path
import re
import sys
from typing import Any

from .control import read_journal
from .runner_evidence import broker_report
from .schema import OperatorError, REQUEST_ID_RE, request_fingerprint
from ..supervisor.admission import check_active_status
from ..supervisor.macos_client import broker_request


_PYTHON = ("python", "python3", "python.exe", "py")
_CAPABILITIES = {
    "git_commit": {"paths", "message"},
    "git_publish": {"title", "body"},
    "dependency_install": {"artifact_id"},
}
_SCRIPT_FIELDS = {
    "repo_script": {"cwd", "path", "argv"},
    "scratch_script": {"cwd", "language", "content", "argv"},
    "extended_exec": {"cwd", "argv"},
    "run_tests": {"cwd", "discover", "start_directory", "pattern", "modules"},
}


class BrokerOutcomeUnknown(OperatorError):
    """A dispatched call needs reconciliation under its original identity."""

    def __init__(self, observed: dict):
        super().__init__("Unverified broker completion. Reconcile the original request before further work.")
        self.observed = observed


def _test_request(request: dict) -> bool:
    if request.get("operation") == "run_tests":
        return True
    args = request.get("args")
    argv = args.get("argv") if isinstance(args, dict) else None
    return (request.get("operation") == "extended_exec" and isinstance(argv, list)
            and len(argv) >= 3 and argv[0] in _PYTHON and argv[1:3] == ["-m", "unittest"])


def _authority(status: dict) -> tuple[dict, int]:
    authority, epoch = status.get("authority"), status.get("epoch")
    head = authority.get("repo_head") if isinstance(authority, dict) else None
    if (type(epoch) is not int or epoch < 1 or not isinstance(head, str)
            or not re.fullmatch("[0-9a-f]{40}", head)):
        raise OperatorError("a verified authority epoch and worktree head are required")
    return authority, epoch


def execution_state(payload: dict, request: dict | None = None, fingerprint: str | None = None) -> str:
    """Separate proven completion and known failure from unsafe-to-repeat results."""
    unknown = "blocked_ambiguous_replay"
    if not isinstance(payload, dict) or not isinstance(payload.get("result"), dict):
        return unknown
    operation, result = payload.get("operation"), payload["result"]
    if (not isinstance(operation, str) or request is not None and (
            operation != request.get("operation") or payload.get("request_fingerprint") != fingerprint)):
        return unknown
    if "restart_after_receipt" in result:
        return "failed"
    if operation == "status":
        try:
            check_active_status(result)
            authority, _ = _authority(result)
        except OperatorError:
            return unknown
        if ("returncode" in result or authority != payload.get("authority_before")
                or authority != payload.get("authority_after")):
            return unknown
        return "succeeded"
    if operation == "read_file":
        from . import read_canary
        return "succeeded" if result == read_canary.expected_result(read_canary.DATA) else unknown
    rc = result.get("returncode")
    state = result.get("state")
    if (type(rc) is not int or result.get("timed_out", False) is not False
            or state == "post_dispatch_uncertain"):
        return unknown
    if rc != 0:
        return "failed" if state != "succeeded" else unknown
    if operation in _CAPABILITIES or operation == "git_publication_reconcile":
        if state != "succeeded" or (operation == "git_publication_reconcile"
                                    and result.get("reconciled_read_only") is not True):
            return unknown
    elif operation == "isolated_patch":
        patch = result.get("isolated_patch")
        if not isinstance(patch, dict) or patch.get("state") != "verified_isolated_patch":
            return unknown
    elif operation in _SCRIPT_FIELDS:
        if "state" in result or result.get("timed_out") is not False:
            return unknown
        if _test_request(request or payload) or "test_report" in payload:
            report = broker_report(result)
            if report is None or payload.get("test_report") != report:
                return "failed"
    else:
        return unknown
    return "succeeded"


def execution_policy(path: Path) -> dict:
    """Read one bounded policy snapshot for admission, claims and packet construction."""
    policy = read_journal(path, "execution policy")
    version = policy.get("schema_version", 1)
    if type(version) is not int or version != 1:
        raise OperatorError("unsupported execution policy")
    for name in ("allowed_operations", "repo_script_prefixes", "extended_exec_binaries",
                 "hard_denied_binaries", "git_allowed_subcommands", "python_allowed_modules"):
        items = policy.get(name, [])
        if not isinstance(items, list) or any(not isinstance(s, str) or not s.strip() or "\x00" in s for s in items):
            raise OperatorError(f"invalid policy list {name}")
    for name in ("poll_seconds", "absolute_timeout_seconds", "default_timeout_seconds",
                 "max_request_ttl_seconds", "request_lock_stale_seconds", "max_future_skew_seconds",
                 "max_scratch_script_bytes"):
        number = policy.get(name, 1)
        if (type(number) not in (int, float) or isinstance(number, float) and not math.isfinite(number)
                or number < 0 or number == 0 and name != "max_future_skew_seconds"):
            raise OperatorError(f"invalid policy limit {name}")
    return policy


def _extended(policy: dict, argv: list[str]) -> str:
    if not argv:
        raise OperatorError("extended execution requires argv")
    name, *tail = argv
    if (name not in policy.get("extended_exec_binaries", []) or name in policy.get("hard_denied_binaries", [])
            or "/" in name or "\\" in name or name in ("launchctl", "bash", "zsh", "sh")):
        raise OperatorError("use an approved executable or a typed script request")
    if name in _PYTHON:
        if (len(tail) < 2 or tail[0] != "-m" or tail[1] not in policy.get("python_allowed_modules", [])
                or tail[1] not in ("unittest", "py_compile")):
            raise OperatorError("extended Python requires an approved module")
    if name == "git":
        if (not tail or tail[0] not in policy.get("git_allowed_subcommands", [])
                or tail[0] not in ("status", "log", "show", "diff", "rev-parse", "merge-base", "cat-file", "ls-tree")
                or any(arg.startswith(("--force", "--output", "--ext-diff", "--textconv", "--config-env"))
                       or arg in ("-c", "-C") for arg in tail)):
            raise OperatorError("Git needs an approved read subcommand")
    if (name == "find" and {"-delete", "-exec", "-execdir", "-ok", "-okdir"}.intersection(tail)
            or name == "sed" and any(arg.startswith("-i") or arg.startswith("--in-place") for arg in tail)):
        raise OperatorError("unapproved extended command option")
    for value in tail:
        path = Path(value.split("=", 1)[-1])
        if path.anchor or ".." in path.parts:
            raise OperatorError("extended arguments must stay within the assigned tree")
    return name


class BrokerExecutor:
    def __init__(self, *, repo: Path, policy_path: Path, state_dir: Path):
        self.repo = repo.resolve()
        self.policy_path = policy_path.absolute()
        self.policy = execution_policy(self.policy_path)

    def check_authority(self) -> None:
        from ..supervisor.admission import require_active
        require_active(self.repo)

    def execute(self, request: dict[str, Any]) -> dict[str, Any]:
        if sys.platform != "darwin":
            raise OperatorError("native execution boundary unavailable on this platform; no local fallback")
        operation = request["operation"]
        if operation not in self.policy.get("allowed_operations", []):
            raise OperatorError("operation is not allowed")
        before = broker_request(self.repo, {"operation": "status"})
        check_active_status(before)
        actual, epoch = _authority(before)
        for key, value in request.get("expected", {}).items():
            if key not in actual or type(actual[key]) is not type(value) or actual[key] != value:
                raise OperatorError("authority fence cannot be established")
        observed = dict(operation=operation, request_fingerprint=request_fingerprint(request),
                        authority_before=actual, epoch_before=epoch)
        if operation == "status":
            return dict(observed, authority_after=actual, epoch_after=epoch, result=before)
        packet = self._packet(request, before, fingerprint=observed["request_fingerprint"])
        try:
            result = broker_request(self.repo, packet)
            if not isinstance(result, dict):
                raise OperatorError("missing terminal result")
            observed["result"] = result
            if _test_request(request):
                observed["test_report"] = broker_report(result)
            after = broker_request(self.repo, {"operation": "status"})
            observed["authority_after"], observed["epoch_after"] = _authority(after)
            return observed
        except (OperatorError, OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError):
            raise BrokerOutcomeUnknown(observed) from None

    def _packet(self, request: dict, status: dict, *, fingerprint: str | None = None) -> dict:
        operation = request["operation"]
        args = request.get("args", {})
        if not isinstance(args, dict):
            raise OperatorError("invalid operation arguments")
        if operation == "git_publication_reconcile":
            original = args.get("original_request_id")
            if (set(args) != {"original_request_id"} or not isinstance(original, str)
                    or not REQUEST_ID_RE.fullmatch(original)):
                raise OperatorError("publication reconciliation requires one original request identity")
            return {"operation": operation, "request_id": original}
        authority, epoch = _authority(status)
        evidence = dict(request_id=request["request_id"], request_fingerprint=fingerprint or request_fingerprint(request),
                        expected_head=authority["repo_head"], expected_epoch=epoch)
        if operation in _CAPABILITIES:
            if set(args) != _CAPABILITIES[operation]:
                raise OperatorError("unexpected capability arguments")
            return dict(evidence, operation=operation, **args)
        if operation not in _SCRIPT_FIELDS or set(args) - _SCRIPT_FIELDS[operation]:
            raise OperatorError("unsupported operation or script arguments")
        worktree = Path(status["worktree"])
        executables = [Path(value) for value in status["executables"]]

        def runner(name: str) -> str:
            candidates = [p for p in executables if p.name == name]
            if len(candidates) != 1:
                raise OperatorError("no unique supervisor executable")
            return str(candidates[0])

        def relative(value: Any) -> str:
            if not isinstance(value, str) or "\x00" in value:
                raise OperatorError("path must be a string")
            path = Path(value)
            if path.anchor:
                if not path.is_absolute():
                    raise OperatorError("rooted path is outside the project")
                try:
                    path = path.resolve().relative_to(self.repo)
                except ValueError:
                    raise OperatorError("path is outside the project") from None
            if ".." in path.parts:
                raise OperatorError("path escapes the assigned worktree")
            return path.as_posix()

        values = args.get("argv", [])
        if not isinstance(values, list) or not all(isinstance(v, str) and "\x00" not in v for v in values):
            raise OperatorError("argv must be a string list")
        if operation == "scratch_script":
            language, content = args.get("language"), args.get("content")
            limit = min(65536, self.policy.get("max_scratch_script_bytes", 65536))
            if (not isinstance(content, str) or not content.strip() or "\x00" in content
                    or len(content.encode()) > limit):
                raise OperatorError("scratch source is empty or exceeds policy")
            if language == "python":
                argv = [runner("python3"), "-c", content, *values]
            elif language == "bash":
                argv = [runner("bash"), "-c", content, "do-again-scratch", *values]
            else:
                raise OperatorError("scratch language must be python or bash")
        elif operation == "run_tests":
            argv = [runner("python3"), "-m", "unittest"]
            if args.get("discover") is True:
                pattern = args.get("pattern", "test_*.py")
                if ("modules" in args or not isinstance(pattern, str) or not pattern
                        or "/" in pattern or "\\" in pattern or "\x00" in pattern):
                    raise OperatorError("invalid discovery arguments")
                argv += ["discover", "-s", relative(args.get("start_directory", "tests")), "-p", pattern]
            else:
                modules = args.get("modules")
                if (args.get("discover", False) is not False or "start_directory" in args or "pattern" in args
                        or not isinstance(modules, list) or not modules
                        or any(not isinstance(v, str) or not all(t.isidentifier() for t in v.split(".")) for v in modules)):
                    raise OperatorError("test modules must be dotted identifiers")
                argv += modules
        elif operation == "repo_script":
            path = relative(args.get("path", ""))
            if not any(path == p or path.startswith(p.rstrip("/") + "/") for p in self.policy.get("repo_script_prefixes", [])):
                raise OperatorError("repository script path is not approved")
            language = {".py": "python3", ".sh": "bash", ".bash": "bash", ".zsh": "zsh"}.get(Path(path).suffix)
            if language is None:
                raise OperatorError("repository script requires an admitted interpreter")
            argv = [runner(language), str(worktree / path), *values]
        else:
            argv = [runner(_extended(self.policy, values)), *values[1:]]
        timeout = request.get("limits", {}).get("timeout_seconds", self.policy.get("default_timeout_seconds", 120))
        maximum = min(3600, self.policy.get("absolute_timeout_seconds", 3600))
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not 0 < timeout <= maximum:
            raise OperatorError("invalid execution timeout")
        return dict(evidence, operation="execute", argv=argv, cwd=relative(args.get("cwd", ".")),
                    timeout=timeout, expected_authority=request.get("expected", {}))

from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path
import subprocess
import time

from ..browser import runtime
from ..core.control import origin_digest, read_journal, verify_control_checkout
from ..core.persistence import exclusive_guard, reserve_bytes
from ..core.schema import OperatorError, atomic_json, canonical_json, utc_now
from .isolated_auto import run_isolated_auto
from .isolated_cycle import FIXED_TEST_SUITES, IMAGE_RE, _git
from .isolated_cycle import _path
from .runtime import _branch_creation_args


def _read_committed_source(repo: Path, paths: list[str]) -> tuple[str, list[dict]]:
    if (not isinstance(paths, list) or not 1 <= len(paths) <= 5
            or len(set(paths)) != len(paths)):
        raise OperatorError("committed planning requires 1 to 5 distinct source files")
    head = _git(repo, "rev-parse", "HEAD").stdout.decode().strip()
    sources = []
    total = 0
    for requested in paths:
        item = _path(requested)
        if any(segment.startswith(".") for segment in item.parts):
            raise OperatorError("hidden committed files are not eligible")
        name = item.as_posix()
        entries = _git(repo, "ls-tree", "-z", head, "--", name).stdout
        rows = entries.split(b"\x00")
        if len(rows) != 2 or rows[1] != b"":
            raise OperatorError("approved file must exist in the committed tree")
        try:
            metadata, actual = rows[0].split(b"\t", 1)
            mode, kind, blob = metadata.split()
        except ValueError as exc:
            raise OperatorError("committed source has an invalid Git tree entry") from exc
        if (actual.decode("utf-8") != name
                or mode not in {b"100644", b"100755"}
                or kind != b"blob"
                or not re.fullmatch(rb"[0-9a-f]{40,64}", blob)):
            raise OperatorError("committed source must be a regular tracked file")
        raw = _git(repo, "cat-file", "blob", blob.decode("ascii")).stdout
        total += len(raw)
        if len(raw) > 10_000 or total > 25_000:
            raise OperatorError("committed source context exceeds private-code budget")
        try:
            content = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise OperatorError("committed planning only accepts UTF-8 text") from exc
        sources.append({
            "path": name,
            "before_sha256": hashlib.sha256(raw).hexdigest(),
            "content": content,
        })
    if _git(repo, "rev-parse", "HEAD").stdout.decode().strip() != head:
        raise OperatorError("source HEAD changed during committed planning")
    return head, sources


def _private_layout(source_repo: Path) -> dict:
    source = Path(source_repo).expanduser()
    if source.is_symlink():
        raise OperatorError("isolated enrollment cannot use a source alias")
    source = source.resolve()
    if not source.is_dir() or not (source / ".git").exists():
        raise OperatorError("isolated enrollment requires an existing Git checkout")
    key = hashlib.sha256(str(source).encode("utf-8")).hexdigest()[:12]
    home = Path(os.environ.get("DO_AGAIN_HOME", str(Path.home() / ".do_again"))).expanduser()
    if home.is_symlink():
        raise OperatorError("Do Again home must not be a symlink")
    home = home.resolve()
    parent = home / "isolated-projects"
    root = parent / key
    if parent.is_symlink() or root.is_symlink():
        raise OperatorError("isolated runtime path must not traverse a symlink alias")
    if source == root or source in root.parents or root in source.parents:
        raise OperatorError("isolated runtime must be outside the source checkout")
    return {
        "source_repo": source,
        "root": root,
        "state_dir": root / "state",
        "control_worktree": root / "control",
        "config_path": root / "config.json",
        "journal_path": root / "enrollment.json",
        "branch": "do-again-isolated-" + key,
        "key": key,
    }


def _require_private_root(root: Path) -> None:
    if root.is_symlink():
        raise OperatorError("isolated runtime cannot be a symlink")
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    if hasattr(os, "getuid"):
        stat = root.stat()
        if stat.st_uid != os.getuid() or stat.st_mode & 0o077:
            raise OperatorError("isolated runtime must be owned by the current user")


def _read_object(path: Path) -> dict:
    return read_journal(path, "isolated metadata")


def _remote_git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    environment = dict(os.environ, GIT_TERMINAL_PROMPT="0", GIT_NO_REPLACE_OBJECTS="1", GIT_NO_LAZY_FETCH="1")
    try:
        result = subprocess.run(
            ["git", "-c", "core.hooksPath=/dev/null",
             "-C", str(repo), *args],
            capture_output=True, timeout=90, env=environment)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise OperatorError("isolated Git remote operation is unavailable") from exc
    if result.returncode:
        raise OperatorError("isolated Git remote operation failed: " + args[0])
    return result


def _check_image(image: str) -> None:
    if not isinstance(image, str) or not IMAGE_RE.fullmatch(image):
        raise OperatorError("an immutable pinned container image is required")
    try:
        test = subprocess.run(
            ["docker", "image", "inspect", image],
            capture_output=True, timeout=15)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise OperatorError("Docker inspection is unavailable") from exc
    if test.returncode != 0:
        raise OperatorError("pinned offline test image is not installed")


def _config_digest(config: dict) -> str:
    return hashlib.sha256(json.dumps(config, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _require_origin(repo: Path, digest: str | None) -> None:
    if not digest or origin_digest(repo, "origin") != digest:
        raise OperatorError("isolated enrollment lacks a matching approved origin")


def require_enrollment_binding(layout: dict, config: dict) -> None:
    """Gate active use separately from offline inspection and stopping a service."""
    repo, control = layout["source_repo"], layout["control_worktree"]
    expected = config.get("origin_sha256")
    _require_origin(repo, expected)
    verify_control_checkout(repo, control, detached=True)
    _require_origin(control, expected)


def enrolled_config(source_repo: Path) -> tuple[dict, dict]:
    layout = _private_layout(source_repo)
    config = _read_object(layout["config_path"])
    if (type(config.get("schema_version")) is not int or config["schema_version"] != 1
            or config.get("source_repo") != str(layout["source_repo"])
            or config.get("state_dir") != str(layout["state_dir"])
            or config.get("control_worktree") != str(layout["control_worktree"])
            or config.get("branch") != layout["branch"]
            or config.get("remote") != "origin"):
        raise OperatorError("isolated enrollment belongs to a different checkout or control path")
    if (not isinstance(config.get("files"), list)
            or not 1 <= len(config["files"]) <= 5
            or not all(isinstance(name, str) and name for name in config["files"])
            or len(set(config["files"])) != len(config["files"])
            or not isinstance(config.get("goal"), str) or not 1 <= len(config["goal"].strip()) <= 2000
            or type(config.get("cycles")) is not int
            or not 1 <= config["cycles"] <= 10
            or not isinstance(config.get("test_suite"), str) or config["test_suite"] not in FIXED_TEST_SUITES):
        raise OperatorError("isolated enrollment has invalid bounded policy")
    journal = _read_object(layout["journal_path"])
    digest = _config_digest(config)
    if (type(journal.get("schema_version")) is not int or journal["schema_version"] != 1
            or journal.get("state") != "configured"
            or journal.get("source_repo") != config["source_repo"]
            or journal.get("origin_sha256") != config.get("origin_sha256")
            or journal.get("branch") != config["branch"]
            or journal.get("original_head") != config.get("original_head")
            or journal.get("config_sha256") != digest):
        raise OperatorError("isolated enrollment is incomplete")
    return layout, config


def enroll_isolated_project(*, source_repo: Path, image: str, goal: str,
                            files: list[str], test_suite: str,
                            cycles: int = 10) -> dict:
    layout = _private_layout(source_repo)
    repo = layout["source_repo"]
    if not isinstance(goal, str) or not 1 <= len(goal.strip()) <= 2000:
        raise OperatorError("bounded isolated goal is required")
    if not isinstance(cycles, int) or isinstance(cycles, bool) or not 1 <= cycles <= 10:
        raise OperatorError("isolated cycle budget must be 1 to 10")
    if test_suite not in set(FIXED_TEST_SUITES):
        raise OperatorError("isolated tests must use a fixed supported suite")
    _check_image(image)
    head, _ = _read_committed_source(repo, files)
    bound = str(runtime.project_record(repo).get("chat_url") or "")
    if not bound.startswith("https://chatgpt.com/c/") or not runtime._chat_id(bound):
        raise OperatorError("source project must already have a bound ChatGPT conversation")
    config = {
        "schema_version": 1,
        "source_repo": str(repo),
        "original_head": head,
        "control_worktree": str(layout["control_worktree"]),
        "state_dir": str(layout["state_dir"]),
        "remote": "origin",
        "origin_sha256": origin_digest(repo, "origin"),
        "branch": layout["branch"],
        "image": image,
        "goal": goal.strip(),
        "files": list(files),
        "test_suite": test_suite,
        "cycles": cycles,
        "conversation_id": runtime._chat_id(bound),
        "production_deployed": False,
        "automatic_merge": False,
        "application_submissions": False,
    }
    _require_private_root(layout["root"])
    try:
        with exclusive_guard(layout["root"] / "enrollment.lock", time.monotonic()) as acquired:
            if not acquired:
                raise OperatorError("another isolated enrollment is in progress")
            return _enroll_reserved(layout, config)
    except OSError as exc:
        raise OperatorError("could not secure isolated enrollment state") from exc


def _enroll_reserved(layout: dict, config: dict) -> dict:
    repo, head, branch = layout["source_repo"], config["original_head"], config["branch"]
    journal_path, config_path = layout["journal_path"], layout["config_path"]
    journal = _read_object(journal_path) if os.path.lexists(journal_path) else None
    saved = os.path.lexists(config_path)
    digest = _config_digest(config)
    if saved:
        if not journal or _config_digest(_read_object(config_path)) != digest:
            raise OperatorError("existing isolated enrollment differs; no overwrite")
        if journal.get("state") == "configured":
            previous_layout, previous = enrolled_config(repo)
            require_enrollment_binding(previous_layout, previous)
            return {"state": "already_configured", "branch": branch, "source_repo": str(repo), "ready": True}

    identity = dict(schema_version=1, state="reserved", source_repo=str(repo), original_head=head,
                    branch=branch, config_sha256=digest, origin_sha256=config["origin_sha256"])
    if journal is None:
        journal = dict(identity, recorded_at_utc=utc_now().isoformat())
        reserve_bytes(journal_path, canonical_json(journal) + b"\n")
    elif (type(journal.get("schema_version")) is not int or not journal.get("recorded_at_utc")
          or any(journal.get(k) != v for k, v in identity.items())):
        raise OperatorError("prior isolated setup attempt is incomplete or inconsistent")

    _require_private_root(layout["state_dir"])
    _prepare_control(layout, config, journal, saved)
    if canonical_json(_read_object(journal_path)) != canonical_json(journal):
        raise OperatorError("isolated enrollment reservation changed")
    if not saved:
        reserve_bytes(config_path, canonical_json(config) + b"\n")
    if _config_digest(_read_object(config_path)) != digest:
        raise OperatorError("isolated enrollment configuration changed")
    atomic_json(journal_path, dict(journal, state="configured", configured_at_utc=utc_now().isoformat()))
    return {
        "state": "configured", "branch": branch,
        "source_repo": str(repo), "control_worktree": str(layout["control_worktree"]),
        "ready": True, "legacy_controller_modified": False,
    }


def _prepare_control(layout: dict, config: dict, journal: dict, saved: bool) -> None:
    repo, control = layout["source_repo"], layout["control_worktree"]
    head, remote_ref = config["original_head"], "refs/heads/" + config["branch"]
    if os.path.lexists(control):
        require_enrollment_binding(layout, config)
        if (_git(control, "status", "--porcelain", "--untracked-files=normal", "--ignore-submodules=none").stdout
                or _git(control, "rev-parse", "HEAD").stdout.decode().strip() != head):
            raise OperatorError("existing isolated control worktree is dirty or at another commit")
    _require_origin(repo, config["origin_sha256"])
    probe = ("ls-remote", "--heads", "origin", remote_ref)
    expected = f"{head}\t{remote_ref}"
    result = _remote_git(repo, *probe).stdout.decode().strip()
    if result and result != expected:
        raise OperatorError("dedicated control branch exists with unexpected history")
    if not result:
        if saved or os.path.lexists(control):
            raise OperatorError("cannot recreate a missing isolated control branch")
        if canonical_json(_read_object(layout["journal_path"])) != canonical_json(journal):
            raise OperatorError("isolated enrollment reservation changed")
        if _git(repo, "rev-parse", "HEAD").stdout.decode().strip() != head:
            raise OperatorError("source HEAD changed before isolated branch creation")
        _require_origin(repo, config["origin_sha256"])
        _remote_git(repo, *_branch_creation_args("origin", remote_ref, head))
    if not os.path.lexists(control):
        _require_origin(repo, config["origin_sha256"])
        _remote_git(repo, "fetch", "--quiet", "--no-tags", "origin", remote_ref)
        if _git(repo, "rev-parse", "--verify", "FETCH_HEAD^{commit}").stdout.decode().strip() != head:
            raise OperatorError("isolated control branch changed during enrollment")
        _git(repo, "worktree", "add", "--detach", str(control), f"{head}^{{commit}}")
    require_enrollment_binding(layout, config)
    if _remote_git(repo, *probe).stdout.decode().strip() != expected:
        raise OperatorError("isolated control branch changed during enrollment")
    if (_git(control, "rev-parse", "HEAD").stdout.decode().strip() != head
            or _git(repo, "rev-parse", "HEAD").stdout.decode().strip() != head):
        raise OperatorError("unexpected isolated control or source commit")


def run_enrolled_isolated(source_repo: Path) -> dict:
    layout, config = enrolled_config(source_repo)
    repo = layout["source_repo"]
    expected = _config_digest(config)

    def check_enrollment():
        current, live = enrolled_config(source_repo)
        if current != layout or _config_digest(live) != expected:
            raise OperatorError("accepted isolated enrollment changed during execution")
        require_enrollment_binding(current, live)
        if runtime._chat_id(str(runtime.project_record(repo).get("chat_url") or "")) != live["conversation_id"]:
            raise OperatorError("bound project ChatGPT conversation changed after isolated enrollment")
        if _git(repo, "rev-parse", "HEAD").stdout.decode().strip() != live["original_head"]:
            raise OperatorError("original checkout moved after isolated enrollment")

    check_enrollment()
    test_command = list(FIXED_TEST_SUITES[config["test_suite"]])
    return run_isolated_auto(
        source_repo=repo,
        control_worktree=layout["control_worktree"],
        state_dir=layout["state_dir"],
        branch=config["branch"],
        image=config["image"],
        goal=config["goal"],
        files=config["files"],
        test_command=test_command,
        cycles=config["cycles"],
        _guard=check_enrollment,
    )

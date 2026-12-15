from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path
import subprocess

from ..browser import runtime
from ..core.control import read_journal
from ..core.schema import OperatorError, atomic_json, utc_now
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
    digest = hashlib.sha256(
        json.dumps(config, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    if (journal.get("state") != "configured"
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
    if layout["config_path"].exists() or layout["config_path"].is_symlink():
        previous_layout, previous = enrolled_config(repo)
        if previous != config:
            raise OperatorError("existing isolated enrollment differs; no overwrite")
        return {"state": "already_configured", "branch": config["branch"],
                "source_repo": str(repo), "ready": True}
    remote = _remote_git(repo, "remote", "get-url", "origin").stdout.decode().strip()
    if not remote:
        raise OperatorError("origin remote is not configured")
    _remote_git(repo, "ls-remote", "origin", "HEAD")
    branch = layout["branch"]
    remote_ref = "refs/heads/" + branch
    _require_private_root(layout["root"])
    _require_private_root(layout["state_dir"])
    intended = {
        "schema_version": 1,
        "state": "reserved",
        "source_repo": str(repo),
        "original_head": head,
        "branch": branch,
        "config_sha256": hashlib.sha256(
            json.dumps(config, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest(),
        "recorded_at_utc": utc_now().isoformat(),
    }
    journal_path = layout["journal_path"]
    if journal_path.exists() or journal_path.is_symlink():
        existing = _read_object(journal_path)
        if (existing.get("state") != "reserved"
                or any(existing.get(k) != intended.get(k)
                       for k in ("source_repo", "original_head", "branch", "config_sha256"))):
            raise OperatorError("prior isolated setup attempt is incomplete or inconsistent")
    else:
        atomic_json(journal_path, intended)
    if _git(repo, "rev-parse", "HEAD").stdout.decode().strip() != head:
        raise OperatorError("source HEAD changed before isolated branch creation")
    probe = ("ls-remote", "--heads", "origin", remote_ref)
    expected = f"{head}\t{remote_ref}"
    result = _remote_git(repo, *probe).stdout.decode().strip()
    if result and result != expected:
        raise OperatorError("dedicated control branch exists with unexpected history")
    if not result:
        _remote_git(repo, *_branch_creation_args("origin", remote_ref, head))
    control = layout["control_worktree"]
    if control.is_symlink():
        raise OperatorError("isolated control worktree cannot be an alias")
    if control.exists():
        if _git(control, "status", "--porcelain").stdout.strip():
            raise OperatorError("existing isolated control worktree is dirty")
    else:
        _remote_git(repo, "fetch", "--quiet", "--no-tags", "origin", remote_ref)
        if _git(repo, "rev-parse", "--verify", "FETCH_HEAD^{commit}").stdout.decode().strip() != head:
            raise OperatorError("isolated control branch changed during enrollment")
        _git(repo, "worktree", "add", "--detach", str(control), f"{head}^{{commit}}")
    if _git(control, "rev-parse", "HEAD").stdout.decode().strip() != head:
        raise OperatorError("isolated control worktree starts from an unexpected commit")
    if _remote_git(repo, *probe).stdout.decode().strip() != expected:
        raise OperatorError("isolated control branch changed during enrollment")
    atomic_json(layout["config_path"], config)
    intended["state"] = "configured"
    intended["configured_at_utc"] = utc_now().isoformat()
    atomic_json(journal_path, intended)
    return {
        "state": "configured", "branch": branch,
        "source_repo": str(repo), "control_worktree": str(control),
        "ready": True, "legacy_controller_modified": False,
    }


def run_enrolled_isolated(source_repo: Path) -> dict:
    layout, config = enrolled_config(source_repo)
    repo = layout["source_repo"]
    if runtime._chat_id(str(runtime.project_record(repo).get("chat_url") or "")) != config["conversation_id"]:
        raise OperatorError("bound project ChatGPT conversation changed after isolated enrollment")
    if _git(repo, "rev-parse", "HEAD").stdout.decode().strip() != config["original_head"]:
        raise OperatorError("original checkout moved after isolated enrollment")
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
    )

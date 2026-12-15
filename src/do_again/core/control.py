"""Access to Git control records and single-file commit construction."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import stat
import subprocess
import tempfile
import time

from .schema import OperatorError, REQUEST_ID_RE, parse_utc, request_fingerprint, unique_object


CANCELLATION_BYTES = 65536


def read_record(path: Path) -> dict:
    if path.parent.is_symlink() or not stat.S_ISREG(path.lstat().st_mode):
        raise OperatorError("indirect progress evidence")
    value = json.loads(path.read_bytes(), object_pairs_hook=unique_object)
    if not isinstance(value, dict):
        raise OperatorError("invalid progress evidence")
    return value


def control_stat(control: Path, path: Path) -> os.stat_result | None:
    if path == control or not path.is_relative_to(control) or ".." in path.parts:
        raise OperatorError("unsafe control path")
    current = control
    try:
        for name in (".", *path.relative_to(control).parts):
            current /= name
            info = current.lstat()
            if (stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
                    or (current != path and not stat.S_ISDIR(info.st_mode))):
                raise OperatorError("indirect control path")
        return info
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise OperatorError("unreadable control path") from exc


def valid_cancellation(request_id: str, request: dict, marker: dict, *, now: float | None = None) -> bool:
    fields = {"schema_version", "request_id", "request_fingerprint", "state", "reason", "cancelled_at_utc"}
    if (not isinstance(request_id, str) or not REQUEST_ID_RE.fullmatch(request_id)
            or not isinstance(request, dict) or request.get("request_id") != request_id
            or not isinstance(marker, dict) or set(marker) != fields
            or type(marker["schema_version"]) is not int or marker["schema_version"] != 1
            or marker["request_id"] != request_id or marker["state"] != "cancelled_before_execution"
            or not isinstance(marker["reason"], str) or not isinstance(marker["cancelled_at_utc"], str)):
        return False
    try:
        issued = parse_utc(request.get("issued_at_utc")).timestamp()
        cancelled = parse_utc(marker["cancelled_at_utc"]).timestamp()
        return (issued <= cancelled <= (time.time() if now is None else now) + 300
                and marker["request_fingerprint"] == request_fingerprint(request))
    except (OSError, OperatorError, ValueError, TypeError, OverflowError, RecursionError):
        return False


def cancellation_status(control: Path, request_id: str, request: dict, *, now: float | None = None) -> str:
    """An invalid stop marker withholds execution without confirming a cancellation."""
    if (not isinstance(request_id, str) or request_id in {".", ".."}
            or not re.fullmatch(r"[A-Za-z0-9._-]{1,160}", request_id)):
        return "invalid"
    root = control / "automation/do_again"
    path = root / "cancellations" / f"{request_id}.json"
    try:
        info = control_stat(control, path)
        if info is None:
            return "absent"
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > CANCELLATION_BYTES:
            return "invalid"
        row = read_record(path)
    except (OSError, OperatorError, ValueError, OverflowError, RecursionError):
        return "invalid"
    return "requested" if valid_cancellation(request_id, request, row, now=now) else "invalid"


def single_path_commit(control: Path, base: str, relative: Path, raw: bytes, message: str, *, immutable: bool) -> str:
    """Build exactly one change without moving a ref or staging the operator's checkout."""
    name = relative.as_posix()
    if (not isinstance(base, str) or not re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", base)
            or not re.fullmatch(r"automation/do_again/[\w./-]+[.]json", name) or ".." in relative.parts):
        raise OperatorError("invalid control publication scope")
    with tempfile.TemporaryDirectory(prefix="do-again-index-") as directory:
        env = dict(os.environ, GIT_INDEX_FILE=str(Path(directory) / "index"), GIT_NO_REPLACE_OBJECTS="1",
                   GIT_NO_LAZY_FETCH="1")

        def git(*args, data=None):
            result = subprocess.run(["git", "-C", str(control), *args], input=data,
                                    env=env, capture_output=True, timeout=60)
            if result.returncode:
                raise OperatorError(f"control publication failed during {args[0]}")
            return result.stdout

        blob = git("hash-object", "-w", "--stdin", data=raw).decode().strip()
        expected = f"100644 blob {blob}\t{name}\0".encode()
        entry = git("ls-tree", "-z", base, "--", name)
        if entry == expected:
            return base
        if immutable and (entry or os.path.lexists(control / relative)):
            raise OperatorError("control evidence differs from the synchronized commit")
        git("read-tree", base)
        git("update-index", "--add", "--cacheinfo", "100644", blob, name)
        tree = git("write-tree").decode().strip()
        commit = git("commit-tree", tree, "-p", base, "-m", message).decode().strip()
        if (git("rev-list", "--parents", "-1", commit).split() != [commit.encode(), base.encode()]
                or git("diff-tree", "-r", "--no-renames", "--name-only", "--no-commit-id", "-z",
                       base, commit) != name.encode() + b"\0"
                or git("ls-tree", "-z", commit, "--", name) != expected
                or git("cat-file", "blob", f"{commit}:{name}") != raw):
            raise OperatorError("control publication does not match its reservation")
    return commit

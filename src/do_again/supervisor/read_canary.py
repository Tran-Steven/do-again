"""A typed, fixed-byte fixture read inside ordinary broker admission."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import stat

from ..core import read_canary
from ..core.schema import canonical_json
from .macos_execution import ExecutionBlocked


def _read(root: Path) -> dict:
    if root.is_symlink() or {p.name for p in root.iterdir()} != {".git", read_canary.NAME}:
        raise ExecutionBlocked("assigned fixture contains unexpected entries")
    path = root / read_canary.NAME
    before = path.lstat()
    if (not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or before.st_size != 53
            or before.st_mode & 0o111):
        raise ExecutionBlocked("unsafe canary file")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(path, flags | getattr(os, "O_BINARY", 0))
    try:
        opened = os.fstat(fd)
        if not os.path.samestat(before, opened) or opened.st_nlink != 1:
            raise ExecutionBlocked("canary file changed")
        data = os.read(fd, 54)
        after = path.lstat()
        if (not os.path.samestat(opened, after) or after.st_ctime_ns != before.st_ctime_ns
                or after.st_size != before.st_size):
            raise ExecutionBlocked("canary file changed during read")
    finally:
        os.close(fd)
    return read_canary.expected_result(data)


def read_via_broker(broker, packet: dict) -> dict:
    from .macos_server import verify_installation

    if (set(packet) != {"operation", "request", "request_fingerprint", "expected_epoch", "goal_revision"}
            or packet["operation"] != "canary_read" or type(packet["expected_epoch"]) is not int
            or not isinstance(packet["request"], dict)):
        raise ExecutionBlocked("invalid canary capability")
    request = packet["request"]
    rid = request.get("request_id")
    read_canary.validate(request, rid, packet["request_fingerprint"])
    project = broker.project
    with broker.lock:
        verify_installation(broker.config)
        with broker.admission():
            status = broker.registry.status(project.repo)
            if (status["intent"] != "active" or status["epoch"] != packet["expected_epoch"]
                    or not status["goal_revision"] or status["goal_revision"] != packet["goal_revision"]
                    or broker.config.get("production_ready") is not True or not broker._verified()):
                raise ExecutionBlocked("native canary admission is closed")
            return read_once(project, broker.ledger, packet)


def read_once(project, ledger, packet):
    from .macos_server import worktree_authority

    request = packet["request"]
    rid = request["request_id"]
    head = request["expected"]["repo_head"]
    before = worktree_authority(project.worktree)
    if before != {"repo_branch": "main", "repo_head": head}:
        raise ExecutionBlocked("canary authority differs")
    read_canary.validate(request, rid, packet["request_fingerprint"])
    fingerprint = hashlib.sha256(canonical_json(packet)).hexdigest()
    recovered = ledger.reserve(project.key, rid, fingerprint)
    if recovered is not None:
        return recovered
    result = _read(project.worktree)
    if worktree_authority(project.worktree) != before:
        raise ExecutionBlocked("canary authority changed")
    ledger.finish(project.key, rid, result)
    return result

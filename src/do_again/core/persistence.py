"""Durable publication for journals. Callers own byte encoding and recovery."""
from __future__ import annotations

import os
from pathlib import Path
import tempfile


def sync_directory(directory: Path) -> None:
    if not hasattr(os, "O_DIRECTORY"):
        return
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _publish(path: Path, content: bytes, *, exclusive: bool) -> None:
    if path.parent.is_symlink() or path.is_symlink():
        raise OSError("indirect journal path")
    if not path.parent.exists():
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        sync_directory(path.parent.parent)
    fd, name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        if exclusive:
            os.link(name, path)
        else:
            os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)
    sync_directory(path.parent)


def replace_bytes(path: Path, content: bytes) -> None:
    _publish(path, content, exclusive=False)


def reserve_bytes(path: Path, content: bytes) -> None:
    _publish(path, content, exclusive=True)

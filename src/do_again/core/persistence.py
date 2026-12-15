"""Durable publication for journals. Callers own byte encoding and recovery."""
from __future__ import annotations

from contextlib import contextmanager
import errno
import os
from pathlib import Path
import stat
import tempfile
import threading
import time


def _try_exclusive(fd: int) -> bool:
    try:
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        if exc.errno not in (errno.EACCES, errno.EAGAIN, getattr(errno, "EDEADLK", errno.EACCES)):
            raise
        return False
    return True


@contextmanager
def exclusive_guard(path: Path, deadline: float, *, create: bool = True):
    """Serialize owners on a stable empty file. Closing the descriptor releases the lock."""
    if path.is_symlink() or path.parent.is_symlink():
        raise OSError("indirect lock guard")
    flags = os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    if create:
        flags |= os.O_CREAT
    fd = os.open(path, flags, 0o600)
    try:
        opened = os.fstat(fd)
        if not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1 or opened.st_size:
            raise OSError("invalid lock guard")
        retry = threading.Event()
        while not _try_exclusive(fd):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                yield False
                return
            retry.wait(min(0.05, remaining))
        if not os.path.samestat(opened, path.lstat()):
            raise OSError("lock guard changed while waiting")
        yield True
    finally:
        os.close(fd)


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

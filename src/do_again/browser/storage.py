"""Browser state records and reentrant cross-process ownership."""
from __future__ import annotations

import json
import os
import re
import stat
import threading
import time
import uuid
from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..core.persistence import exclusive_guard, replace_bytes
from ..core.schema import unique_object
from ..platforms.process import pid_alive
from .errors import BrowserError


def utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def atomic_json(path: Path, value: dict[str, Any]) -> None:
    text = json.dumps(value, indent=2, sort_keys=True) + "\n"
    replace_bytes(path, text.replace("\n", os.linesep).encode("utf-8"))


def read_json(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique_object)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, RecursionError) as exc:
        raise BrowserError(f"invalid browser state file {path}: {exc}") from exc
    if not isinstance(value, dict):
        raise BrowserError(f"browser state file must contain an object: {path}")
    return value


_lock_depth = threading.local()


def _lock_pause(path: Path, deadline: float) -> None:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise BrowserError(f"timed out waiting for browser lock {path.name}")
    threading.Event().wait(min(remaining, 0.05))


def _read_owner(path: Path) -> dict:
    if path.is_symlink():
        raise BrowserError("indirect browser lock")
    owner = path / "owner.json"
    try:
        info = owner.lstat()
    except FileNotFoundError:
        return {}
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 4096:
        raise BrowserError("invalid browser lock owner file")
    try:
        record = read_json(owner)
    except BrowserError as exc:
        if isinstance(exc.__cause__, PermissionError):
            raise exc.__cause__ from None
        raise
    if type(record.get("pid")) is not int or not 0 < record["pid"] < 2**31:
        raise BrowserError("invalid browser lock owner")
    return record


def _interrupted_write(path: Path, owner: dict) -> bool:
    entries = list(path.iterdir())
    if not entries or (len(entries) == 1 and entries[0].name == "owner.json"):
        return False
    if not owner and len(entries) == 1 and re.fullmatch(r"\.owner\.json\.[a-z0-9_]{8}", entries[0].name):
        info = entries[0].lstat()
        if stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size <= 4096:
            return True
    raise BrowserError("unexpected files in browser lock")


def _retire_lock(path: Path, owner: dict, deadline: float) -> None:
    retired = path.with_name(f".{path.name}.{uuid.uuid4().hex}.retired")
    while True:
        try:
            interrupted = _interrupted_write(path, owner)
            if _read_owner(path) != owner:
                raise BrowserError("browser lock ownership changed")
            path.rename(retired)
            if interrupted:
                return
            break
        except PermissionError:
            _lock_pause(path, deadline)
    unlinked = False
    while True:
        try:
            if not unlinked:
                if _read_owner(retired) != owner:
                    raise BrowserError("retired browser lock ownership changed")
                (retired / "owner.json").unlink(missing_ok=True)
                unlinked = True
            retired.rmdir()
            return
        except PermissionError:
            _lock_pause(path, deadline)


def _claim_lock(path: Path, deadline: float) -> dict:
    recovered = False
    while True:
        try:
            path.mkdir(mode=0o700)
        except FileExistsError:
            try:
                owner = _read_owner(path)
                if owner:
                    stale = not pid_alive(owner["pid"])
                else:
                    stale = time.time() - path.stat().st_mtime > 10
                if stale:
                    if recovered:
                        _lock_pause(path, deadline)
                    _retire_lock(path, owner, deadline)
                    recovered = True
                    continue
            except (FileNotFoundError, PermissionError):
                pass
            _lock_pause(path, deadline)
        else:
            owner = {"pid": os.getpid(), "token": uuid.uuid4().hex, "created_utc": utc_now()}
            try:
                atomic_json(path / "owner.json", owner)
            except BaseException:
                current = _read_owner(path)
                if not current or current == owner:
                    _retire_lock(path, current, time.monotonic() + 1.0)
                raise
            return owner


@contextmanager
def file_lock(path: Path, timeout: float = 120.0):
    deadline = time.monotonic() + timeout
    if path.is_symlink() or path.parent.is_symlink():
        raise BrowserError("indirect browser lock")
    held = getattr(_lock_depth, "held", None)
    if held is None:
        held = _lock_depth.held = {}
    key = os.getpid(), path.resolve()
    if key in held:
        if _read_owner(path) != held[key]:
            raise BrowserError("browser lock ownership changed")
        yield
        return
    with ExitStack() as stack:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            guard = path.with_name(f".{path.name}.guard")
            if not stack.enter_context(exclusive_guard(guard, deadline)):
                raise BrowserError(f"timed out waiting for browser lock {path.name}")
            owner = _claim_lock(path, deadline)
        except OSError as exc:
            raise BrowserError(f"could not acquire browser lock {path.name}") from exc
        held[key] = owner
        pending = None
        try:
            yield
        except BaseException as exc:
            pending = exc
            raise
        finally:
            del held[key]
            try:
                _retire_lock(path, owner, time.monotonic() + 1.0)
            except (OSError, BrowserError) as exc:
                if pending is None:
                    raise BrowserError(f"could not release browser lock {path.name}") from exc
                pending.add_note(f"preserve the browser lock {path.name} for inspection")

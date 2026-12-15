"""Bounded, read-only metadata inventory for local Do Again project roots."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import heapq
import json
import os
from pathlib import Path
import stat
import time


MAX_ENTRIES = 20_000
MAX_DEPTH = 32
MAX_ROOTS = 4
CACHE_NAMES = {"__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache"}
REBUILDABLE_NAMES = {"node_modules", ".venv", ".tox", "dist", "build"}
PROTECTED_NAMES = {
    ".git", "state", "receipts", "outbox", "journal", "journals", "snapshots", "broker",
    "control", "runtime", "execution", "credentials", "secrets", "current", "ledger", "evidence",
    "browser", "browser_outbox", "worktrees",
}
DATALESS = getattr(stat, "SF_DATALESS", 0x40000000)
REMOTE_ATTRIBUTES = (stat.FILE_ATTRIBUTE_OFFLINE | stat.FILE_ATTRIBUTE_REPARSE_POINT
                     | getattr(stat, "FILE_ATTRIBUTE_RECALL_ON_OPEN", 0x40000)
                     | getattr(stat, "FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS", 0x400000))
BY_FD = (os.scandir in os.supports_fd and os.open in os.supports_dir_fd
         and hasattr(os, "O_NOFOLLOW") and hasattr(os, "O_DIRECTORY"))


class InventoryError(Exception):
    pass


def _provider(name: str) -> bool:
    name = name.casefold()
    return (name in {"cloudstorage", "mobile documents"} or name.endswith(".icloud")
            or name.startswith(("googledrive", "google drive", "onedrive", "dropbox", "icloud drive")))


def _remote(info) -> bool:
    return bool(getattr(info, "st_flags", 0) & DATALESS
                or getattr(info, "st_file_attributes", 0) & REMOTE_ATTRIBUTES)


def _checked_root(path: Path):
    if ".." in path.parts or (path.parts and path.parts[0].startswith("~") and path.parts[0] != "~"):
        raise InventoryError("unsupported root syntax")
    home = Path.home()
    root = path.expanduser().absolute()
    anchors = (home / ".do_again", Path(__file__).resolve().parents[1])
    anchor = next((a for a in anchors if root.is_relative_to(a)), None)
    if (not anchor or anchor == home or anchor == Path(anchor.anchor)
            or root.anchor.startswith("\\\\") or len(root.parts) > 64
            or any(_provider(part) for part in root.parts)
            or root.is_relative_to(home / "Desktop") or root.is_relative_to(home / "Documents")
            or (len(root.parts) > 1 and root.parts[1].casefold() in {"volumes", "network", "net"})):
        raise InventoryError("expected a local project root outside cloud and shared folders")
    device = None
    try:
        for current in (*reversed(root.parents), root):
            info = current.lstat()
            if not stat.S_ISDIR(info.st_mode) or _remote(info):
                raise InventoryError("indirect or unavailable project directory")
            if current == anchor:
                device = info.st_dev
            if device is not None and info.st_dev != device:
                raise InventoryError("root crosses a volume boundary")
    except OSError:
        raise InventoryError("project directory unavailable") from None
    return root, info


@contextmanager
def _entries(path, expected, parent_fd):
    fd = None
    try:
        if BY_FD:
            fd = os.open(path if parent_fd is None else path.name,
                         os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY, dir_fd=parent_fd)
        current = os.fstat(fd) if fd is not None else path.lstat()
        if not stat.S_ISDIR(current.st_mode) or _remote(current) or not os.path.samestat(current, expected):
            raise OSError("directory changed")
        with os.scandir(fd if fd is not None else path) as entries:
            yield fd, entries
    finally:
        if fd is not None:
            os.close(fd)


def _classify(path: Path):
    name = path.name.casefold()
    if name in CACHE_NAMES:
        kind = "cache"
    elif name in REBUILDABLE_NAMES or name.endswith(".egg-info"):
        kind = "rebuildable_review"
    else:
        return None
    protected = sorted(PROTECTED_NAMES.intersection(part.casefold() for part in path.parts[:-1]))
    return dict(kind=kind, category=".egg-info" if name.endswith(".egg-info") else name,
                protected_ancestors=protected, eligible_for_deletion=False)


def _scan_root(root, initial, *, index, cutoff, limit, budget, relative_paths):
    labels, seen = {}, set()
    largest, direct, candidates, errors = [], [], [], []
    files = directories = skipped = error_count = 0
    allocated = 0 if type(getattr(initial, "st_blocks", None)) is int else None
    start = budget[0]

    def label(path):
        if path == root:
            return f"root-{index}"
        if relative_paths:
            return path.relative_to(root).as_posix()
        return f"item-{labels.setdefault(path, len(labels) + 1)}"

    def incomplete(path, reason):
        nonlocal error_count
        error_count += 1
        if len(errors) < limit:
            errors.append(dict(path=label(path), error=reason))

    def visit(path, info, parent_fd, depth):
        nonlocal files, directories, skipped, allocated
        before, total, newest = error_count, 0, info.st_mtime
        if depth > MAX_DEPTH or not budget[0]:
            incomplete(path, "depth_limit" if depth > MAX_DEPTH else "entry_limit")
            return total, newest
        try:
            with _entries(path, info, parent_fd) as (fd, entries):
                directories += 1
                for entry in entries:
                    if not budget[0]:
                        incomplete(path, "entry_limit")
                        break
                    budget[0] -= 1
                    child = path / entry.name
                    if _provider(entry.name):
                        incomplete(child, "provider_boundary")
                        continue
                    try:
                        item = entry.stat(follow_symlinks=False)
                        if not _remote(item) and not item.st_ino:
                            item = child.lstat()
                    except OSError:
                        incomplete(child, "metadata_unavailable")
                        continue
                    if stat.S_ISLNK(item.st_mode):
                        skipped += 1
                    elif _remote(item) or item.st_dev != initial.st_dev:
                        incomplete(child, "storage_boundary")
                    elif stat.S_ISDIR(item.st_mode):
                        size, modified = visit(child, item, fd, depth + 1)
                        total += size
                        newest = max(newest, modified)
                    elif stat.S_ISREG(item.st_mode):
                        total += item.st_size
                        newest = max(newest, item.st_mtime)
                        files += 1
                        key = (item.st_dev, item.st_ino)
                        if allocated is not None and key not in seen:
                            blocks = getattr(item, "st_blocks", None)
                            allocated = (allocated + blocks * 512
                                         if item.st_ino and type(blocks) is int and blocks >= 0 else None)
                            seen.add(key)
                        record = (item.st_size, label(child))
                        if len(largest) < limit:
                            heapq.heappush(largest, record)
                        else:
                            heapq.heappushpop(largest, record)
        except OSError:
            incomplete(path, "directory_unavailable")
        complete = before == error_count
        row = dict(path=label(path), observed_apparent_bytes=total, complete=complete)
        if depth == 1:
            direct.append(row)
        if classification := _classify(path):
            candidates.append(dict(row, **classification,
                                   older_than_min_age=(newest <= cutoff if complete else None)))
        return total, newest

    apparent, _ = visit(root, initial, None, 0)
    complete = not error_count
    return dict(
        root=label(root), complete=complete, entries_examined=start - budget[0],
        files=files, directories=directories, skipped_symlinks=skipped,
        observed_apparent_bytes=apparent, apparent_bytes=apparent if complete else None,
        allocated_bytes=allocated if complete else None,
        errors=errors, error_count=error_count,
        largest_directories=heapq.nlargest(limit, direct, key=lambda row: row["observed_apparent_bytes"]),
        largest_files=[dict(path=name, apparent_bytes=size) for size, name in sorted(largest, reverse=True)],
        review_candidates=heapq.nlargest(limit, candidates, key=lambda row: row["observed_apparent_bytes"]),
        total_review_candidates=len(candidates),
    )


def inventory(roots: list[Path], *, min_age_days: int = 14, limit: int = 20, now: float | None = None,
              max_entries: int = MAX_ENTRIES, relative_paths: bool = False) -> dict:
    if not (type(relative_paths) is bool and 1 <= len(roots) <= MAX_ROOTS
            and all(type(x) is int for x in (limit, min_age_days, max_entries))
            and 1 <= limit <= 100 and min_age_days >= 0
            and 1 <= max_entries <= MAX_ENTRIES):
        raise InventoryError("invalid root count, age, result limit or entry budget")
    checked = {}
    for path in roots:
        root, info = _checked_root(path)
        if any(other.is_relative_to(root) or root.is_relative_to(other)
               or os.path.samestat(previous, info) for other, previous in checked.items()):
            raise InventoryError("overlapping roots")
        checked[root] = info
    instant = time.time() if now is None else now
    budget = [max_entries]
    return dict(
        schema_version=2, generated_at_utc=datetime.fromtimestamp(instant, timezone.utc).isoformat(),
        minimum_age_days=min_age_days, max_entries=max_entries, deletion_enabled=False,
        relative_paths=relative_paths,
        roots=[_scan_root(root, info, index=i, cutoff=instant - min_age_days * 86400,
                          limit=limit, budget=budget, relative_paths=relative_paths)
               for i, (root, info) in enumerate(checked.items(), 1)],
    )


def _size(value):
    return "unavailable" if value is None else f"{value:,} B"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Read-only Do Again inventory of local file metadata")
    parser.add_argument("--root", action="append", type=Path, required=True)
    parser.add_argument("--min-age-days", type=int, default=14)
    parser.add_argument("--limit", type=int, default=20)
    parser.add_argument("--max-entries", type=int, default=MAX_ENTRIES)
    parser.add_argument("--relative-paths", action="store_true", help="show private relative names locally")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    try:
        result = inventory(args.root, min_age_days=args.min_age_days, limit=args.limit,
                           max_entries=args.max_entries, relative_paths=args.relative_paths)
    except InventoryError as exc:
        parser.exit(2, f"storage inventory unavailable: {exc}\n")
    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        print("Do Again inventory · read only · no deletion or reclaim estimate")
        for root in result["roots"]:
            status = "complete" if root["complete"] else "INCOMPLETE"
            print(f"{root['root']} · {status} · {root['files']} regular file paths")
            print(f"  Observed apparent {_size(root['observed_apparent_bytes'])} · "
                  f"allocated file blocks {_size(root['allocated_bytes'])}")
            for title, key in (("Directories", "largest_directories"), ("Review only", "review_candidates"),
                               ("Files", "largest_files")):
                print(f"  {title} by apparent size")
                for row in root[key]:
                    tags = [row.get("category", "")]
                    if row.get("protected_ancestors"):
                        tags.append("protected")
                    if not row.get("complete", True):
                        tags.append("incomplete")
                    if row.get("older_than_min_age"):
                        tags.append("old")
                    size = row.get("observed_apparent_bytes", row.get("apparent_bytes"))
                    print(f"    {_size(size)}  {json.dumps(row['path'])} {' '.join(tags).strip()}")
    return 0 if all(row["complete"] for row in result["roots"]) else 1


if __name__ == "__main__":
    raise SystemExit(main())

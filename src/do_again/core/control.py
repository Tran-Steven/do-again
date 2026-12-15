"""Access to Git control records and single-file commit construction."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import tempfile
import time
import tomllib
from urllib.parse import urlsplit

from .schema import OperatorError, REQUEST_ID_RE, parse_utc, request_fingerprint, unique_object


CANCELLATION_BYTES = 65536
CONTROL_RECORD_BYTES = 1_048_576
LEDGER_RECORD_BYTES = 2 * CONTROL_RECORD_BYTES
_GIT_OVERRIDES = {
    "GIT_DIR", "GIT_COMMON_DIR", "GIT_WORK_TREE", "GIT_IMPLICIT_WORK_TREE", "GIT_PREFIX",
    "GIT_INTERNAL_SUPER_PREFIX", "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_QUARANTINE_PATH", "GIT_INDEX_FILE", "GIT_SHALLOW_FILE", "GIT_NAMESPACE", "GIT_REPLACE_REF_BASE",
    "GIT_CONFIG", "GIT_CONFIG_COUNT", "GIT_CONFIG_PARAMETERS", "GIT_ATTR_SOURCE",
    "GIT_LITERAL_PATHSPECS", "GIT_GLOB_PATHSPECS", "GIT_NOGLOB_PATHSPECS", "GIT_ICASE_PATHSPECS",
}


def git_environment() -> dict[str, str]:
    """Pin Git to the explicit checkout while preserving author and transport settings."""
    env = {k: v for k, v in os.environ.items()
           if k not in _GIT_OVERRIDES and not k.startswith(("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_"))}
    env.update(GIT_NO_LAZY_FETCH="1", GIT_NO_REPLACE_OBJECTS="1", GIT_GRAFT_FILE=os.devnull,
               GIT_TERMINAL_PROMPT="0")
    return env


def git_blob_id(raw: bytes, revision: str) -> str:
    return hashlib.new("sha1" if len(revision) == 40 else "sha256", f"blob {len(raw)}\0".encode() + raw,
                       usedforsecurity=False).hexdigest()


def clean_control_head(control: Path, branch: str, expected: str | None) -> str:
    """Check the dedicated checkout, including control records hidden from ordinary status."""
    lines = _git_lines(control, "--no-optional-locks", "-c", "core.fsmonitor=false", "status", "--porcelain=v2",
                       "--branch", "--untracked-files=normal", "--ignore-submodules=none")
    heads = [line.removeprefix("# branch.head ") for line in lines if line.startswith("# branch.head ")]
    commits = [line.removeprefix("# branch.oid ") for line in lines if line.startswith("# branch.oid ")]
    if heads not in ([branch], ["(detached)"]):
        raise OperatorError("control checkout switched to another branch")
    if (len(commits) != 1 or not re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", commits[0])
            or expected is not None and commits[0] != expected or any(not line.startswith("# ") for line in lines)):
        raise OperatorError("control worktree changed during publication")
    _check_control_index(control)
    return commits[0]


def _check_control_index(control: Path) -> None:
    """Keep request IDs distinct even when checkout paths ignore case."""
    try:
        index = control_git(control, "--no-optional-locks", "-c", "core.fsmonitor=false", "ls-files",
                            "--cached", "--others", "--stage", "-v", "-z", "--",
                            ":(icase)automation/do_again", timeout=3)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise OperatorError("unavailable control index") from exc
    if index.returncode or index.stderr or (index.stdout and not index.stdout.endswith(b"\0")):
        raise OperatorError("incomplete control index")
    names = {}
    for entry in index.stdout.split(b"\0"):
        if not entry:
            continue
        if entry.startswith(b"? "):
            if entry[-5:].lower() == b".json":
                raise OperatorError("untracked control file cannot prove an exact committed request or terminal receipt")
            continue
        if not entry.startswith((b"H 100644 ", b"H 100755 ")):
            raise OperatorError("hidden or indirect control record")
        path = entry.partition(b"\t")[2]
        if not path:
            raise OperatorError("incomplete control index")
        if path[-5:].lower() != b".json":
            continue
        parent, _, filename = path.rpartition(b"/")
        if parent.lower() not in (b"automation/do_again/requests", b"automation/do_again/receipts",
                                  b"automation/do_again/claims", b"automation/do_again/cancellations"):
            continue
        original = names.setdefault(filename.lower(), filename)
        if original != filename or parent != parent.lower() or not filename.endswith(b".json"):
            raise OperatorError("ambiguous control record casing")


def control_git(control: Path, *args, timeout=10, text=False):
    return subprocess.run(["git", "-C", str(control), *args], capture_output=True, text=text, timeout=timeout,
                          env=git_environment())


def _git_lines(repo: Path, *args: str) -> list[str]:
    try:
        result = control_git(repo, *args, timeout=3, text=True)
    except (OSError, subprocess.TimeoutExpired, UnicodeError) as exc:
        raise OperatorError("unavailable control identity") from exc
    if result.returncode:
        raise OperatorError("unavailable control identity")
    return result.stdout.splitlines()


def origin_address(repo: Path, remote: str) -> str:
    """Return one credential-free address shared by Git reads and writes."""
    if not re.fullmatch(r"[A-Za-z0-9._/][A-Za-z0-9._/-]{0,119}", remote) or ".." in remote:
        raise OperatorError("invalid control remote")
    try:
        fetch = _git_lines(repo, "remote", "get-url", "--all", remote)
        push = _git_lines(repo, "remote", "get-url", "--push", "--all", remote)
    except OperatorError as exc:
        raise OperatorError("control remote is unavailable") from exc
    if len(fetch) != 1 or not fetch[0] or fetch != push:
        raise OperatorError("control requires a single matching fetch and push destination")
    address = fetch[0]
    if "://" in address:
        try:
            parsed = urlsplit(address)
        except ValueError:
            raise OperatorError("invalid control remote address") from None
        if (parsed.query or parsed.fragment or parsed.password is not None
                or parsed.username is not None and parsed.scheme != "ssh"):
            raise OperatorError("control remote must use a credential helper or SSH")
    return address


def origin_digest(repo: Path, remote: str) -> str:
    """Bind the read and write destinations without recording the address."""
    address = origin_address(repo, remote)
    if ":" not in address:
        address = str((repo / address).resolve())
    return hashlib.sha256(address.encode("utf-8")).hexdigest()


def verify_control_checkout(repo: Path, control: Path, *, detached: bool = True) -> None:
    """A clean clone or a nested path cannot substitute for the project's linked checkout."""
    def common_dir(root: Path) -> Path:
        rows = _git_lines(root, "rev-parse", "--path-format=absolute", "--show-toplevel", "--git-common-dir")
        if len(rows) != 2 or Path(rows[0]).resolve() != root.resolve():
            raise OperatorError("control requires an exact Git worktree root")
        return Path(rows[1]).resolve()

    if (control.is_symlink() or (control / ".git").is_symlink() or repo.resolve() == control.resolve()
            or common_dir(repo) != common_dir(control)):
        raise OperatorError("missing or unrelated control checkout")
    if detached and _git_lines(control, "branch", "--show-current"):
        raise OperatorError("control checkout must be detached")


def verified_control_address(repo: Path, control: Path, remote: str, *, detached: bool = False) -> str:
    """Require the same linked project and effective read/write destination."""
    verify_control_checkout(repo, control, detached=detached)
    address = origin_address(repo, remote)
    if (origin_address(control, remote) != address
            or ":" not in address and (repo / address).resolve() != (control / address).resolve()):
        raise OperatorError("control remote differs from project")
    return address


def _invalid_constant(_):
    raise OperatorError("non-finite control value")


def decode_record(raw: bytes) -> dict:
    value = json.loads(raw, object_pairs_hook=unique_object, parse_constant=_invalid_constant)
    if not isinstance(value, dict):
        raise OperatorError("invalid control record")
    return value


def control_records_at(git, head: str, rid: str, kinds=("requests", "receipts")) -> dict:
    """Read bounded ordinary JSON blobs from one exact control commit."""
    if (not re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", head)
            or not REQUEST_ID_RE.fullmatch(rid) or not kinds
            or set(kinds) - {"requests", "claims", "receipts", "cancellations"}):
        raise OperatorError("invalid control record identity")
    paths = {f"automation/do_again/{kind}/{rid}.json": kind for kind in kinds}
    listed = git("ls-tree", "-lz", head, "--", *paths)
    if listed.returncode or (listed.stdout and not listed.stdout.endswith(b"\0")):
        raise OperatorError("verification could not inspect the fetched control commit")
    records = {}
    for entry in listed.stdout.split(b"\0")[:-1]:
        meta, filename = entry.split(b"\t", 1)
        mode, kind, oid, size = meta.split()
        key = paths.get(filename.decode())
        limit = CANCELLATION_BYTES if key == "cancellations" else CONTROL_RECORD_BYTES
        if mode != b"100644" or kind != b"blob" or not key or key in records or int(size) > limit:
            raise OperatorError("verification requires bounded ordinary Git records")
        obj = git("cat-file", "blob", oid.decode())
        if obj.returncode or len(obj.stdout) != int(size):
            raise OperatorError("verification could not read the exact control record")
        try:
            records[key] = decode_record(obj.stdout)
        except (ValueError, RecursionError, OperatorError) as exc:
            raise OperatorError("malformed control record") from exc
    return records


def read_record_bytes(path: Path, *, limit: int = CONTROL_RECORD_BYTES) -> bytes:
    before = path.lstat()
    if path.parent.is_symlink() or not stat.S_ISREG(before.st_mode):
        raise OperatorError("indirect progress evidence")
    if type(limit) is not int or not 0 <= before.st_size <= limit:
        raise OperatorError("oversized control record")
    with path.open("rb") as stream:
        if not os.path.samestat(before, os.fstat(stream.fileno())):
            raise OperatorError("replaced control record")
        raw = stream.read(before.st_size + 1)
    after = path.lstat()
    if (len(raw) != before.st_size or not os.path.samestat(before, after)
            or before.st_mtime_ns != after.st_mtime_ns):
        raise OperatorError("changed control record")
    return raw


def read_record(path: Path, *, limit: int = CONTROL_RECORD_BYTES) -> dict:
    return decode_record(read_record_bytes(path, limit=limit))


def project_settings(repo: Path) -> dict:
    """Read one coherent snapshot for layout, wake and handoff decisions."""
    path = repo / "do-again.toml"
    try:
        try:
            path.lstat()
        except FileNotFoundError:
            raw = b""
        else:
            raw = read_record_bytes(path)
    except OSError as exc:
        raise OperatorError("unreadable Do Again config") from exc
    return parse_project_settings(raw)


def parse_project_settings(raw: bytes) -> dict:
    try:
        settings = tomllib.loads(raw.decode("utf-8")).get("do_again", {})
    except (ValueError, RecursionError) as exc:
        raise OperatorError("invalid Do Again config") from exc
    if not isinstance(settings, dict):
        raise OperatorError("invalid [do_again] config section")
    for key, default, error in (
        ("control_branch", "operator-control", "invalid or unsafe control branch"),
        ("remote", "origin", "invalid Git remote"),
    ):
        value = settings.get(key, default)
        if (not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9._/][A-Za-z0-9._/-]{0,119}", value.strip())
                or ".." in value or key == "control_branch" and value.strip() in {"main", "master", "trunk"}):
            raise OperatorError(error)
        settings[key] = value.strip()
    embedded = settings.get("embedded_chat", False)
    if type(embedded) is not bool or embedded and settings.get("browser") is not False:
        raise OperatorError("embedded_chat requires an explicit disabled generic browser")
    if type(settings.setdefault("browser", False)) is not bool:
        raise OperatorError("browser must be true or false in [do_again]")
    return settings


def read_journal(path: Path, label: str, *, limit: int = CONTROL_RECORD_BYTES) -> dict:
    try:
        return read_record(path, limit=limit)
    except (OSError, ValueError, RecursionError, OperatorError) as exc:
        raise OperatorError(f"unreadable {label}") from exc


def file_stamp(info: os.stat_result) -> tuple:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def record_stamp(path: Path) -> tuple:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return ()
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise OperatorError("indirect dispatch state")
    return file_stamp(info)


def queue_stamps(control: Path) -> list[tuple]:
    """Preserve the wake reservation format for the control files involved in a handoff."""
    root = control / "automation/do_again"
    for parent in (control, root.parent, root):
        record_stamp(parent)
    records = []
    for section in ("requests", "receipts", "cancellations"):
        directory = root / section
        stamp = record_stamp(directory)
        if stamp:
            records.append((section, stamp))
            for path in sorted(p for p in directory.iterdir() if p.match("*.json")):
                records.append((section, path.name, record_stamp(path)))
    return records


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


def _publication_name(base: str, relative: Path) -> str:
    name = relative.as_posix()
    if (not isinstance(base, str) or not re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", base)
            or not re.fullmatch(r"automation/do_again/[\w./-]+[.]json", name) or ".." in relative.parts):
        raise OperatorError("invalid control publication scope")
    return name


def single_path_commit(control: Path, base: str, relative: Path, raw: bytes, message: str, *, immutable: bool) -> str:
    """Build exactly one change without moving a ref or staging the operator's checkout."""
    name = _publication_name(base, relative)
    with tempfile.TemporaryDirectory(prefix="do-again-index-") as directory:
        env = dict(git_environment(), GIT_INDEX_FILE=str(Path(directory) / "index"))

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
        return git("commit-tree", tree, "-p", base, "-m", message).decode().strip()


def push_control(control: Path, remote: str, branch: str, base: str, commit: str, *,
                 record: tuple[Path, bytes] | None, git, timeout: float, expected_address: str | None = None) -> None:
    """Compare and swap one exact tip. Only explicit sync may supply a full fast-forward."""
    def inspect(*args):
        result = control_git(control, *args)
        if result.returncode:
            raise OperatorError("could not verify control publication")
        return result.stdout

    ref = f"refs/heads/{branch}"
    if (not re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", base) or len(commit) != len(base)
            or not re.fullmatch(r"[a-f0-9]+", commit) or commit == base):
        raise OperatorError("invalid control publication commits")
    inspect("check-ref-format", ref)
    if record is None:
        inspect("merge-base", "--is-ancestor", base, commit)
    else:
        relative, raw = record
        name = _publication_name(base, relative)
        headers = inspect("cat-file", "commit", commit).partition(b"\n\n")[0].split(b"\n")
        parents = [line for line in headers if line.startswith(b"parent ")]
        blob = git_blob_id(raw, base)
        if (parents != [b"parent " + base.encode()]
                or inspect("diff-tree", "-r", "--no-renames", "--ignore-submodules=none", "--name-only",
                           "--no-commit-id", "-z", base, commit) != name.encode() + b"\0"
                or inspect("ls-tree", "-z", commit, "--", name) != f"100644 blob {blob}\t{name}\0".encode()
                or inspect("cat-file", "blob", blob) != raw):
            raise OperatorError("control publication does not match its reservation")
    try:
        address = origin_address(control, remote)
        if expected_address is not None and address != expected_address:
            raise OperatorError("control destination changed before publication")
        git("push", "--no-follow-tags", "--recurse-submodules=no", f"--force-with-lease={ref}:{base}",
            "--", remote, f"{commit}^{{commit}}:{ref}", timeout=timeout)
    except subprocess.TimeoutExpired:
        pass

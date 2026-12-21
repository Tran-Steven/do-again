"""Separate sealed fixture only. No launchd registration or production cutover."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import runpy
import shutil
import signal
import stat
import sys
import time

ROOT = Path("/Library/Application Support/DoAgainReadFixture")
STAGE = ROOT / "staging"
CURRENT = ROOT / "current"
STATE = ROOT / "state"
PROBE_SECONDS = 30


def guard(valid):
    if not valid:
        raise RuntimeError("fixture installation or authority evidence invalid")


def file_pin(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def checksum_bytes(files, manifest_pin):
    expected = "".join(f"{value}  {name}\n" for name, value in sorted(files.items()))
    return (expected + manifest_pin + "  manifest.json\n").encode()


def inventory(root, *, preparing=False):
    files, directories = {}, []
    for folder, dirs, names in os.walk(root, onerror=walk_error):
        parent = Path(folder)
        for name in (*dirs, *names):
            path = parent / name
            member = path.relative_to(root).as_posix()
            info = path.lstat()
            guard(info.st_uid == os.geteuid() and not set("\r\n\\").intersection(member)
                  and (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode) and info.st_nlink == 1))
            if preparing and info.st_mode & 0o022:
                guard(os.geteuid() != 0)
                path.chmod(stat.S_IMODE(info.st_mode) & ~0o022)
            else:
                guard(not info.st_mode & 0o022)
            if stat.S_ISDIR(info.st_mode):
                directories.append(member)
            else:
                files[member] = path
    return files, sorted(directories)


def walk_error(error):
    raise error


def checked_manifest(root, checksum):
    files, directories = inventory(root)
    guard({"MANIFEST.sha256", "manifest.json"} <= files.keys() and file_pin(files["MANIFEST.sha256"]) == checksum)
    manifest_path = files["manifest.json"]
    manifest = json.loads(manifest_path.read_bytes())
    guard(manifest["schema_version"] == 2 and manifest["directories"] == directories
          and set(files) == set(manifest["files"]) | {"manifest.json", "MANIFEST.sha256"}
          and files["MANIFEST.sha256"].read_bytes() == checksum_bytes(manifest["files"], file_pin(manifest_path)))
    return manifest


def installed_package(root, checksum):
    guard(root in (STAGE, CURRENT) and Path(__file__).resolve() == root / "fixture.py")
    for path in (root, *root.parents):
        guard(not path.is_symlink() and path.stat().st_uid == 0 and not path.stat().st_mode & 0o022)
    for path in (root / "MANIFEST.sha256", root / "manifest.json", root / "install.py", root / "fixture.py"):
        guard(not path.is_symlink() and path.is_file() and path.stat().st_uid == 0
              and not path.stat().st_mode & 0o022 and path.stat().st_nlink == 1)
    manifest = checked_manifest(root, checksum)
    guard(file_pin(root / "install.py") == manifest["files"]["install.py"]
          and file_pin(root / "fixture.py") == manifest["files"]["fixture.py"])
    install = runpy.run_path(str(root / "install.py"))
    install["verify_stage"](root)
    sys.path.insert(0, str(root / "package"))
    from do_again.supervisor.fixture import validate_config
    config = json.loads((root / "config.json").read_bytes())
    project = validate_config(config)
    guard(config["source_sha"] == manifest["source_sha"] and "runtimes/git/bin/git-remote-https" in manifest["files"])
    return install, config, project


def install_closed(install, config, project):
    from do_again.supervisor.authority import AuthorityRegistry
    from do_again.supervisor.fixture import MAIN, require_parent_maintenance
    from do_again.supervisor.macos_execution import EXECUTION_ROOT, SOCKET_ROOT, ExecutionLedger
    from do_again.supervisor.macos_server import worktree_authority
    from do_again.supervisor.read_canary import _read

    require_parent_maintenance(config)
    import pwd
    import grp
    operator = pwd.getpwuid(config["operator_uid"])
    guard((operator.pw_gid, operator.pw_dir) == (config["operator_gid"], config["operator_home"]))
    try:
        grp.getgrnam(project.account)
    except KeyError:
        pass
    else:
        raise RuntimeError("dedicated fixture group already exists")
    for entry in (STATE, CURRENT, project.worktree.parent, Path(config["socket"])):
        guard(not entry.is_symlink() and not entry.exists())
    guard(worktree_authority(STAGE / "assigned") == MAIN)
    _read(STAGE / "assigned")
    for parent in (EXECUTION_ROOT, SOCKET_ROOT):
        if not parent.exists():
            install["secure_directory"](parent)
        guard(parent.resolve() == parent and parent.is_dir() and parent.stat().st_uid == 0
              and not parent.stat().st_mode & 0o022)
    STATE.mkdir(mode=0o700)
    project.worktree.parent.mkdir(mode=0o711)
    install["create_account"](config["projects"][0], STATE / "account.json", {"accounts": {}})
    os.rename(STAGE, CURRENT)
    for executable in install["runtime_executables"](config, CURRENT):
        executable.chmod(0o755)
    (CURRENT / "runtimes/git/bin/git-remote-https").chmod(0o755)
    shutil.copytree(CURRENT / "assigned", project.worktree)
    guard(worktree_authority(project.worktree) == MAIN)
    _read(project.worktree)
    registry = AuthorityRegistry(Path(config["authority_path"]), owner_uid=0)
    registry.initialize()
    guard(registry.set_intent(project.repo, "maintenance", goal_revision=file_pin(CURRENT / "manifest.json")) == 1)
    ExecutionLedger(STATE / "reads.sqlite")
    (STATE / "reads.sqlite").chmod(0o600)


def read_approval(config, expected):
    from do_again.core.schema import request_fingerprint
    from do_again.supervisor.fixture import grant, require_parent_maintenance
    from do_again.supervisor.macos_execution import private_root_file

    for name in ("approval.json", "native-proof.json"):
        private_root_file(STATE / name)
    binding = json.loads((STATE / "approval.json").read_bytes())
    proof = json.loads((STATE / "native-proof.json").read_bytes())
    manifest = file_pin(CURRENT / "manifest.json")
    guard(request_fingerprint(binding) == expected and binding == grant(
        config, binding["request"], manifest_sha256=manifest,
        native_proof_sha256=file_pin(STATE / "native-proof.json"),
        destination_sha256=binding["destination_sha256"], control_tip=binding["control_tip"]))
    guard(proof["manifest_sha256"] == manifest and proof["config_sha256"] == request_fingerprint(config)
          and proof["maintenance_sha256"] == require_parent_maintenance(config)
          and proof["destination_sha256"] == binding["destination_sha256"]
          and proof["control_tip"] == binding["control_tip"]
          and proof["verified"] is True and proof["scope"] == "isolated-read-boundary-v1"
          and proof["checks"] == ["dedicated_uid", "root_peer", "wrong_peer_denied", "other_projects_denied",
                                  "immutable_files", "commands_denied", "maintenance_denied",
                                  "private_remote", "account_destination", "ordinary_chat_route"])
    return binding


class _WindowEnded(BaseException):
    """Escape broker request handlers even during a blocking operation."""


@contextmanager
def foreground_window(seconds):
    """Use a socket deadline and a separate process timer. Launchers can mask or ignore signals."""
    guard(0 < seconds <= 300)
    deadline = time.monotonic() + seconds
    signals = {signal.SIGALRM, signal.SIGTERM}
    saved = {s: signal.getsignal(s) for s in signals}
    mask = signal.pthread_sigmask(signal.SIG_BLOCK, signals)

    def expired(number, frame):
        raise _WindowEnded(number)

    try:
        for s in signals:
            signal.signal(s, expired)
        remaining = deadline - time.monotonic()
        guard(remaining > 0)
        signal.setitimer(signal.ITIMER_REAL, remaining)
        signal.pthread_sigmask(signal.SIG_UNBLOCK, signals)
        yield deadline
    except _WindowEnded as exc:
        if exc.args[0] != signal.SIGALRM:
            raise SystemExit("fixture stopped") from None
    finally:
        signal.pthread_sigmask(signal.SIG_BLOCK, signals)
        signal.setitimer(signal.ITIMER_REAL, 0)
        for s, handler in saved.items():
            signal.signal(s, handler)
        signal.pthread_sigmask(signal.SIG_SETMASK, mask)


def probe_closed(config, project):
    from do_again.supervisor.authority import AuthorityRegistry
    from do_again.supervisor.fixture import FixtureBroker, require_parent_maintenance
    from do_again.supervisor.macos_execution import ExecutionLedger, load_configuration, private_root_file
    from do_again.supervisor.macos_server import serve_project

    guard(load_configuration(CURRENT / "config.json") == config)
    require_parent_maintenance(config)
    private_root_file(STATE / "reads.sqlite")
    registry = AuthorityRegistry(Path(config["authority_path"]), owner_uid=0)
    status = registry.status(project.repo)
    guard(status["intent"] == "maintenance" and status["epoch"] == 1)

    def refuse():
        raise RuntimeError("closed boundary probe grants no read or notice")

    broker = FixtureBroker(config, registry, ExecutionLedger(STATE / "reads.sqlite"), STATE, refuse)
    with foreground_window(PROBE_SECONDS) as deadline:
        serve_project(config, config["projects"][0], broker, deadline=deadline)


def attended(config, project, approval, *, close=False):
    from do_again.core import read_canary as c
    from do_again.core.schema import parse_utc, utc_now
    from do_again.supervisor.authority import AuthorityRegistry
    from do_again.supervisor.fixture import FixtureBroker
    from do_again.supervisor.macos_execution import ExecutionLedger, load_configuration, private_root_file
    from do_again.supervisor.macos_server import serve_project

    registry = AuthorityRegistry(Path(config["authority_path"]), owner_uid=0)
    previous = registry.status(project.repo)
    if close:
        if previous["intent"] == "active":
            registry.set_intent(project.repo, "maintenance", goal_revision=previous["goal_revision"])
        return
    guard(load_configuration(CURRENT / "config.json") == config)
    private_root_file(STATE / "reads.sqlite")
    private_root_file(STATE / "authority.sqlite")
    guard(Path(sys.executable).resolve() == Path(config["python"]))
    binding = read_approval(config, approval)
    request = binding["request"]
    c.validate(request, request["request_id"], binding["request_fingerprint"])
    ledger = ExecutionLedger(STATE / "reads.sqlite")
    guard(not ledger.pending(project.key))
    broker = FixtureBroker(config, registry, ledger, STATE, lambda: read_approval(config, approval))

    remaining = (parse_utc(request["expires_at_utc"]) - utc_now()).total_seconds()
    try:
        with foreground_window(remaining) as deadline:
            if previous["intent"] == "maintenance" and previous["epoch"] == 1:
                guard(previous["goal_revision"] == binding["manifest_sha256"])
                guard(registry.set_intent(project.repo, "active", goal_revision=approval) == 2)
            else:
                guard(previous["intent"] == "active" and previous["epoch"] == 2
                      and previous["goal_revision"] == approval)
            serve_project(config, config["projects"][0], broker, deadline=deadline)
    finally:
        current = registry.status(project.repo)
        if current["intent"] == "active" and current["goal_revision"] == approval:
            registry.set_intent(project.repo, "maintenance", goal_revision=approval)


def main():
    guard(sys.platform == "darwin" and os.geteuid() == 0 and sys.flags.isolated
          and sys.flags.no_site and sys.flags.dont_write_bytecode)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--checksums", required=True)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--install-closed", action="store_true")
    group.add_argument("--probe-closed", action="store_true")
    group.add_argument("--attended-approval")
    group.add_argument("--close", action="store_true")
    args = parser.parse_args()
    os.umask(0o077)
    install, config, project = installed_package(STAGE if args.install_closed else CURRENT, args.checksums)
    if args.install_closed:
        install_closed(install, config, project)
    elif args.close:
        attended(config, project, None, close=True)
    else:
        with (STATE / "owner.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if args.probe_closed:
                probe_closed(config, project)
            else:
                attended(config, project, args.attended_approval)


if __name__ == "__main__":
    main()

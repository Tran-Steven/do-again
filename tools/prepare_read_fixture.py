"""Build a separate unprivileged fixture stage. No registration, push, or startup."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import pwd
import shutil
import subprocess
import sys

import prepare_macos_supervisor as build


def _git(root, *argv, data=None):
    return subprocess.run(["git", "-C", str(root), "-c", "core.hooksPath=/dev/null",
                           "-c", "core.fsmonitor=false", "-c", "core.autocrlf=false",
                           "-c", "core.logAllRefUpdates=false", *argv],
                          env={"PATH": os.environ["PATH"], "HOME": str(root),
                               "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null",
                               "GIT_TERMINAL_PROMPT": "0"},
                          input=data, check=True, capture_output=True, timeout=10).stdout.decode().strip()


def checkout(repo: Path, *, client=False):
    from do_again.core import read_canary as c
    from do_again.supervisor.fixture import check

    repo.mkdir(mode=0o700)
    _git(repo, "init", "--object-format=sha1", "--template=", "-b", "main")
    (repo / c.NAME).write_bytes(c.DATA)
    _git(repo, "add", "--", c.NAME)
    check(_git(repo, "write-tree") == c.TREE)
    check(_git(repo, "hash-object", "-t", "commit", "-w", "--stdin", data=c.COMMIT) == c.HEAD)
    _git(repo, "update-ref", "refs/heads/main", c.HEAD)
    if client:
        exclude = repo / ".git/info/exclude"
        exclude.parent.mkdir(exist_ok=True)
        exclude.write_bytes(b"/do-again.toml\n")
        (repo / "do-again.toml").write_bytes(c.SETTINGS)
        _git(repo, "remote", "add", "origin", c.ORIGIN)
    check(_git(repo, "rev-parse", "HEAD") == c.HEAD and _git(repo, "branch", "--show-current") == "main"
          and not _git(repo, "status", "--porcelain"))


def prepare_client(config):
    from do_again.core import read_canary as c
    from do_again.supervisor.fixture import check, validate_config

    project = validate_config(config)
    home = Path(config["client_home"])
    check(not home.parent.exists() and not home.parent.is_symlink())
    home.parent.mkdir(mode=0o700)
    checkout(project.repo, client=True)
    root = home / "projects" / project.key[:12]
    (root / "state").mkdir(parents=True, mode=0o700)
    (root / "policy.json").write_bytes(c.POLICY)
    control = root / "control"
    control.mkdir(mode=0o700)
    _git(control, "init", "--object-format=sha1", "--template=", "-b", c.CONTROL)
    _git(control, "remote", "add", "origin", c.ORIGIN)
    _git(control, "config", "user.name", "Read Fixture")
    _git(control, "config", "user.email", "fixture@example.invalid")
    return control


def stage_request(control, request):
    from do_again.core import read_canary as c
    from do_again.core.persistence import reserve_bytes
    from do_again.core.schema import canonical_json, request_fingerprint
    from do_again.supervisor.fixture import check

    rid = request["request_id"]
    fingerprint = request_fingerprint(request)
    c.validate(request, rid, fingerprint)
    check(request["expected"]["repo_head"] == c.HEAD and not control.is_symlink()
          and control.resolve() == control and {p.name for p in control.iterdir()} == {".git"}
          and _git(control, "symbolic-ref", "HEAD") == "refs/heads/" + c.CONTROL
          and not _git(control, "for-each-ref") and not _git(control, "ls-files")
          and _git(control, "remote", "get-url", "origin") == c.ORIGIN)
    path = control / "automation/do_again/requests" / (rid + ".json")
    reserve_bytes(path, canonical_json(request) + b"\n")
    _git(control, "add", "--", path.relative_to(control).as_posix())
    _git(control, "-c", "user.name=Read Fixture", "-c", "user.email=fixture@example.invalid",
         "commit", "-m", "Register one bounded read")
    return dict(request_id=rid, request_fingerprint=fingerprint, control_tip=_git(control, "rev-parse", "HEAD"))


def file_hash(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def seal_https(payload):
    from do_again.supervisor.fixture import check

    git = build.apple_git()
    directory = payload / "runtimes/git/bin"
    check(file_hash(git) == file_hash(directory / "git"))
    core = git.parent.parent / "libexec/git-core"
    source = (core / "git-remote-https").resolve(strict=True)
    check(source.parent == core and source.name in ("git-remote-http", "git-remote-https") and source.is_file())
    target = directory / "git-remote-https"
    with source.open("rb") as src, target.open("xb") as dest:
        shutil.copyfileobj(src, dest)
    try:
        subprocess.run(["/usr/bin/codesign", "--verify", "--strict", "-R",
                        '=anchor apple and identifier "com.apple.git-remote-http"', str(target)],
                       timeout=15, check=True, capture_output=True)
        target.chmod(0o755)
    except BaseException:
        target.unlink(missing_ok=True)
        raise


def check_client_package(payload):
    from do_again.supervisor.fixture import check

    python = payload / "runtimes/python/bin/python3"
    git = payload / "runtimes/git/bin/git"
    env = dict(PATH=str(git.parent) + ":/usr/bin:/bin", HOME=str(payload), GIT_EXEC_PATH=str(git.parent),
               GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL="/dev/null", GIT_ALLOW_PROTOCOL="https",
               GIT_TERMINAL_PROMPT="0")
    path = subprocess.check_output([str(git), "--exec-path"], env=env, cwd=payload,
                                   stderr=subprocess.PIPE, timeout=10, text=True)
    check(path.strip() == str(git.parent))
    probe = """import sys
from pathlib import Path
package = Path(sys.argv[1])
sys.path.insert(0, str(package))
from do_again.service import daemon, canary
from do_again.supervisor.fixture import check, verify_git_path
check(all(Path(module.__file__).is_relative_to(package) for name, module in sys.modules.items()
          if name == 'do_again' or name.startswith('do_again.')))
verify_git_path(Path(sys.argv[2]))
"""
    subprocess.run([str(python), "-I", "-S", "-B", "-c", probe, str(payload / "package"), str(git)],
                   env=env, cwd=payload, check=True, capture_output=True, timeout=15)


def stage(source, output, config):
    from do_again.core import read_canary as c
    from do_again.core.schema import canonical_json, request_fingerprint
    from do_again.supervisor.fixture import check, validate_config

    validate_config(config)
    revision = config["source_sha"]
    check(output.resolve() == output and not output.exists() and not output.is_symlink()
          and build.git(source, "rev-parse", "HEAD") == revision)
    output.mkdir(mode=0o700)
    payload = output / "payload"
    payload.mkdir()
    build.stage_package(source, revision, payload)
    (payload / "bootstrap.py").unlink()
    (payload / "fixture.py").write_bytes(subprocess.check_output(
        ["git", "-C", str(source), "show", revision + ":tools/read_fixture_install.py"]))
    checkout(payload / "assigned")
    (payload / "policy.json").write_bytes(c.POLICY)
    (payload / "config.json").write_bytes(canonical_json(config) + b"\n")
    build.seal_runtime(payload)
    build.seal_git(payload)
    seal_https(payload)
    check_client_package(payload)
    files = {}
    for path in sorted(payload.rglob("*")):
        check(not path.is_symlink() and (path.is_dir() or path.is_file() and path.stat().st_nlink == 1))
        if path.is_file():
            name = path.relative_to(payload).as_posix()
            check(not set("\r\n\\").intersection(name))
            files[name] = file_hash(path)
    check("runtimes/python/bin/python3" in files and "runtimes/git/bin/git" in files
          and "runtimes/git/bin/git-remote-https" in files and "package/do_again/supervisor/fixture.py" in files)
    manifest = dict(schema_version=1, source_sha=revision, files=files)
    (payload / "manifest.json").write_bytes(canonical_json(manifest) + b"\n")
    digest = file_hash(payload / "manifest.json")
    body = "".join(f"{value}  {name}\n" for name, value in sorted(files.items()))
    (payload / "MANIFEST.sha256").write_bytes((body + f"{digest}  manifest.json\n").encode())
    expired = c.request("fixture-expired-0001", "2000-01-01T00:00:00Z")
    (output / "expired-example.json").write_bytes(canonical_json(expired) + b"\n")
    return dict(source_sha=revision, package_sha256=request_fingerprint(
                    {k: v for k, v in files.items() if k.startswith("package/")}),
                python_sha256=files["runtimes/python/bin/python3"], git_sha256=files["runtimes/git/bin/git"],
                git_https_sha256=files["runtimes/git/bin/git-remote-https"],
                policy_sha256=files["policy.json"], manifest_sha256=digest,
                config_sha256=request_fingerprint(config), checksums_sha256=file_hash(payload / "MANIFEST.sha256"),
                expired_example=request_fingerprint(expired), maintenance=True, production_ready=False)


def main():
    if sys.platform != "darwin" or os.geteuid() == 0:
        raise SystemExit("prepare only as the Mac operator")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--client-only", action="store_true")
    args = parser.parse_args()
    source = Path(__file__).resolve().parents[1]
    if build.git(source, "status", "--porcelain"):
        raise SystemExit("require a clean reviewed source")
    sys.path.insert(0, str(source / "src"))
    from do_again.supervisor.fixture import check, configuration, existing_installation
    owner = pwd.getpwuid(os.getuid())
    revision = build.git(source, "rev-parse", "HEAD")
    if args.client_only:
        config = json.loads((args.output / "payload/config.json").read_bytes())
        check(config["source_sha"] == revision and config["operator_uid"] == owner.pw_uid
              and config["operator_home"] == owner.pw_dir)
        pin, _ = existing_installation(Path(owner.pw_dir), owner.pw_uid, config["projects"][0]["uid"])
        check(pin == config["existing_manifest_sha256"])
        prepare_client(config)
        return
    candidate = build.available_ids()[0]
    pin, _ = existing_installation(Path(owner.pw_dir), owner.pw_uid, candidate)
    config = configuration(Path(owner.pw_dir), owner.pw_uid, owner.pw_gid, candidate, revision, parent=pin)
    print(json.dumps(stage(source, args.output, config), sort_keys=True))


if __name__ == "__main__":
    main()

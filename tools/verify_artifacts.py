from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import venv
import zipfile
from collections import Counter
from pathlib import Path


def run(argv, *, cwd, env=None):
    subprocess.run([str(value) for value in argv], cwd=cwd, env=env, check=True)


def sources(root):
    tracked = subprocess.check_output(["git", "ls-files", "-z", "src/do_again"], cwd=root)
    return {name.removeprefix("src/"): (root / name).read_bytes()
            for name in tracked.decode().split("\0") if name}


def verify_test_tree(root):
    tests = root / "tests"
    files = subprocess.check_output(["git", "ls-files", "-z", "tests"], cwd=root).decode().split("\0")
    modules = [root / path for path in files if Path(path).match("test_*.py")]
    if not any(path.parent == tests / "chat" for path in modules):
        raise SystemExit("No packaged Chat checks found")
    for path in modules:
        folder = path.parent
        while folder != tests:
            if not folder.name.isidentifier() or not (folder / "__init__.py").is_file():
                raise SystemExit(f"unittest discovery would skip {path.relative_to(root)}")
            folder = folder.parent
    return tests


def verify_package(expected, names, read):
    counts = Counter(names)
    if counts != Counter(expected.keys()):
        raise SystemExit(f"Package membership mismatch: {sorted(counts.keys() ^ expected.keys())}")
    for name, content in expected.items():
        if read(name) != content:
            raise SystemExit(f"Packaged bytes changed for {name}")


def verify_sealed_source(root, expected):
    from prepare_macos_supervisor import git, stage_package
    revision = git(root, "rev-parse", "HEAD")
    with tempfile.TemporaryDirectory() as tmp:
        payload = Path(tmp)
        stage_package(root, revision, payload)
        package = payload / "package"
        files = [p.relative_to(package).as_posix() for p in package.rglob("*") if p.is_file()]
        verify_package(expected, files, lambda name: (package / name).read_bytes())
        for dest, name in (("bootstrap.py", "macos_supervisor_bootstrap.py"), ("install.py", "macos_supervisor_install.py")):
            if (payload / dest).read_bytes() != (root / "tools" / name).read_bytes():
                raise SystemExit("Sealed supervisor entrypoint drift")
        run([sys.executable, "-I", "-S", "-B", "-c",
             "import sys;sys.path.insert(0,'package');from do_again.service import daemon,canary;"
             "from do_again.supervisor import macos_server, read_canary"], cwd=payload)


def verify_archive(archive, prefix, expected, *, npm=False):
    with tarfile.open(archive) as contents:
        names = []
        for item in contents.getmembers():
            if item.name.endswith("/legacy_executor.py") or item.name.startswith(prefix.split("/")[0] + "/tests/"):
                raise SystemExit("Offline regression fixtures must not ship")
            if item.name.startswith(prefix + "do_again/") and not item.isdir():
                if not item.isfile():
                    raise SystemExit("Unexpected package entry")
                names.append(item.name.removeprefix(prefix))
        verify_package(expected, names, lambda name: contents.extractfile(prefix + name).read())
        if npm:
            launcher = contents.getmember("package/bin/do-again.js")
            if not launcher.isfile() or not launcher.mode & 0o111:
                raise SystemExit("npm launcher is not executable")


def main():
    root = Path(__file__).resolve().parents[1]
    tests = verify_test_tree(root)
    version = json.loads((root / "package.json").read_text())["version"]
    wheel = root / "dist" / f"do_again-{version}-py3-none-any.whl"
    sdist = root / "dist" / f"do_again-{version}.tar.gz"
    npm = shutil.which("npm")
    if not npm:
        raise SystemExit("npm is required to verify both distributions")
    run([npm, "pack", "--ignore-scripts"], cwd=root)
    node_archive = root / f"do-again-{version}.tgz"
    expected = sources(root)
    verify_sealed_source(root, expected)
    with zipfile.ZipFile(wheel) as archive:
        if any(n.startswith("tests/") or n.endswith("/legacy_executor.py") for n in archive.namelist()):
            raise SystemExit("Offline regression fixtures must not ship")
        names = [n for n in archive.namelist() if n.startswith("do_again/") and not n.endswith("/")]
        verify_package(expected, names, archive.read)
    verify_archive(sdist, f"do_again-{version}/src/", expected)
    verify_archive(node_archive, "package/src/", expected, npm=True)
    with tempfile.TemporaryDirectory(prefix="do-again-artifacts-") as temporary:
        base = Path(temporary)
        env = dict(os.environ)
        env.pop("PYTHONPATH", None)
        env["DO_AGAIN_HOME"] = str(base / "home")
        for name, artifact in [("wheel", wheel), ("sdist", sdist)]:
            target = base / name
            venv.EnvBuilder(with_pip=True).create(target)
            scripts = target / ("Scripts" if os.name == "nt" else "bin")
            python = scripts / ("python.exe" if os.name == "nt" else "python")
            run([python, "-m", "pip", "install", artifact], cwd=base, env=env)
            run([python, "-I", "-B", "-c",
                 "from unittest import TestCase; from do_again.core.executor import LocalExecutor; "
                 "from do_again.core.schema import OperatorError; "
                 "TestCase().assertRaises(OperatorError, LocalExecutor, repo=None, policy_path=None, state_dir=None)"],
                cwd=base, env=env)
            run([scripts / ("do-again.exe" if os.name == "nt" else "do-again"), "--help"], cwd=base, env=env)
            run([python, "-m", "unittest", "discover", "-s", tests / "chat", "-t", tests], cwd=base, env=env)
        node_target = base / "npm"
        run([npm, "install", "--prefix", node_target, "--no-audit", "--no-fund", node_archive], cwd=base, env=env)
        launcher = node_target / "node_modules" / "do-again" / "bin" / "do-again.js"
        run([shutil.which("node"), launcher, "--help"], cwd=base, env=env)
    print("ARTIFACT_INSTALLS_OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

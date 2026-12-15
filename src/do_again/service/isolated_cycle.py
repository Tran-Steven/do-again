"""Explicit, isolated coding-cycle primitive; not an unattended agent.

Only a pinned source snapshot is modified. Model-supplied code is executed in a
network-disabled, unprivileged container with no host home or Docker socket.
Fail closed when the required container runtime/image is unavailable.
"""
from __future__ import annotations

from concurrent.futures import Future
import hashlib
import io
import os
from pathlib import Path, PurePosixPath
import re
import signal
import subprocess
import tarfile
import tempfile
import threading
import time

from ..core.schema import OperatorError, atomic_json, request_fingerprint

IMAGE_RE = re.compile(r"[a-z0-9._/-]+@sha256:[a-f0-9]{64}\Z")
HEAD_RE = re.compile(r"[a-f0-9]{40,64}\Z")
SUFFIXES = {".py", ".js", ".jsx", ".ts", ".tsx", ".json", ".md", ".css", ".html"}
FIXED_TEST_SUITES = {
    "python": ("python", "-m", "unittest", "discover", "-s", "tests"),
    "npm": ("npm", "test", "--", "--run"),
    "pytest": ("python", "-m", "pytest", "-q", "-p", "no:cacheprovider"),
    "bun": ("bun", "test"),
}
TEST_COMMANDS = {
    ("python", "-m", "unittest", "discover"),
    ("python3", "-m", "unittest", "discover"),
    ("python3", "-m", "unittest", "discover", "-s", "tests"),
    *FIXED_TEST_SUITES.values(),
}


def _stop_process(proc: subprocess.Popen) -> None:
    try:
        if os.name == "posix" and os.getsid(proc.pid) == proc.pid and os.getpgid(proc.pid) == proc.pid:
            os.killpg(proc.pid, signal.SIGKILL)
        else:
            proc.kill()
    except ProcessLookupError:
        pass
    except PermissionError:
        if proc.poll() is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            except PermissionError as exc:
                if proc.poll() is None:
                    raise OperatorError("could not stop the owned isolated process") from exc
    try:
        proc.wait(timeout=2)
    except subprocess.TimeoutExpired as exc:
        raise OperatorError("isolated process did not stop within its cleanup deadline") from exc


def _limited_output(argv: list[str], *, limit: int, timeout: float, env=None) -> subprocess.CompletedProcess:
    deadline = time.monotonic() + timeout
    captured = Future()
    proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT if env is None else subprocess.DEVNULL,
                            start_new_session=os.name == "posix", env=env)

    def drain():
        try:
            with proc.stdout as stream:
                data = io.BytesIO()
                while block := stream.read1(65536):
                    if data.tell() + len(block) > limit:
                        raise OperatorError("isolated process exceeded its output limit")
                    data.write(block)
            captured.set_result(data.getvalue())
        except Exception as exc:
            captured.set_exception(exc)

    try:
        threading.Thread(target=drain, daemon=True).start()
        output = captured.result(timeout=max(deadline - time.monotonic(), 0))
        code = proc.wait(timeout=max(deadline - time.monotonic(), 0))
        return subprocess.CompletedProcess(argv, code, output, b"")
    except (TimeoutError, subprocess.TimeoutExpired) as exc:
        raise OperatorError("isolated process exceeded its time limit") from exc
    finally:
        if proc.returncode is None:
            _stop_process(proc)


def _git(cwd: Path, *args: str, stdin: bytes | None = None, limit: int | None = None) -> subprocess.CompletedProcess:
    env = dict(os.environ, GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
               GIT_TERMINAL_PROMPT="0", GIT_OPTIONAL_LOCKS="0", GIT_NO_LAZY_FETCH="1", GIT_NO_REPLACE_OBJECTS="1")
    argv = ["git", "-c", "core.hooksPath=/dev/null", "-c", "commit.gpgsign=false", "-C", str(cwd), *args]
    if limit is not None:
        result = _limited_output(argv, limit=limit, timeout=90, env=env)
    else:
        result = subprocess.run(argv, input=stdin, capture_output=True, timeout=90, env=env)
    if result.returncode:
        raise OperatorError("isolated Git operation failed: " + args[0])
    return result


def _path(value: str) -> PurePosixPath:
    if not isinstance(value, str) or "\x00" in value or "\\" in value:
        raise OperatorError("invalid relative coding path")
    item = PurePosixPath(value)
    if (item.is_absolute() or not item.parts or
            any(part in {".", "..", ".git"} for part in item.parts)
            or item.suffix not in SUFFIXES):
        raise OperatorError("coding path escapes allowed source files")
    return item


def _export(repo: Path, workspace: Path, sha: str) -> set[str]:
    archive = _git(repo, "archive", "--format=tar", sha, limit=100_000_000).stdout
    tracked = set()
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:") as tar:
        for member in tar:
            name = member.name.rstrip("/")
            if not name:
                continue
            item = PurePosixPath(name)
            if (item.is_absolute() or any(p in {".", "..", ".git"} for p in item.parts)
                    or "\\" in name):
                raise OperatorError("unsafe source archive path")
            target = workspace.joinpath(*item.parts)
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
            elif member.isfile():
                if member.size > 10_000_000:
                    raise OperatorError("oversized source archive member")
                target.parent.mkdir(parents=True, exist_ok=True)
                stream = tar.extractfile(member)
                if stream is None:
                    raise OperatorError("unreadable source archive member")
                target.write_bytes(stream.read())
                tracked.add(name)
            else:
                # No symlinks, hardlinks, device files, or fifos in the
                # separately executable snapshot.
                raise OperatorError("source snapshot contains unsupported special files")
    return tracked


def _python_counts(lines: list[str]) -> tuple[int, int, int] | None:
    summaries = [item for item in lines if item.startswith("Ran ")]
    if len(summaries) != 1 or not lines or len(lines) < 2 or lines[-2] != summaries[0]:
        return None
    ran = re.fullmatch(r"Ran (\d{1,8}) tests? in \d+(?:\.\d+)?s", lines[-2])
    end = re.fullmatch(r"OK(?: \(([^()]+)\))?", lines[-1])
    if not ran or not end:
        return None
    excluded = {}
    if end[1]:
        for field in end[1].split(", "):
            row = re.fullmatch(r"(skipped|expected failures)=(\d{1,8})", field)
            if not row or row[1] in excluded:
                return None
            excluded[row[1]] = int(row[2])
    return int(ran[1]) - sum(excluded.values()), excluded.get("skipped", 0), excluded.get("expected failures", 0)


def _bun_counts(lines: list[str]) -> tuple[int, int, int] | None:
    values = {}
    total = None
    for line in lines:
        if line.startswith("Ran "):
            summary = re.fullmatch(r"Ran (\d{1,8}) tests? across (\d{1,8}) files?\.?(?: \[[^\]]+\])?", line)
            if total is not None or not summary or int(summary[2]) <= 0:
                return None
            total = int(summary[1])
        row = re.fullmatch(r"(\d{1,8}) (pass|fail|skip|todo)", line)
        if row:
            if row[2] in values:
                return None
            values[row[2]] = int(row[1])
    passed = values.get("pass", 0)
    skipped = values.get("skip", 0) + values.get("todo", 0)
    if values.get("fail") != 0 or total is not None and passed + skipped != total:
        return None
    return passed, skipped, 0


def _case_counts(stats: str, total: int | None) -> tuple[int, int, int] | None:
    counts = {}
    for item in re.split(r"\s*[,|]\s*", stats):
        row = re.fullmatch(r"(\d{1,8}) (passed|skipped|todo|xfailed|warnings?)", item)
        if not row or row[2] in counts:
            return None
        counts[row[2]] = int(row[1])
    passed = counts.get("passed", 0)
    skipped = counts.get("skipped", 0) + counts.get("todo", 0)
    expected = counts.get("xfailed", 0)
    if total is not None and passed + skipped + expected != total:
        return None
    return passed, skipped, expected


def _summary_counts(lines: list[str], suite: str) -> tuple[int, int, int] | None:
    if suite == "python":
        return _python_counts(lines)
    if suite == "bun":
        return _bun_counts(lines)
    if suite == "pytest":
        rows = [line.strip("= ") for line in lines if re.match(r"^\d+ \w+.* in ", line.strip("= "))]
        if (len(rows) != 1 or rows[0] != lines[-1].strip("= ")
                or not re.fullmatch(r".+ in \d+(?:\.\d+)?s(?: \(\d+:\d+:\d+\))?", rows[0])):
            return None
        return _case_counts(rows[0].rsplit(" in ", 1)[0], None)
    found = {}
    for line in lines:
        if not re.match(r"^(Tests|Test Suites|Test Files)(?:\s|:)", line):
            continue
        row = re.fullmatch(r"(Tests|Test Suites|Test Files):?\s+(.+?)(?:\s+\((\d{1,8})\)|,\s*(\d{1,8}) total)", line)
        if not row or row[1] in found:
            return None
        counts = _case_counts(row[2], int(row[3] or row[4]))
        if not counts or counts[0] <= 0:
            return None
        found[row[1]] = counts
    return found.get("Tests")


def _test_report(argv: list[str], output: bytes, elapsed_ms: int) -> dict | None:
    suite = next((name for name, cmd in FIXED_TEST_SUITES.items() if tuple(argv) == cmd), "python")
    text = re.sub(r"\033\[[0-9;]*m", "", output.decode("utf-8", "replace"))
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    for line in lines:
        if (len(line) > 512 and line.startswith(("Tests", "Test Files", "Test Suites"))
                or re.search(r"(?i)^(?:FAILED\b|FAIL\b|ERROR\b|FATAL\b|no test(?: files|s) (?:found|ran)\b"
                             r"|(?:ran|found|collected) 0 (?:tests?|items?)\b)|\b[1-9]\d* (?:fail(?:ed)?|errors?)\b", line)):
            return None
    counts = _summary_counts(lines, suite)
    if not counts or counts[0] <= 0:
        return None
    return {
        "suite": suite, "passed": counts[0], "skipped": counts[1],
        "expected_failures": counts[2], "elapsed_ms": elapsed_ms,
        "output_bytes": len(output), "output_sha256": hashlib.sha256(output).hexdigest(),
    }


def _container_result(cmd: list[str]) -> subprocess.CompletedProcess:
    with tempfile.TemporaryDirectory(prefix="do-again-test-") as root:
        cid = Path(root) / "id"
        try:
            return _limited_output([*cmd[:2], "--cidfile=" + str(cid), *cmd[2:]],
                                   limit=1_048_576, timeout=240)
        except (OSError, OperatorError) as exc:
            if cid.is_file() and re.fullmatch(r"[a-f0-9]{64}", value := cid.read_text().strip()):
                subprocess.run(["docker", "rm", "--force", value], stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, timeout=15)
            raise OperatorError("bounded offline container test unavailable") from exc


def _docker_test(workspace: Path, image: str, argv: list[str]) -> dict | None:
    if not IMAGE_RE.fullmatch(image):
        raise OperatorError("test image must be pinned by immutable SHA-256 digest")
    if (not isinstance(argv, list) or not all(isinstance(arg, str) for arg in argv)
            or tuple(argv) not in TEST_COMMANDS):
        raise OperatorError("test command is not an admitted fixed test runner")
    # Never pull automatically: image preparation is an explicit user action.
    inspect = subprocess.run(["docker", "image", "inspect", image],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15)
    if inspect.returncode:
        raise OperatorError("pinned offline test image is not installed")
    cmd = [
        "docker", "run", "--rm", "--pull=never", "--network=none",
        "--read-only", "--log-driver=none", "--cap-drop=ALL", "--security-opt=no-new-privileges",
        "--pids-limit=128", "--memory=2g", "--cpus=2",
        "--user=65534:65534",
        "--tmpfs=/tmp:rw,nosuid,nodev,size=64m,mode=1777",
        "--env=PYTHONDONTWRITEBYTECODE=1",
        "--env=HOME=/tmp",
        "--env=XDG_CACHE_HOME=/tmp/.cache",
        "--env=BUN_INSTALL_CACHE_DIR=/tmp/bun-cache",
        "--mount=type=bind,source=" + str(workspace) + ",target=/workspace,readonly",
        "--workdir=/workspace", image, *argv,
    ]
    started = time.monotonic_ns()
    result = _container_result(cmd)
    if result.returncode:
        return None
    return _test_report(argv, result.stdout, (time.monotonic_ns() - started) // 1_000_000)


def run_isolated_cycle(repo: Path, manifest: dict, *, image: str, output_dir: Path) -> dict:
    """Apply an exact-head patch, test offline, commit in temp snapshot, save receipt.

    Never edits the input repository, publishes Git refs, or submits messages.
    A successful receipt means *only* the submitted patch passed the specified
    isolated test command; it is not an autonomous ChatGPT planning cycle.
    """
    repo = Path(repo).resolve()
    output_dir = Path(output_dir).resolve()
    if output_dir == repo or repo in output_dir.parents:
        raise OperatorError("receipt output must be outside source repository")
    if (not isinstance(manifest, dict) or set(manifest) !=
            {"expected_head", "changes", "test_command"}
            or not isinstance(manifest["expected_head"], str)
            or not HEAD_RE.fullmatch(manifest["expected_head"])):
        raise OperatorError("isolated coding manifest identity invalid")
    changes = manifest["changes"]
    if not isinstance(changes, list) or not 1 <= len(changes) <= 10:
        raise OperatorError("isolated cycle requires 1 to 10 exact file changes")
    if _git(repo, "rev-parse", "HEAD").stdout.decode().strip() != manifest["expected_head"]:
        raise OperatorError("source HEAD changed since authorization")
    if _git(repo, "status", "--porcelain", "--untracked-files=all").stdout.strip():
        raise OperatorError("source workspace is dirty; isolate before editing")
    with tempfile.TemporaryDirectory(prefix="do-again-isolated-") as temp:
        snapshot = Path(temp) / "snapshot"
        snapshot.mkdir(mode=0o777)
        tracked = _export(repo, snapshot, manifest["expected_head"])
        planned: dict[str, bytes] = {}
        for item in changes:
            if not isinstance(item, dict) or set(item) != {"path", "before_sha256", "content"}:
                raise OperatorError("coding change fields differ")
            path = _path(item["path"])
            if (str(path) not in tracked or str(path) in planned
                    or not isinstance(item["before_sha256"], str)
                    or not re.fullmatch("[a-f0-9]{64}", item["before_sha256"])
                    or not isinstance(item["content"], str)):
                raise OperatorError("coding change identity invalid or path not tracked")
            before = snapshot.joinpath(*path.parts).read_bytes()
            if hashlib.sha256(before).hexdigest() != item["before_sha256"]:
                raise OperatorError("file content does not match authorized base")
            content = item["content"].encode("utf-8")
            if len(content) > 128_000:
                raise OperatorError("coding change exceeds size bound")
            planned[str(path)] = content
        _git(snapshot, "init", "-q")
        _git(snapshot, "add", "-f", "--all")
        _git(snapshot, "-c", "user.name=Do Again Fixture", "-c",
             "user.email=do-again@invalid.example", "commit", "-qm", "isolated baseline")
        for name, content in planned.items():
            (snapshot / name).write_bytes(content)
        report = _docker_test(snapshot, image, manifest["test_command"])
        if not report:
            raise OperatorError("isolated coding test failed; no patch commit or receipt")
        for name, content in planned.items():
            if (snapshot / name).read_bytes() != content:
                raise OperatorError("test unexpectedly modified candidate source")
        changed = set(_git(snapshot, "diff", "--name-only").stdout.decode().splitlines())
        if changed != set(planned):
            raise OperatorError("candidate contains unintended changes")
        _git(snapshot, "add", "--", *sorted(planned))
        _git(snapshot, "-c", "user.name=Do Again Fixture", "-c",
             "user.email=do-again@invalid.example", "commit", "-qm", "validated isolated change")
        commit = _git(snapshot, "rev-parse", "HEAD").stdout.decode().strip()
        patch = _git(snapshot, "format-patch", "-1", "--stdout", limit=800_000).stdout
        if len(patch) > 800_000:
            raise OperatorError("candidate patch exceeds output bound")
        output_dir.mkdir(parents=True, exist_ok=True)
        identifier = hashlib.sha256(patch).hexdigest()[:24]
        patch_path = output_dir / (identifier + ".patch")
        if patch_path.exists():
            raise OperatorError("patch output already exists; do not overwrite")
        with patch_path.open("xb") as stream:
            stream.write(patch)
        receipt = {
            "state": "verified_isolated_patch", "source_head": manifest["expected_head"],
            "manifest_sha256": request_fingerprint(manifest),
            "candidate_commit": commit, "patch_sha256": hashlib.sha256(patch).hexdigest(),
            "patch_file": patch_path.name, "tested_offline": True,
            "test_report": report, "image_sha256": image.rsplit(":", 1)[-1],
            "files": sorted(planned), "production_deployed": False,
            "automatic_merge": False, "chatgpt_planning_verified": False,
        }
        atomic_json(output_dir / (identifier + ".receipt.json"), receipt)
        return receipt

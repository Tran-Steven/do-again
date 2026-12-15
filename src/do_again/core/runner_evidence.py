"""Shared positive-test evidence for isolated and brokered execution."""
from __future__ import annotations

import hashlib
import re


MAX_REPORT_BYTES = 1_048_576


def broker_report(result: dict) -> dict | None:
    streams = (result.get("stdout"), result.get("stderr"))
    if (type(result.get("returncode")) is not int or result["returncode"] != 0
            or any(result.get(key) is not False for key in ("timed_out", "stdout_truncated", "stderr_truncated"))
            or any(not isinstance(s, str) or len(s) > MAX_REPORT_BYTES or "\ufffd" in s for s in streams)):
        return None
    return positive_report("python", "\n".join(s for s in streams if s).encode("utf-8"))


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


def positive_report(suite: str, output: bytes, elapsed_ms: int | None = None) -> dict | None:
    """Parse a complete runner summary. The caller checks exit status and truncation."""
    if (suite not in ("python", "pytest", "bun", "npm")
            or not isinstance(output, bytes) or not 0 < len(output) <= MAX_REPORT_BYTES
            or elapsed_ms is not None and (type(elapsed_ms) is not int or elapsed_ms < 0)):
        return None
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
    report = {
        "suite": suite, "passed": counts[0], "skipped": counts[1],
        "expected_failures": counts[2],
        "output_bytes": len(output), "output_sha256": hashlib.sha256(output).hexdigest(),
    }
    if elapsed_ms is not None:
        report["elapsed_ms"] = elapsed_ms
    return report

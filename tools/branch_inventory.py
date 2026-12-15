from __future__ import annotations

import argparse
import json
import re
import subprocess
from pathlib import Path
from typing import Any


class InventoryError(Exception):
    pass


def _github(path: str, *, paginate: bool = False, query: str | None = None) -> Any:
    argv = ["gh", "api"]
    if paginate:
        argv.extend(["--paginate", "--slurp"])
    argv.append(path)
    if query is not None:
        argv.extend(["-f", "query=" + query])
    try:
        completed = subprocess.run(argv, capture_output=True, text=True, timeout=120, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise InventoryError(f"GitHub read failed: {type(exc).__name__}") from exc
    if completed.returncode != 0:
        raise InventoryError(f"GitHub read failed for {path.split('?')[0]}")
    try:
        payload = json.loads(completed.stdout)
    except json.JSONDecodeError as exc:
        raise InventoryError("GitHub returned invalid JSON") from exc
    if not paginate:
        return payload
    if not isinstance(payload, list) or any(not isinstance(page, list) for page in payload):
        raise InventoryError("GitHub pagination was incomplete or malformed")
    return [item for page in payload for item in page]


def _git(path: Path, *args: str) -> str:
    try:
        completed = subprocess.run(
            ["git", "-C", str(path), *args],
            capture_output=True, text=True, timeout=30, check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise InventoryError(f"Local worktree inspection failed: {type(exc).__name__}") from exc
    if completed.returncode != 0:
        raise InventoryError("Local worktree inspection failed")
    return completed.stdout


def _worktrees(path: Path | None, repo: str) -> dict[str, list[str]] | None:
    if path is None:
        return None
    origin = _git(path, "remote", "get-url", "--all", "origin").strip().casefold()
    urls = {prefix + repo.casefold() + suffix for suffix in ("", ".git")
            for prefix in ("https://github.com/", "git@github.com:", "ssh://git@github.com/")}
    if origin not in urls:
        raise InventoryError("Local origin does not match the inventory repository")
    upstreams = {}
    for line in _git(path, "for-each-ref", "--format=%(refname)%00%(upstream)", "refs/heads").splitlines():
        ref, _, upstream = line.partition("\0")
        if upstream.startswith("refs/remotes/origin/"):
            upstreams[ref] = upstream.removeprefix("refs/remotes/origin/")
    raw = _git(path, "worktree", "list", "--porcelain", "-z")
    if not raw or not raw.endswith("\0\0"):
        raise InventoryError("Incomplete local worktree inventory")
    result: dict[str, list[str]] = {}
    for block in filter(None, raw.split("\0\0")):
        fields = dict(field.partition(" ")[::2] for field in block.split("\0"))
        if "bare" in fields:
            continue
        current, head, branch = fields.get("worktree"), fields.get("HEAD"), fields.get("branch", "")
        if not current or not _sha(head) or ("detached" not in fields and not branch.startswith("refs/heads/")):
            raise InventoryError("Malformed local worktree inventory")
        keys = {":" + head}
        if branch:
            keys.add(branch.removeprefix("refs/heads/"))
            if branch in upstreams:
                keys.add(upstreams[branch])
        for key in keys:
            result.setdefault(key, []).append(current)
    return result


def _sha(value: Any) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[0-9a-fA-F]{40}", value) is not None


def _comparisons(repo: str, default: str, base: str, heads: set[str]) -> dict[str, dict]:
    owner, name = repo.split("/")
    result = {base: {"ahead": 0, "behind": 0, "status": "identical"}}
    distinct = sorted(heads - {base})
    for offset in range(0, len(distinct), 16):
        batch = distinct[offset:offset + 16]
        fields = " ".join(
            f'r{i}:compare(headRef:"{head}"){{baseTarget{{oid}} headTarget{{oid}} aheadBy behindBy status}}'
            for i, head in enumerate(batch)
        )
        branch = json.dumps("refs/heads/" + default)
        query = (f'{{repository(owner:"{owner}",name:"{name}"){{ref(qualifiedName:{branch})'
                 f'{{target{{oid}} {fields}}}}}}}')
        try:
            data = _github("graphql", query=query)
            if data.get("errors"):
                continue
            ref = data["data"]["repository"]["ref"]
            if ref["target"]["oid"] != base:
                raise InventoryError("Default branch changed during comparison")
        except (AttributeError, KeyError, TypeError) as exc:
            raise InventoryError("Invalid GitHub comparison batch") from exc
        for i, head in enumerate(batch):
            row = ref.get(f"r{i}")
            if not isinstance(row, dict):
                continue
            if (row.get("baseTarget") != {"oid": base} or row.get("headTarget") != {"oid": head}):
                raise InventoryError("Comparison returned a different commit")
            ahead, behind = row.get("aheadBy"), row.get("behindBy")
            if type(ahead) is not int or type(behind) is not int or min(ahead, behind) < 0:
                continue
            expected = "DIVERGED" if ahead and behind else "AHEAD" if ahead else "BEHIND"
            if row.get("status") == expected and (ahead or behind):
                result[head] = {"ahead": ahead, "behind": behind, "status": expected.lower()}
    return result


def inventory(repo: str, *, local_repo: Path | None = None) -> dict[str, Any]:
    if (
        not re.fullmatch(r"[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}", repo)
        or any(segment in {".", ".."} for segment in repo.split("/"))
    ):
        raise InventoryError("Repository must be an owner/name slug")
    metadata = _github(f"repos/{repo}")
    if not isinstance(metadata, dict):
        raise InventoryError("Repository metadata is malformed")
    default = metadata.get("default_branch")
    if not isinstance(default, str) or not default:
        raise InventoryError("Repository default branch is unknown")
    branch_data = _github(f"repos/{repo}/branches?per_page=100", paginate=True)
    pull_data = _github(f"repos/{repo}/pulls?state=all&per_page=100", paginate=True)
    if not branch_data or not all(isinstance(b, dict) for b in branch_data):
        raise InventoryError("Branch inventory is missing or malformed")
    if not all(isinstance(p, dict) and type(p.get("number")) is int
               and p.get("state") in ("open", "closed") and isinstance(p.get("head"), dict)
               and isinstance(p["head"].get("ref"), str) and p["head"]["ref"]
               and isinstance(p.get("base"), dict) and isinstance(p["base"].get("ref"), str) and p["base"]["ref"]
               for p in pull_data) or len({p["number"] for p in pull_data}) != len(pull_data):
        raise InventoryError("Pull request inventory is malformed")
    branches: dict[str, dict[str, Any]] = {}
    for row in branch_data:
        name = row.get("name")
        commit = row.get("commit")
        sha = commit.get("sha") if isinstance(commit, dict) else None
        if not isinstance(name, str) or not name or not _sha(sha) or name in branches:
            raise InventoryError("Branch identity is missing, invalid, or duplicated")
        branches[name] = row
    if default not in branches:
        raise InventoryError("Default branch is missing from the complete inventory")
    base_sha = branches[default]["commit"]["sha"]
    worktrees = _worktrees(local_repo, repo)
    comparisons = _comparisons(repo, default, base_sha, {b["commit"]["sha"] for b in branches.values()})
    active: dict[str, set[int]] = {}
    related_by_name: dict[str, list[dict]] = {}
    for pr in pull_data:
        head = pr["head"]
        origin = head.get("repo")
        source = origin.get("full_name") if isinstance(origin, dict) else None
        same = isinstance(source, str) and source.casefold() == repo.casefold()
        if same:
            related_by_name.setdefault(head["ref"], []).append(pr)
        if pr["state"] == "open":
            active.setdefault(pr["base"]["ref"], set()).add(pr["number"])
            if same or not source:
                active.setdefault(head["ref"], set()).add(pr["number"])
    result: list[dict[str, Any]] = []
    for name, row in sorted(branches.items()):
        sha = row["commit"]["sha"]
        related = related_by_name.get(name, [])
        open_prs = sorted(active.get(name, ()))
        merged = sorted(
            (p for p in related if p.get("merged_at") and p.get("state") == "closed"),
            key=lambda p: (str(p.get("merged_at")), int(p.get("number") or 0)),
            reverse=True,
        )
        matching = next(
            (p for p in merged if p["head"].get("sha") == sha and _sha(p.get("merge_commit_sha"))),
            None,
        )
        reasons = []
        if (name in {default, "main", "master", "operator-control", "read-fixture-control"}
                or name.startswith(("do-again/", "do-again-isolated-", "evidence/", "recover/", "recovery/",
                                    "qualification/", "eval/")) or name.endswith("/control")):
            reasons.append("reserved_branch")
        if row.get("protected") is not False:
            reasons.append("protected_or_unknown")
        if open_prs:
            reasons.append("open_pull_request")
        local_paths = None if worktrees is None else sorted(
            set(worktrees.get(name, [])) | set(worktrees.get(":" + sha, []))
        )
        if worktrees is None:
            reasons.append("local_worktrees_unverified")
        elif local_paths:
            reasons.append("local_worktree")
        if not merged:
            reasons.append("no_merged_pull_request")
        elif matching is None:
            reasons.append("branch_head_differs_from_merged_pull_request")
        comparison = comparisons.get(sha)
        if comparison is None:
            reasons.append("comparison_unavailable")
        elif comparison["ahead"] != 0:
            reasons.append("commits_outside_default")
        candidate = not reasons
        result.append({
            "branch": name,
            "sha": sha,
            "protected": row.get("protected"),
            "comparison_to_default": comparison,
            "open_pull_requests": open_prs,
            "merged_pull_requests": [
                {
                    "number": p.get("number"),
                    "head_sha": (p.get("head") or {}).get("sha"),
                    "merge_sha": p.get("merge_commit_sha"),
                    "merged_at": p.get("merged_at"),
                }
                for p in merged
            ],
            "matching_merged_pull_request": matching.get("number") if matching else None,
            "local_worktrees": local_paths,
            "candidate_for_operator_review": candidate,
            "eligible_for_deletion": False,
            "exclusions": reasons + (["agent_ownership_and_lease_unverified"] if candidate else []),
        })
    return {
        "repository": repo,
        "default_branch": default,
        "default_sha": base_sha,
        "remote_branch_count": len(result),
        "local_worktrees_checked": worktrees is not None,
        "review_candidate_count": sum(item["candidate_for_operator_review"] for item in result),
        "deletion_enabled": False,
        "branches": result,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Read-only inventory of remote GitHub branches")
    parser.add_argument("--repo", required=True)
    parser.add_argument("--local-repo", type=Path)
    args = parser.parse_args(argv)
    try:
        result = inventory(args.repo, local_repo=args.local_repo)
    except InventoryError as exc:
        parser.exit(2, f"branch inventory unavailable: {exc}\n")
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

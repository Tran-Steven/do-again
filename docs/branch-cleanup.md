# Read-only branch inventory

Issue #47 tracks the reduction of stale remote branches without interrupting any active Do Again project, local worktree, agent, or Git control transport.

Run from a clone that has GitHub CLI authentication:

```sh
python tools/branch_inventory.py --repo Tran-Steven/do-again --local-repo /absolute/path/to/do-again > /private/path/branch-inventory.json
```

Omit `--local-repo` when the local checkout is unavailable. Missing worktree inspection is always an exclusion, not evidence of inactivity.

The report includes branch tips, protection, ahead and behind counts, PR identities, local worktree locations, exclusions and a review flag. Both ends of an open PR are protected. A fork cannot supply merge proof for a same-named local branch. The local check verifies the origin and includes different local names tracking a branch and other worktrees at its exact commit.

The comparison reads only commit identities and counts, in batches of up to 16 distinct tips. It checks both endpoints against the inventory. A changed default aborts the report. An unavailable comparison withholds that candidate. A PR merged into another branch or a squash can still have commits outside the default branch. Preserve those tips.

`candidate_for_operator_review` means that a merged PR's head exactly matches the present remote tip and the other read-only checks found no blockers. **It does not authorize deletion.** Every entry has `eligible_for_deletion=false` and `deletion_enabled=false`. The tool never writes to GitHub, invokes a delete endpoint, or modifies any local ref.

Before deletion can ever be added, a separate guarded phase must provide authoritative agent/session leases and local worktree ownership, re-read the latest remote ref and PR status immediately before the effect, prove the exact expected SHA, enforce protected/default/control ref exclusions, persist a durable audit record, and abort on uncertainty or permission failures. Squash merges and post-merge tip changes must remain protected unless there is independent exact evidence.

Do not run a remote branch cleanup concurrently with native capability qualification, Sol's in-progress work, or uncertain executor state. Preserve `operator-control`, `read-fixture-control` and every `do-again-isolated-*` branch. The isolated checkout can be detached while a project still depends on its transport branch.

## December 14 review

At [`114de1c`](https://github.com/Tran-Steven/do-again/commit/114de1cf48934eb73daf8d6e2abd3f019cd638b8) a one-time cleanup reduced 111 remote branches to 94. Each removed tip was reachable from that commit. The two names of the same #107 tip were checked separately. Recovery records retain the branch names and exact commits. No worktree or transport was removed. Keep the two recovery drafts, [#70](https://github.com/Tran-Steven/do-again/pull/70) and [#122](https://github.com/Tran-Steven/do-again/pull/122), separate.

At 94 branches the read-only command issued six comparison queries in place of 93 individual comparisons. All 84 overlapping results agreed with an independent metadata check. No remaining tip met every review condition. These are point-in-time observations. Recheck live ownership and activity before any later decision.

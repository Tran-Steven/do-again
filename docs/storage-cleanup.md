# Local storage inventory

The [inventory](../tools/storage_inventory.py) reads directory entries and regular-file metadata. It has no deletion, eviction, lease, service or branch operations. Use it only on a known local, resident project directory. From a local checkout, a small pass can use the following command.

```sh
python3 -B tools/storage_inventory.py --root . --max-entries 4000
```

Supply one to four nonoverlapping roots under the checkout containing the script or under `~/.do_again`. A narrower subdirectory works too. There is no default scan. The tool refuses home and filesystem roots, parent traversal, indirect roots, home Desktop and Documents paths, and recognized provider paths. It skips symbolic links. Dataless placeholders, reparse points, known cloud-provider directories and volume crossings make the scan incomplete. The tool cannot prove that an unknown mount or provider is local. Never point it at cloud archives, remote mounts or personal libraries.

The default output and `--json` use labels scoped to that invocation. Root numbers follow the order of the arguments. Use `--relative-paths` only for private inspection. Relative paths and names can still reveal sensitive information. Keep inventory output out of Git, issue reports and public logs.

## Read the result

- `--max-entries` bounds inspection across all roots to at most 20,000 entries. Directory depth is limited to 32 below each root. `--limit` controls the number of results per list, from 1 through 100. The default is 20.
- JSON schema 2 separates observed apparent size from complete totals. Apparent bytes count each regular-file path, including repeated hard links. Directory and file rankings use apparent size. The allocated figure uses 512-byte file blocks once per device and inode within a root. It excludes directory metadata and can include shared APFS blocks. Do not add totals across roots or infer recoverable space.
- An incomplete scan reports null for both totals and exits with status 1. Observed counts and sizes are partial. When block counts are unavailable, allocated bytes remain null even for a complete scan. Invalid input exits with status 2.
- The cache and dependency list is for review only. Protection markers identify familiar names, including a selected runtime directory. Their absence and the modification age from `--min-age-days` never establish inactivity or ownership.

Preserve supervisor and execution state, browsers, runtime databases, credentials, control worktrees, branch refs, snapshots, journals, receipts, outboxes, active checkouts and unique evidence. Any separate cleanup must verify ownership, consumers, liveness, recovery and authorization first. Never use a result as permission to delete.

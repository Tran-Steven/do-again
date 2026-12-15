# Delivery and wake qualification

The original record starts at `c209d143`. [#128](https://github.com/Tran-Steven/do-again/pull/128) carries the source changes after [#126](https://github.com/Tran-Steven/do-again/pull/126) and [#127](https://github.com/Tran-Steven/do-again/pull/127). The [installed canary](macos-execution.md#proposed-one-request-ordinary-chat-canary) remains on hold.

## Recovery evidence on December 14

The current source combines the [receipt work](https://github.com/Tran-Steven/do-again/pull/123), [wake history](https://github.com/Tran-Steven/do-again/pull/124) and [isolated fixture](https://github.com/Tran-Steven/do-again/pull/125). The installed supervisor and the earlier sealed fixture retain their original identities. The examples below use synthetic data, temporary Git repositories and disconnected browser calls.

| Event | Required observation | Safe result when evidence is missing |
| --- | --- | --- |
| Setup or rollover | The saved project, predecessor, route and prompt still match. The intended new tab shows one new user turn and the exact stable reply. The owned successor and its binding both persist. | Preserve the pending token and journal. Never create another successor for an uncertain send. Archive cleanup can wait. |
| Receipt delivery | A durably reserved turn has a matching request, receipt, destination and visible route. Confirmation follows the same user turn. | Keep the outbox or hold. A text search alone cannot clear the receipt. |
| Explicit `verify` | Active admission before sending. Check the exact Git request and status result, execution times, destination and local ledger. | An existing reservation resumes read-only reconciliation under its original ID, including after a stop. Preserve `state/verification/pending.json`. A later explicit verification after a confirmed completion is a new request. |
| CI wake | The project, accepted goal revision, repository, run and attempt have a single reservation. The requesting head and label remain evidence. | Reject drift. A label change, a repeated observation or an unknown busy state cannot renew the send budget. |
| Interrupted patch | Confirm the original request and the exact edit manifest, local test record, patch, execution context, acknowledgment and proposed Git parent and tree. | Preserve divergent state. A prepared private commit can finish a compare-and-swap only when its index and working files still match. |
| Session recap | Count matching terminal receipts, unresolved or legacy records, blocked deliveries, repeated blockers, observed wakes and the latest independently checked decision separately. | Treat unverified progress as unknown. A successful command or a new commit does not establish a product gain. |

### Concurrent delivery and recovery

The [browser state store](../src/do_again/browser/storage.py) serializes competing workers on a persistent empty `.<name>.guard` file. An open descriptor holds the operating system lock. The file stays in place after release so waiting processes keep using the same identity. Leave it in place during recovery. A live legacy owner still blocks acquisition. A new ownerless directory has a ten-second grace period. A single recognized interrupted owner write is preserved inside a uniquely named `.retired` directory. Unexpected contents, invalid ownership and changed tokens stop recovery.

Release retires the verified owner directory by rename, checks the owner again and removes only that owner's record. Transient access denials retry for up to one second during release. A terminal release error withholds verification success. Preserve any earlier submission uncertainty and reconcile its original journal before another send. The [two-worker tests](../tests/chat/test_browser_hardening.py) require one simulated Enter, matching reply observations and an empty queue even when both delivery and outbox retirement initially fail. A [separate process test](../tests/chat/test_browser_lock.py) covers contention and abrupt exit. These disconnected tests leave live browser and service behavior unqualified.

### Archive recovery

[Discovery](../src/do_again/browser/archive.py) indexes local receipt candidates in one pass. A substring or historical URL cannot authorize an archive. Verification of a historical conversation requires its original bootstrap or handoff and matching acknowledgment. A selected cleanup never widens to other owned conversations. An empty explicit selection means none.

Before a click, recheck the binding, ownership, queue and target tab. A busy, missing or changed rollover predecessor stays protected. A failure before dispatch can retry. A persisted archive intent with no reliable outcome stays unresolved. Require fresh confirmation before marking the registry and queue archived. Never repeat the successor prompt to fix a failed archive.

### Claim, cancellation and retry

The CLI and worker share [Git control record checks](../src/do_again/core/control.py). A claim, cancellation or retry starts from a verified commit. Each writes one path through a private index, pushes the exact child and verifies the remote result. A lost response is a reason to inspect the original ID. Competing changes can require reconciliation. Automatic synchronization and publication must leave unrelated local commits alone. Only an exact pending terminal receipt backed by its ledger may recover its prior single-file child. Explicit synchronization of a clean descendant is separate. Divergence stops either path.

The worker checks for cancellation before the claim, again after synchronization and immediately before execution. A matching marker blocks execution. Missing identity, changed contents or an unreadable marker leave the outcome unresolved. A started ledger takes precedence over a later stop marker. Inspect it for possible execution. A cancellation cannot undo work that already ran.

In recaps, reported terminal cancellations have a separate total. Pending includes requests awaiting a cancellation receipt. In successor prompts, pending lists exclude stopped work. Counts distinguish requested cancellations, matching terminal receipts and unverified markers. Older marker-only checkpoints remain unverified. An outbox, uncertainty journal or hold takes precedence over a stale ready status.

A retry binds the exact parent ID, request fingerprint and receipt digest. A later stop for the same goal prevents creating a child even after unrelated goals arrive. The first child preserves the objective and requests a new execution. Its predecessor's CI wait cannot authorize another wake. Repeated commands for that parent find the child ID without publishing another request. A failed child needs its own explicit retry decision. A prior legacy retry or ambiguous result needs inspection.

### Polling an unchanged queue

The worker, monitor and CLI check the control index as well as Git status. An ignored JSON file, hidden index entry or linked record can hide an unresolved request. Reconcile it before continuing. An old Git lock is eligible for one recovery attempt only when its path, owner, empty contents and identity agree and the process and open-file checks are conclusive. These checks cannot rule out a concurrent writer starting after the last observation.

An ordinary worker keeps only the issue time for sorting while the synchronized commit and file metadata agree. It reads the request again before acting. The [polling fixture](../tests/git_control/test_agent_sync.py) checks that two unchanged sorts read one request body and that either a new head or a replacement requires another read. [Recovery](../tests/git_control/test_agent_notifications.py) checks an accepted receipt with one ledger read. Pending delivery still rechecks the ledger and the published receipt before calling back.

### What the next conversation receives

Setup, wake checks and rollover read the same project settings. Each layout uses one bounded file read. The daemon requires a successful control poll before preparing a successor. It checks the linked worktree, configured remote, clean control tip and poller again at reservation and binding. A missing checkout cannot stand in for an empty queue. Direct compatibility calls without the daemon require a matching local tracking commit. This proves local agreement only. Saved proof remains readable offline. Verification, cancellation and retry also require the linked project and matching Git destinations. A change between planning and publication blocks the write.

The private checkpoint retains the full ordered history. Before dispatch and rebinding, compare the recorded project and control revisions with the current branch, head and file metadata for the request, cancellation and receipt sets. Changes require reconciliation. This catches ordinary local drift and does not attest remote freshness. The successor prompt fits in 32,768 UTF-8 bytes including its instructions. It carries counts, a shrinking window of recent records, the current goal and matching receipt, and a next action restricted to that goal. A cancelled goal stays stopped. The current goal can include up to two validated, unresolved diagnostic references. They never supply the objective. A rejected or cancelled revision cannot restore an older notice for the same case.

The planner reads up to five approved files from a single committed source snapshot. It checks sizes before reading the blobs and rechecks the source before dispatch and publication. For the same task and conversation, a prior verified advancement to this exact sandbox head contributes its receipt and patch digests, tested source and structured counts. Receipt messages omit raw process errors. They require the reply to echo the request ID and receipt digest. The local journal stores observed UI evidence, prompt length and hashes. Keep it private.

### What the checks establish

At the earlier source checkpoint, three retries after a lost bootstrap or interrupted handoff could create three targets. The disconnected sequence now creates one. Changing a CI goal label produced three simulated submissions for one attempt and now produces one. Two uncertain verification attempts now retain one request ID. A separate bare Git exercise introduced a competing local commit during publication. Only the intended single-file child reached the test remote.

A zero exit alone cannot produce a verified isolated result. The admitted runner must report a positive count after exclusions. Empty, all-skipped, contradictory and oversized reports leave the patch unverified. The evidence includes the pinned image and manifest digests, runner, counts, elapsed milliseconds, byte count and report hash. These are observations of the test runner. They cannot establish independent coverage, user benefit or a model comparison. No live conversation, signed-in browser, service restart or native sleep and wake was exercised here.

## Wake decisions

A tied stop takes precedence over an active continuation. A receipt for another goal or an orphan cannot end a wait early. Omitted and empty input objects share the same decision budget, including earlier reservations. A full conversation stays on hold until its binding changes. [Local recaps](../src/do_again/service/session_summary.py) count visible model and effort checks separately for pinned and unpinned routes. These observations do not establish model usage, cost or a useful decision.

At the baseline, `check_liveness` selected a simulated CI send twice. Terminal CI, the same result again, an unrelated pending request and its failed receipt gave counts **1, 1, 1, 2**. The pending transition replaced the only fingerprint. No physical execution was measured.

In `5fc1d89`, `service/wakes.py` reserves each event exclusively in private `wake-history`. The CI identity binds the project, accepted broker goal revision, goal ID, repository, run, authorized attempt and head. The conclusion, requesting payload, branch, bound conversation, current authority and route accompany the reservation. A changed conclusion or destination cannot grant a fresh send. A pause epoch alone cannot renew a budget. The fixed sequence stays **1, 1, 1, 1**. Older uncertain CI records remain held.

The queue fence is shared with outbox writers. The daemon probes GitHub outside it and rechecks the local queue revision, active goal, settings and bounded broker status inside it before reservation and at the dispatch hook. A reservation survives loss of the mutable status mirror. There is no distributed transaction with GitHub or a web browser. A change after the last observation can leave an uncertain handoff.

In `d0e4d81`, `core/progress.py` tracks repeated blockers by goal, operation inputs and decision. Only a new operator-accepted goal revision or a checked consequence can renew idle recovery. The optional private `progress_review.json` binds a decision to a goal and revision, request and receipt hashes, local terminal ledger, input identity and observed result. A correction requires an actual changed Git head. A reviewed test can narrow a finite set of alternatives even with a negative result. Timeouts, unchanged alternatives and new request IDs cannot do so. The review belongs to an independent operator or checker. The agent supplies no such judgment. See `test_repeated_negative_evidence_needs_a_consequential_review` for the synthetic contract.

An incomplete receipt cannot end a wait. A request time alone cannot trigger a wake. Conflicting source and observed revisions cannot earn progress credit.

## Receipt proof

Before `674ee5b` and `e842289`, a simulated visible marker cleared a receipt on a changed branch with no assistant checks. Compatibility calls now report only `marker_visible`. The daemon reserves a unique prompt before Enter. Its original and read-only reconciliation paths share `service/receipt_proof.py`. The private proof includes the branch, request and terminal receipt fingerprints, conversation, prompt digest, route, previous turn, message counts and reservation. Two idle observations must see a single matching user turn followed by the same assistant answer. Missing turn IDs, virtualized history or a changed suffix leave the receipt queued.

The reply must include terminal states and request fingerprints omitted from the prompt. These fields are checked against local execution evidence. The resulting record does not attest a remote fetch or grant goal transition authority. The delivery ledger precedes cleanup, so an interrupted deletion can finish locally. An ordinary unresolved batch may receive one separately reserved read-only probe after five minutes. Legacy uncertainty without adequate binding remains for manual reconciliation.

At `acdf14c` an old fingerprint table could clear two queued items after restart without any committed turn proof. Recovery now revalidates the exact journal, the original notification and any probe, both terminal ledger identities, destination, route, reply and turn evidence. A changed ledger, missing journal or fingerprint-only legacy record preserves the outstanding batch without a send. A complete proof can finish an interrupted cleanup offline. The later callback review reproduced an additional gap at `57ed1bc` after the original journal had been removed. Recovery now validates the retained reservation, every terminal ledger entry and the committed confirmation. A missing proof leaves the agent notification pending and an exclusive entry in `browser_delivery_holds` blocks wakes. Preserve that hold for independent reconciliation. It never enters the send queue. Stored digests detect inconsistency under the protected local journal assumption. They cannot authenticate an adversarial replacement of the entire journal. Keep the installed runtime closed until legacy uncertainty is independently reconciled.

## Bounded canary

`b4b848c` and `89bde7a` add the source-only canary. The daemon accepts `--once --reviewed-read-canary REQUEST_ID SHA256` with its exact original project layout. The SHA is the canonical JSON fingerprint of the reviewed request. The only admitted request is the five-minute, 30-second-timeout read in the [fixture contract](macos-execution.md#proposed-one-request-ordinary-chat-canary). The existing broker checks remain in force. The typed read accepts only the pinned 53-byte file, a clean one-file primary main tree and matching main authority in the assigned fixture. There is no shell command or local executor fallback.

Use an already authenticated, idle, bound tab with an exact project pin. The operator must separately verify the private account, project and installed configuration. The mode cannot start a browser, create a conversation, roll over, poll another request, issue a probe or continue the goal. A per-project `read-canary` journal records the intent, started identity, queued receipt fingerprint, one exclusive gesture reservation and exact confirmation. A repeated invocation checks the same committed request, claim, result and local evidence. Exit 2 means unresolved. Exit 0 requires a matching acknowledgment of the ID, state, request fingerprint, result length and digest. Ordinary daemon exit status cannot qualify this procedure.

The temporary bare-remote test observed two commits after the fixture request, one claim and one terminal receipt. Reopening left the tip unchanged. A disconnected broker used a fixture SQLite ledger. A simulated Enter lost its response and never replayed. The original installer here prepares two named non-fixture projects with detached snapshots. The Mac contains a different three-project installation. The [dedicated read fixture](isolated-read-fixture.md) binds that inventory and uses a separate installation with production disabled. A later attended qualification requires separate approval for a matching fixture installation and test window, then the exact account, route, restart and sleep/wake observations in the contract. Stop on any ambiguity. Keep the old project closed and retain all journals.

## Distribution and recovery

At `545e7b9`, 165 integrated tests passed on Apple silicon with Python 3.13.15. A private temporary home and local bare remotes isolated the run. The equivalent module selection from an isolated environment is below.

```sh
PYTHONPATH=src:tests python3 -B -m unittest \
  git_control.test_journal_bytes isolated.test_isolated_flow isolated.test_isolated_pre_dispatch_retry \
  service_state.test_ci_delivery_recovery service_state.test_ci_wait_metadata service_state.test_liveness service_state.test_liveness_durable_order \
  git_control.test_request_fingerprints service_state.test_operator_progress chat.test_dispatch_evidence chat.test_one_gesture_delivery \
  chat.test_durable_browser_unknown service_state.test_daemon git_control.test_agent_notifications chat.test_handoff_recovery \
  git_control.test_agent_claims native.test_canary_broker native.test_read_canary
```

- `bbba0e0` shares durable writes in `core/persistence.py`. General JSON uses UTF-8, browser JSON escapes Unicode and both retain platform line endings. Planning reservations keep ASCII escapes and LF. Publication flushes a private file, then replaces or exclusively links it, then syncs the directory where supported. Darwin tests observed those operations and interrupted writes. Power-loss behavior remains unqualified.
- `2fc3a98` shares the prior planning identity with publication recovery. Existing request IDs, canonical digests, isolated receipt digests and old planning journals retain their meaning.
- `2de70fd` extends the loopback smoke. Isolated headless Chrome 159.0.8154.58 on macOS verified the three DOM forms and refused altered suffixes. The initial isolated profile remained blank until a mock keychain was used. This test used synthetic turns only.
- `545e7b9` checks distribution membership and bytes. The Mac verified all 61 tracked runtime files in the npm archive and the source stage used by the sealed installer, plus isolated imports, executable launcher and two npm tests. This stage excludes runtime signing, installation and service enrollment. The wheel and sdist checks belong to hosted CI. The packaged `src/do_again/default_policy.json` owns policy. `templates/policy.json` remains a byte-checked compatibility copy because external template use is unresolved. Both were mode 100644 at blob `1039631d6cf9cc7612ef853f8634659ee00f497d`. No source was retired.

For rollback keep maintenance closed. Compare the original tree at `c209d143` in an isolated checkout, restore the original package from that revision and retain the private ledgers, reservations, outbox, claims and control branch. Never run an older marker-only reader against unresolved work. Reconcile exact fingerprints, uncertainty and the installed journal before considering any later activation.

### Installation and cutover safeguards

Setup verifies the control checkout, one matching fetch and push destination, and an exact starting commit. Creating a missing branch requires a confirmed absence at publication. A failed lookup or an unexpected deletion cannot authorize a repair push. Wake checks require a current synchronized checkout and the poller that observed it. A stale checkout may hide a pause.

Enrollment reserves the isolated destination before writing configuration. Reuse requires the bound checkout and endpoint. Installation and startup verify the packaged files. Keep interrupted staging folders and mismatched copies for inspection. Ordinary requests and receipts have a 1 MiB limit. A local ledger has 2 MiB to include its receipt and notification. An oversized terminal write preserves the previous execution record and blocks ambiguous replay.

The legacy upgrade check and the session recap share a delivery snapshot. Holds, invalid records, uncertain sends and unmatched receipts remain unresolved even with an empty outbox. An offline upgrade may preserve queued requests only while stopped. Applied upgrades serialize cutover, verify the original and staged packages and check for new work after stopping. A failed stop leaves the original in place. A restart with an uncertain outcome retains both packages and the transaction journal. Reconcile the service state, package hashes and journal before another attempt. These source changes do not update a sealed installation or authorize live operation.

## Optional context during a handoff

The prepared [isolated read](isolated-read-fixture.md) still uses its exact pinned source. Its request rejects all continuation fields. The later general continuation changes do not extend its permissions or replace its operator package.

An independently authorized ordinary engineering request may carry one `continuation.review_notice` with a goal ID and an in-progress state. It cannot carry a summary, change the work state or supply new authority. The [schema](../src/do_again/core/schema.py) accepts only an opaque case and revision commitment, a bounded basis and the fixed human diagnostic, development-only, unverified and unresolved classifications. Never attach reviews, messages, role names, ratings, notes, prompts or automatic judgments. No read from a personal review store, refresh job, dispatch or wait is attached to this channel.

The [rollover](../src/do_again/browser/runtime.py) independently checks raw history, omits malformed review summaries and transfers at most the latest two distinct case references for the same goal. A later reference for one case supersedes its pointer alone. The private system retains the revision history. Resolve availability and permission at the original source before considering any interpretation. Missing, revoked or conflicting material stays unresolved. Never use a reference as an objective, a fact, an automatic change or proof of progress. An arbitrary free-text paraphrase with its provenance removed cannot be detected reliably. Do not send one. On rollback keep the newer request fingerprints and exclude this channel entirely from older builds.

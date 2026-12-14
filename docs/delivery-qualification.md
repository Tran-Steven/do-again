# Delivery and wake qualification · December 13, 2026

This record covers source based on [#123](https://github.com/Tran-Steven/do-again/pull/123) at `c209d143`. The [installed canary](macos-execution.md#proposed-one-request-ordinary-chat-canary) remains on hold.

## Wake decisions

At the baseline, `check_liveness` selected a simulated CI send twice. Terminal CI, the same result again, an unrelated pending request and its failed receipt gave counts **1, 1, 1, 2**. The pending transition replaced the only fingerprint. No physical execution was measured.

In `5fc1d89`, `service/wakes.py` reserves each event exclusively in private `wake-history`. The CI identity binds the project, accepted broker goal revision, goal ID, repository, run, authorized attempt and head. The conclusion, requesting payload, branch, bound conversation, current authority and route accompany the reservation. A changed conclusion or destination cannot grant a fresh send. A pause epoch alone cannot renew a budget. The fixed sequence stays **1, 1, 1, 1**. Older uncertain CI records remain held.

The queue fence is shared with outbox writers. The daemon probes GitHub outside it and rechecks the local queue revision, active goal, settings and bounded broker status inside it before reservation and at the dispatch hook. A reservation survives loss of the mutable status mirror. There is no distributed transaction with GitHub or a web browser. A change after the last observation can leave an uncertain handoff.

In `d0e4d81`, `core/progress.py` tracks repeated blockers by goal, operation inputs and decision. Only a new operator-accepted goal revision or a checked consequence can renew idle recovery. The optional private `progress_review.json` binds a decision to a goal and revision, request and receipt hashes, local terminal ledger, input identity and observed result. A correction requires an actual changed Git head. A reviewed test can narrow a finite set of alternatives even with a negative result. Timeouts, unchanged alternatives and new request IDs cannot do so. The review belongs to an independent operator or checker. The agent supplies no such judgment. See `test_repeated_negative_evidence_needs_a_consequential_review` for the synthetic contract.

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
  test_journal_bytes test_isolated_flow test_isolated_pre_dispatch_retry \
  test_ci_delivery_recovery test_ci_wait_metadata test_liveness test_liveness_durable_order \
  test_request_fingerprints test_operator_progress test_dispatch_evidence test_one_gesture_delivery \
  test_durable_browser_unknown test_daemon test_agent_notifications test_handoff_recovery \
  test_agent_claims test_canary_broker test_read_canary
```

- `bbba0e0` shares durable writes in `core/persistence.py`. General JSON uses UTF-8, browser JSON escapes Unicode and both retain platform line endings. Planning reservations keep ASCII escapes and LF. Publication flushes a private file, then replaces or exclusively links it, then syncs the directory where supported. Darwin tests observed those operations and interrupted writes. Power-loss behavior remains unqualified.
- `2fc3a98` shares the prior planning identity with publication recovery. Existing request IDs, canonical digests, isolated receipt digests and old planning journals retain their meaning.
- `2de70fd` extends the loopback smoke. Isolated headless Chrome 159.0.8154.58 on macOS verified the three DOM forms and refused altered suffixes. The initial isolated profile remained blank until a mock keychain was used. This test used synthetic turns only.
- `545e7b9` checks distribution membership and bytes. The Mac verified all 61 tracked runtime files in the npm archive and the source stage used by the sealed installer, plus isolated imports, executable launcher and two npm tests. This stage excludes runtime signing, installation and service enrollment. The wheel and sdist checks belong to hosted CI. The packaged `src/do_again/default_policy.json` owns policy. `templates/policy.json` remains a byte-checked compatibility copy because external template use is unresolved. Both were mode 100644 at blob `1039631d6cf9cc7612ef853f8634659ee00f497d`. No source was retired.

For rollback keep maintenance closed. Compare the original tree at `c209d143` in an isolated checkout, restore the original package from that revision and retain the private ledgers, reservations, outbox, claims and control branch. Never run an older marker-only reader against unresolved work. Reconcile exact fingerprints, uncertainty and the installed journal before considering any later activation.

## Optional context during a handoff

The prepared [isolated read](isolated-read-fixture.md) still uses its exact pinned source. Its request rejects all continuation fields. The later general continuation changes do not extend its permissions or replace its operator package.

An independently authorized ordinary engineering request may carry one `continuation.review_notice` with a goal ID and an in-progress state. It cannot carry a summary, change the work state or supply new authority. The [schema](../src/do_again/core/schema.py) accepts only an opaque case and revision commitment, a bounded basis and the fixed human diagnostic, development-only, unverified and unresolved classifications. Never attach reviews, messages, role names, ratings, notes, prompts or automatic judgments. No read from a personal review store, refresh job, dispatch or wait is attached to this channel.

The [rollover](../src/do_again/browser/runtime.py) independently checks raw history, omits malformed review summaries and transfers at most the latest two distinct case references for the same goal. A later reference for one case supersedes its pointer alone. The private system retains the revision history. Resolve availability and permission at the original source before considering any interpretation. Missing, revoked or conflicting material stays unresolved. Never use a reference as an objective, a fact, an automatic change or proof of progress. An arbitrary free-text paraphrase with its provenance removed cannot be detected reliably. Do not send one. On rollback keep the newer request fingerprints and exclude this channel entirely from older builds.

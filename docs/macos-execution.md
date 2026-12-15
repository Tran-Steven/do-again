# Dedicated macOS execution users (maintenance preview)

This boundary is an installation and enforcement preview for the authorized Do Again and jobpipe projects. It does **not** migrate the existing agent, services, browser delivery, rollout, or Git publication paths. Keep legacy engineering daemons held. Production resume fails closed while the sealed `production_ready` flag is false. Passing these probes does not complete M2 or start acceptance windows.

The supervisor runs as root from an immutable package under `/Library/Application Support/DoAgainSupervisor/current`. Each project receives its own hidden, password-disabled, non-login account (`_doagain_da` or `_doagain_jp`) and collision-checked UID/GID in 400–499. Execution drops UID, GID, supplemental groups, inherited descriptors and environment before entering native Seatbelt confinement. The immutable child shim then clears the task bootstrap and registered-port mapping, zeros the cached bootstrap port, and destroys its inherited send right before executing untrusted code. Dedicated UID separation alone did not prevent starting an existing synthetic operator service; this capability removal is mandatory. The child attests effective groups through Darwin’s legacy POSIX `getgroups` symbol. [Python’s macOS directory-backed group access list](https://docs.python.org/3.13/library/os.html#os.getgroups) is not used, and no directory-service IPC is granted. Detached descendants are identified by kernel UID and birth time and drained before terminal evidence. No unsupported-platform or unsandboxed fallback exists.

Writes are confined to the allocated engineering worktree and request scratch/cache. Git metadata is denied by the profile; successful broker promotion seals its replacement as root-owned read-only data. Network, signals, service creation, supervisor sockets and host credentials are unavailable to scripts. A typed local Git commit capability is implemented; scoped GitHub publication and approved wheel installation are implemented in source. The helper authenticates operator connections using `getpeereid`; project identity comes from its socket. Administrative intent uses a separate operator socket. Pause shares a file fence with the final spawn decision and permits already admitted work to drain.

The root-owned SQLite journal stores operator intent and execution fingerprints. Started operations without terminal evidence remain ambiguous across restart; they cannot replay. An installation requires maintenance intent and the same accepted goal revision in the original operator journal. Originals, dirty primary checkouts, receipts, outboxes, browser sessions, and Sonary records are retained.

## Authority and rollback

The operator journal records `active`, `paused`, `maintenance` or `stopped`, the accepted goal revision and a monotonic epoch. An empty journal grants no permission. A missing, corrupt, indirect, unsupported or unregistered journal denies admission. Pause and effect initiation share a lock. Existing work can drain. Keep every interrupted record.

The [original integration notes](https://github.com/Tran-Steven/do-again/blob/114de1cf48934eb73daf8d6e2abd3f019cd638b8/README.md#operator-authority-journal-integration-foundation) describe the first registry and Git primitives. For current source capabilities use the sections below. Only an authenticated installation and evidence tied to its sealed manifest can qualify that installation. Preserve the original confinement probe and start the subsequent Git exercise in fresh scratch space. Missing sealed Apple Git blocks that exercise.

## Delivery-only projects

The [embedded role](delivery-qualification.md#embedded-review) is a source integration. Neither the two-project installer below nor the [isolated fixture](isolated-read-fixture.md) can enroll this role. Keep the existing recovery installation intact. A future reviewed migration must preserve all enrolled identities, pending effects, operator intent and journals. It needs its own maintenance window, installation approval, enforcement evidence and explicit activation. No configuration example here grants those permissions.

The sealed table must bind each canonical checkout, full project key, socket prefix, account and UID to a single project before starting any broker. A delivery role excludes generic execution, dependency approvals and publishing credentials. Its separate assignment binds the delivery and controller revisions, worktree authority, accepted goal, epoch, session and original conversation digests, visible route, interval and turn allowance. A pause changes the epoch. Reconcile earlier receipts before authorizing a fresh session. Never edit an existing grant to resume it.

The broker checks active intent and production enforcement, consumes each turn at most once in SQLite and holds the pause lock through a short connection. The client rechecks the live connection and remaining time immediately before writing the key-down frame. A lost reply or expired connection leaves the spent permit intact. A zero balance prevents a new draft while still allowing the original receipt to settle. The maximum assignment is 64 permissions over ten hours. These are upper bounds for a separately approved project. The single-read fixture retains its one-gesture limit.

### Offline comparison for a proposed fourth project

[compare_embedded_upgrade](../src/do_again/supervisor/admission.py) compares externally supplied records only. It takes the previous config and manifest bytes, an independent manifest digest, the proposed config, the inactive embedded preflight, and per-project [recovery broker status](https://github.com/Tran-Steven/do-again/blob/00b4cf9beafa4c19ac6232a293bf5e41fb64a723/src/do_again/supervisor/macos_server.py) and [upgrade assessments](../src/do_again/service/rollout.py) keyed by full project identity. It checks the original three rows in order, including their permissions, and permits only a source revision change and one appended delivery role in the comparison. A prior scoped controller grant, active service, unsettled outbox, in-flight effect or quarantined publication blocks it.

The result fingerprints the supplied inputs and always reports installation and activation as false. It cannot verify ownership, completeness, freshness, actual host collisions or a live registry. Epoch 2 models only a fresh registration entering maintenance at epoch 1 followed by its first activation. A prior registration needs separate reconciliation.

Installation remains blocked. The ordinary installer accepts two projects. The [native probe](../src/do_again/supervisor/macos_probe.py) requires Git execution and a synthetic promotion under the closed production gate. The delivery proposal has no Git executable. Changing the sealed gate also changes the manifest bound to the enforcement proof. A future maintenance upgrade needs independent, credential-free delivery qualification and a separately approved activation bound to the installed identity. Preserve every original account, journal and pending effect.

## Prepare and install

Use a clean, committed and CI-validated source checkout. Preparation requires no administrator access:

```sh
python3 tools/prepare_macos_supervisor.py --do-again-repo /absolute/do-again --jobpipe-repo /absolute/jobpipe --output /absolute/private-bundle
```

Preparation exports committed package objects and Git snapshots, selects unoccupied identities, packages and relocates a private Python runtime excluding host site packages, hashes every payload file, and writes the installer and native authentication script. Review the resulting manifest/configuration before invoking `osascript /absolute/private-bundle/authenticate.applescript`. The native dialog handles authentication; never supply passwords through command arguments or chat.

The authenticated installer checks the wrapper and root-owned stage against the sealed hashes. A fresh installation requires the package, installation journal, authority database and service definition all to be absent, with no prior registration or pending installation evidence. It creates two accounts, provisions separate worktrees under `/private/var/do-again-execution` and loads only `io.github.tran-steven.do-again.supervisor` in the system domain.

The same checks protect loaded and unloaded previews. Both require a closed production gate, the original project rows and snapshots, matching operator and account identities, an unchanged service definition and maintenance intent for every registered project. Both admission locks stay held across package replacement. Started effects, dedicated processes, extra registrations, incomplete records and aliases stop the upgrade. A two-project stage cannot replace a three-project installation even when launchd reports no loaded helper.

An unloaded preview remains unloaded after an approved update. Only a previously loaded maintenance helper is stopped and reloaded. A stopped, paused or active project needs separate reconciliation. Preserve interrupted identity creation and edited partial worktrees. Only an operator-owned partial tree containing Git metadata alone may finish materialization. The installer fetches exact snapshot objects even when the bundle advertises only remote-tracking references.

## Enforcement proof and recovery

Run `PYTHONPATH=src python3 tools/macos_supervisor_operator.py status --repo /absolute/project`, then `probe` for each project. Probes create unique synthetic operator-domain service fixtures and protected sentinels. They verify allowed work, Python/Bash denial of protected writes, alias attempts, credentials/privilege elevation, signals, raw CDP networking, authenticated sockets, existing-service kickstart/disable/bootout, and detached descendant cleanup. A failed or unavailable proof remains blocked. Sanitized bounded failure evidence is persisted in root-owned state and exposed through authenticated status, keeping uncertainty explicit across restart. Successful evidence binds source, OS and interpreter/sandbox hashes; runtime drift invalidates admission.

`pause`, `maintenance` and `stop` are scoped operator actions. `resume` is rejected until the production migration and verified enforcement gates are satisfied. The private Python runtime is sealed with the package; the helper never imports writable source or host site packages. Synthetic proof evidence is distinct from live acceptance. Do not replace an effect journal during rollback; leave maintenance in place when compatibility or ambiguity prevents recovery.

Local tests cover protocol rejection, authority races, PID reuse, output bounds, durable replay suppression and platform failure. Actual privileged UID/service isolation is **not measured** until post-install probes pass. Linux and Windows production execution through this boundary remain unsupported and blocked.

### Agent integration and legacy entrypoint hold

The production Agent now selects `BrokerExecutor`. Scratch Python/Bash, repository
scripts, unit tests and approved extended commands go to the authenticated
project socket and use supervisor-resolved interpreters in the assigned
engineering tree. They have no local-execution fallback. Script-supplied
environment variables and unsupported host administrative operations are blocked.
The Agent reads one bounded policy snapshot. An older grant for a retired host
operation cannot restore its handler. Explicit scripts keep their own interpreter
route. Extended Python requires a selected module and Git requires a selected
read subcommand. The supervisor must also register the exact executable.
These checks narrow the request vocabulary. The dedicated worker and OS enforce
the execution boundary.

Every script launch binds the original request fingerprint, assigned HEAD and
operator epoch. The broker checks the epoch before staging and again under the
pause/spawn lock. Pausing and resuming at the same HEAD invalidates the old
packet. Upgrade the client and supervisor together. The root helper reads Git
identity files directly. Requests requiring unavailable dirty-state or legacy
control-plane evidence remain blocked.

A lost execution reply or lost final observation yields
`blocked_ambiguous_replay`. Reconcile the original identity against the broker
ledger before authorizing any replacement. A missing or boolean return code
cannot prove process completion. Both `run_tests` and extended
`python -m unittest` need a complete successful summary with at least one pass.
The [shared parser](../src/do_again/core/runner_evidence.py) excludes skipped
and expected failures from passes. Broker evidence hashes nonempty stdout and
stderr in that order with a newline between streams. It records no inferred
runner duration. These summaries show what the runner reported. They cannot
prove test relevance or independent verification of worker code.

Foreground run, install, restart and runtime preparation reject before source
copying, service effects or browser preparation. Legacy runtime installation
remains disabled even if a future supervisor configuration admits execution.
Daemon startup and Agent claiming require active, production-ready, verified
admission. Cross-platform packaging/tests continue; Linux/Windows production
execution has no admitted native boundary and fails closed.

This is partial production integration. The sealed production gate remains false.
Immutable engineering-daemon deployment, atomic
claim/publication admission and browser delivery/rollover/archive admission are
still required. These source changes do not upgrade a legacy installed daemon.
### Service inspection and removal

`status`, `stop` and `uninstall` remain available for existing installations.
A loaded launch agent can be waiting to restart even with no running process.
Only positive stop evidence permits releasing the browser lease or treating
an offline inspection as stopped. A broken policy or edited configuration cannot prevent a stop by the
repository's existing service identity. If optional project details are missing,
the CLI skips the browser release and recap.

`uninstall` removes only a recognized project registration after the manager
confirms a stop. It checks the definition again before removal and verifies
the final state. The control worktree, local edits, copied runtime, policy,
logs, ledgers, delivery holds and recovery journals stay in place. Preserve them
if any manager command is unavailable, ambiguous or interrupted. Inspect the
project label and service definition before retrying. The
[manager tests](../tests/service_state/test_service.py) use simulated responses.

Legacy `install`, `start`, `restart`, foreground `run` and runtime preparation
remain closed. The [last source with the disabled installer bodies](https://github.com/Tran-Steven/do-again/tree/aab780cf38dd56828fbc9345dbfc47b5d926cf00)
is for isolated historical inspection. The intended replacement is the
immutable project-bound service under the supervisor described above. That
migration and installed qualification remain pending. The isolated worker
still verifies its package before reuse.

The historical `do_again.core.agent` module delegates its worker arguments
to the same daemon admission and shutdown path. It cannot start a browser,
bypass a configured monitor or claim a read canary. An embedded Chat project
keeps its ordinary runtime directory absent. Ordinary setup, repair, retries
and verification stay closed. The status and doctor commands can inspect
the project without granting admission. Stopping a service remains available
and skips creating a legacy recap for that role.

### Inspecting a copied runtime

`do-again upgrade` reports the existing runtime digest, unresolved execution
and delivery records, and relevant process state. `--offline` can disregard
queued, unclaimed requests only with a confirmed stop. A claim without a
verified terminal receipt, a live or unreadable monitor lock, or an
interrupted upgrade still blocks the inspection. `--apply` returns a deferred
result and exits 2 after a successful inspection. No copied installation is
staged, swapped, restarted or rolled back.

Keep `runtime_upgrade.json`, incidents, stage, live, failed and backup packages
in place. A prior completed transaction needs the matching project and
current runtime digest. If either has changed, reconcile the recorded service
state, hashes and package identities before planning any intervention.

[Revision 4595ec1](https://github.com/Tran-Steven/do-again/tree/4595ec1829f8c99b45f2f93ede072d9dcacbe01e)
retains the disabled swap code and 41 historical rollout tests for offline
inspection. The [current suite](../tests/service_state/test_rollout.py)
retains 26 existing cases. Eight replacements cover admission denial, dry
inspection, stopped queues, claims, process visibility, exact browser flags,
lock contention and recovery journals. The retired cases exercised package
mutation and rollback by bypassing the production gate. They provide no
installed migration evidence.

### Retired executor and regression scope

Importing `LocalExecutor` remains possible. Construction fails before any policy
read or write. The package and test tree contain no runnable copy. The
[pre-retirement revision](https://github.com/Tran-Steven/do-again/tree/7164a2ee46f230538857dfdb54cb30f7faf00bc4)
pairs the old source with its 43 original executor checks for isolated historical
inspection. Keep that revision out of installed services and preserve journals.

| Prior cases | Current coverage |
| --- | --- |
| 9 request, journal and restart cases | [Agent checks](../tests/git_control/test_executor.py) cover expiry, order, malformed records, conflicting identities, concurrent claims and ambiguous restarts. The former restart success case now requires refusal. |
| 14 authority, script and extended command cases | [Broker checks](../tests/native/test_broker_executor.py) cover the authority mismatch, repository script, five scratch cases and seven command boundaries. They inspect packets, request fingerprints and mocked outcomes. |
| 20 retired host cases | Six file and artifact cases, inventory parsing, screenshots, four update cases and eight launcher, signal or retarget cases leave the execution suite. The broker denial table covers their retired entrypoints even under an older policy. The [sealed read fixture](../tests/native/test_read_canary.py) and [rollout checks](../tests/service_state/test_rollout.py) have narrower scopes. |

The counts describe the old cases by purpose. The new checks use parameterized
inputs. They make no claim of equivalent host execution or installed Mac proof.


### Local Git commit capability

`git_commit` accepts only an original request identity/fingerprint, exact starting
HEAD and authority epoch, exact relative file paths, and a bounded commit message.
The authenticated socket fixes the project; the supervisor derives the branch
from the accepted goal revision. Neither scripts nor model requests select a
repository, branch, executable, arbitrary Git arguments, or credentials. Operator
policy must explicitly allow this capability before Agent requests can use it.

One durable execution reservation covers candidate creation and promotion. Each
fixed Git command runs with the dedicated identity through the same native
confinement and pause fence as script execution, using the sealed Apple Git.
Candidate metadata excludes hooks, host configuration, alternate objects,
replacement references and remote access. The index starts from the exact base
commit; the verified commit must have that single parent and change only selected
files. A no-op is a failed receipt rather than useful progress.

After descendants drain, the broker rechecks admission and exchanges sealed
metadata with the assigned `.git` using Darwin's atomic directory exchange.
There is no paired-rename fallback. A crash or lost receipt after the exchange
leaves a started reservation visible in status; that request cannot replay.
Completed requests return their original receipt without creating another commit.
Original source files and excluded edits are preserved.

Fixture regressions exercise actual Git data with a substituted execution backend;
they do not qualify the installed privileged RPC. Production remains disabled.
Before enabling it, qualification must exercise the broker under its immutable
installed runtime, and guarded upgrades must accept proven broker-owned metadata
and its audited new HEAD instead of assuming the initial operator-owned snapshot.
This migration, immutable worker integration, publication/dependencies and live
acceptance remain release gates.


The installed enforcement probe additionally exercises this broker against its
own synthetic repository and private proof journal. It verifies atomic promotion,
root-owned metadata, identical receipt replay and unchanged live HEAD/excluded
edits. A root-created fixture authority admits only that synthetic transaction;
the real maintenance fence guards every command and promotion. The live sealed
production flag is never changed. This proves the installed implementation's
local commit boundary; it does not resume the worker, qualify publication or
start a production acceptance window.


### Approved dependency capability

`dependency_install` accepts an artifact identifier and exact request/head/epoch
fences. Its project-bound approval must be sealed into the installation using
`--dependency-lock`: a JSON object keyed only by `do-again` and/or `jobpipe`, whose
arrays contain `{id, name, version, url, sha256}` records. No artifacts are approved
by default. Duplicate identities, other projects, incomplete hashes and arbitrary
origins fail closed. Agent policy must separately permit the operation.

The trusted broker retrieves only the exact HTTPS wheel on
`files.pythonhosted.org`, with certificate validation, no redirects/proxies and
bounded response/time budgets. Scripts receive no network capability. Hash,
package/version and pure-Python wheel metadata must match. Paths, links, duplicate
members, archive expansion, startup `.pth` hooks and wheel installer scripts are
checked before extraction. This first slice deliberately excludes native wheels
and source/build downloads.

The immutable extraction module executes under the project UID and native
confinement into a fresh request cache, returning its `site_packages` path for
confined tests/scripts to import explicitly. The privileged worker never imports
these packages. A conclusive pause before installation produces a failed terminal
receipt. Uncertain admission/crashes retain started state; terminal replay cannot
install twice. Root journals and original workspace files are preserved.

Local real-extraction fixtures and malicious archive/network regressions validate
the source capability. Installed dependency qualification is not yet measured;
the installed source remains the PR #52 milestone. Production and live acceptance
remain closed until the remaining installed qualification, worker and release gates pass.


### Scoped GitHub publication

`git_publish` accepts only bounded PR title/body and original request/head/epoch
identity. The sealed project configuration binds `Tran-Steven/do-again` or
`Tran-Steven/jobpipe`; the accepted goal derives the `do-again/task-…` branch.
No packet selects a remote, ref, executable, credential, force flag or API path.
The confined immutable exporter reads a bounded canonical unsigned single-parent
commit, including binary blobs and deletions. Oversized changes and unavailable
remote parents require an explicit synchronization task.

Only the trusted supervisor sends HTTPS Git-data requests. It verifies remote
blob/tree/commit identities before creating or advancing the reserved branch,
uses non-force updates, and requires independent branch and PR read-back. Main,
repository administration and unrelated endpoints are excluded. Existing matching
PRs receive the requested title/body; new PRs start as drafts. API requests never
execute Git with credentials or expose tokens to execution users. Supported API
contracts: https://docs.github.com/en/rest/git/commits and
https://docs.github.com/en/rest/git/refs.

An operator can enroll the existing authenticated GitHub CLI credential using
`tools/macos_supervisor_operator.py enroll-github --repo /absolute/project`.
Enrollment requires maintenance and the authenticated operator socket. The token
is kept only in root-owned private supervisor state, excluded from journals,
command arguments, model input, receipts and status. No credential is enrolled by
default. This operator tool is not an untrusted-script administrative interface.

Publication intent and execution reservation commit in one SQLite transaction.
Uncertain network/ref/PR effects remain started and cannot replay. The separate
`git_publication_reconcile` operation reads only the original repository, ref,
head and exact PR payload. Positive independent evidence can finish the original
receipt while maintenance or pause remains in force. Missing/changed evidence
stays uncertain; reconciliation never sends a mutation. Additive intent records
preserve existing authority, execution and compatibility journals.

Source fixtures exercise real Git export, scoped remote effects, exact payload
read-back, pause, changed tips, receipt replay and restart/lost-response recovery.
Installed publication/network qualification, immutable worker integration and
live acceptance remain pending. No production-ready flag is changed by this work.


Broker HTTPS uses the OS certificate roots copied into the sealed build manifest.
It does not use host site packages, relocated-interpreter CA defaults or
`SSL_CERT_FILE`/`SSL_CERT_DIR` to select trust. Native enforcement identity also
binds the complete installed manifest, so replacing a runtime, Git binary or trust
bundle under the same source commit invalidates an earlier proof. The native
probe verifies immutable extraction/export module imports under confinement.

### Installed capability qualification

After maintenance installation and a fresh native boundary `probe`, the trusted
operator can enroll the existing GitHub credential with `enroll-github`, then run
`qualify-capabilities`. This explicit operation downloads the fixed SHA-256
packaging 25.0 pure wheel, installs and imports it under the dedicated identity,
and replays the terminal dependency receipt without another installation.
The qualification approval is private to the synthetic fixture; production
artifact policy is unchanged.

For Do Again, it also copies inert approved Git data into an isolated fixture,
checks out the assigned snapshot under confinement, commits one synthetic file
through actual broker promotion, and publishes one clearly marked draft canary
PR through the installed scoped GitHub capability. It verifies receipt replay.
jobpipe measures dependency execution only; its publication is not measured by
this operation. Neither engineering worktree nor operator intent changes. The
production flag stays false, and these receipts never count as useful progress.

Qualification uses the supervisor execution journal and deterministic identities
bound to the complete installed manifest. Interrupted preparation blocks
repetition for evidence review. Interrupted publication permits only read-only
reconciliation of the original repository/ref/head/PR content; it never submits
another effect. Fixture files and the draft PR are retained for audit. A changed
live authority invalidates the result. This is capability evidence, not worker
integration, end-to-end acceptance, or release authorization.

## Proposed one-request ordinary Chat canary

The [source verification record](delivery-qualification.md) covers the default-off CLI and single gesture budget. The [isolated fixture preparation](isolated-read-fixture.md) provides a separate closed installer, main checkout and scope. Preserve the three installed identities observed on the Mac. Keep the installed operator in maintenance.

**On hold.** This is a specification for a separately approved installed test. It grants no maintenance exception, account access or service activation. Do not use a real goal, an evaluation packet, a provider, a model workload or another executor's control files.

1. Require an authorized test window, the approved immutable install and policy hashes, execution user and socket, exact service configuration, and a dedicated private fixture repository, clean checkout and private control branch. Verify the signed-in account and project binding locally. Verify ordinary Chat, the required model and effort in the controls and the exact conversation immediately before and after dispatch. Retain private evidence hashes. Never infer the selected route from prompt text or silently choose a fallback. Stop on quota, login, maintenance, UI change, route mismatch, active work or a nonempty composer.
2. The only tracked fixture is `do-again-chat-route.json` with the UTF-8 bytes `{"surface":"Chat","model":"GPT-6.2","effort":"High"}` plus LF. Require 53 bytes and SHA-256 `889bc74d28b2d00d8d206eb57aaf10ba40a9c5583e34227aad80509424baeb79`. Use one fresh ID, a five-minute TTL, a 30-second timeout and expected clean main at the verified fixture HEAD. Allow only `read_file` with `{"path":"$REPO/do-again-chat-route.json","mode":"head","max_bytes":53}`. Fence the reviewed request before accepting it. No commands, browser self-test, second request or unrelated continuation.
3. Require matching request, remote claim and local started identity, one execution, unchanged authority snapshots, one terminal receipt and exact result length and digest. Check the published branch independently. Record the queued notification fingerprint. Pause any additional sends. Across an authorized service restart and sleep/wake with work pending, require unchanged ownership and at most one notification of that receipt. Verify the exact notification in the bound conversation and one stable corresponding reply acknowledging the receipt ID and result. Re-observe the original request without another commit, click or execution. Retain a private timeline and return to maintenance.
4. A lost response cannot authorize a resend. Reconcile the existing marker read-only. Missing or ambiguous evidence, a changed binding, unexpected wake behavior or another scheduled action ends the canary unresolved. This budget authorizes no automatic reconciliation prompt. If that limit cannot be enforced, do not start.

At `3ac1bd9f` a Mac source fixture used a local bare Git remote and a temporary policy. A real `LocalExecutor` read the 53 bytes. The claim, started ledger, terminal receipt and single queued notification agreed. A new Agent instance found the existing receipt, leaving the remote tip and execution count unchanged. No browser or installed service participated. The lifecycle, authenticated route and delivery checks above remain open.

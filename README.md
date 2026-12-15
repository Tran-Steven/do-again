# Do Again

[![PyPI](https://img.shields.io/pypi/v/do-again?label=PyPI)](https://pypi.org/project/do-again/)
[![npm](https://img.shields.io/npm/v/do-again?label=npm)](https://www.npmjs.com/package/do-again)
[![CI](https://github.com/Tran-Steven/do-again/actions/workflows/ci.yml/badge.svg)](https://github.com/Tran-Steven/do-again/actions/workflows/ci.yml)
[![Python](https://img.shields.io/pypi/pyversions/do-again)](https://pypi.org/project/do-again/)
[![License](https://img.shields.io/github/license/Tran-Steven/do-again)](https://github.com/Tran-Steven/do-again/blob/main/LICENSE)
[![npm downloads](https://img.shields.io/npm/dw/do-again)](https://www.npmjs.com/package/do-again)

Do Again is a developer-alpha local execution bridge for AI coding workflows. An agent writes a scoped request to a dedicated Git control branch, a local policy-controlled runner executes it, and a durable receipt comes back through Git. Optional browser automation connects that loop to a dedicated ChatGPT conversation without embedding an inference API key in the project.

## Architecture

~~~text
ChatGPT / coding agent
        |
        | scoped request JSON
        v
operator-control branch
        |
        v
local Do Again agent
  | validate policy / TTL / fingerprint
  | acquire durable claim
  | write local started ledger
  | execute local operation
  v
durable receipt + local ledger
        |
        +--> Git control branch
        +--> project ChatGPT conversation (optional)
~~~

The Git control branch records requests and receipts. Local ledgers and Git-backed claims guard against replay. [Recovery and evidence](docs/delivery-qualification.md#recovery-evidence-on-december-14) explains what survives a restart and when the runner must stop.

The [dedicated macOS execution-user preview](docs/macos-execution.md) provides a separately installed supervisor and synthetic enforcement probes. The Agent source routes admitted script/test execution through this authenticated broker. Legacy runtime preparation, install, restart and foreground run now fail closed; engineering automation remains held until immutable daemon deployment, scoped repository brokers and remaining production gates pass. These source changes do not retrofit confinement into older copied installations.

## Install

~~~bash
pip install do-again
~~~

or:

~~~bash
npm install -g do-again
~~~

The npm launcher requires Node.js 18+ and Python 3.11+.

## Setup and verification

This source tree keeps legacy runtime preparation, installation, start and restart closed. These checks happen before opening a browser. See the [native gates](docs/macos-execution.md) before changing an installation. A local package or a configured project alone does not grant execution authority.

With a separately admitted project and a running service, an explicit `do-again verify` reserves one read-only request before the browser gesture. `SETUP_OK` and `verification=end_to_end` require the matching Git request, execution evidence and status receipt. If a timeout leaves a reservation, the same command checks that ID again without sending another prompt. Once proof is complete, a new explicit invocation begins a separate verification.

## Normal operation

Use `do-again status` or `do-again list` to inspect local state. Use `do-again stop` when you intend to stop a project.

The stop command prints a short **work recap** and saves a local Markdown
snapshot in the project's private Do Again state directory under
`session_reports/`. It covers the current daemon session when the startup
timestamp is known; otherwise it explicitly falls back to the last 24 hours.
It shows successful, failed, and unfinished requests, project Git commits,
watchdog state, and browser-delivery warnings. A successful request is **not**
automatically labeled a shipped feature, and local commits may include work
outside Do Again. Recaps are never posted to GitHub or ChatGPT.

To view a digest without ending the session:

~~~bash
do-again summary
do-again summary --hours 8
do-again summary --json
~~~

After a stop, `session_reports/latest.md` and `session_reports/latest.json` contain the recap. Closing a tab does not stop the service. The report separates verified terminal results, unbound records, unknown outcomes and repeated blockers. A wake count records activity. Only a separate verified decision can demonstrate progress.

An upgrade preflight inspects the execution ledger, pending deliveries, claims and executor state. An offline preflight still respects the installation gate. Keep incomplete records until their effects can be reconciled. Setup without a service can still configure the control branch and open a project conversation. Treat it as an explicit action, never as a health probe.

## Request and receipt safety

Requests live under automation/do_again/requests/<request-id>.json and receipts under automation/do_again/receipts/<request-id>.json.

Core invariants:

- request IDs are fingerprinted against their content;
- changed content under a reused request ID is a conflict;
- Git-backed claims prevent two agents from both executing one request;
- a durable local started ledger is written before execution;
- ambiguous started state is never silently replayed;
- ambiguous replay becomes blocked_ambiguous_replay;
- terminal receipts can be republished from the local ledger without re-execution.

### Operator acknowledgement and goal progress

Requests may include continuation metadata with acknowledged_receipts, goal_state, optional goal_id, and summary. Acknowledged receipt IDs must already exist durably.

The local ledger first records that a callback accepted a receipt for queuing. A visible user turn proves submission only. The [delivery protocol](docs/delivery-qualification.md) requires a stable answer to that exact reserved turn and matching terminal fields before removing a batch. Independent retrieval, an accepted goal transition and useful progress each need their own evidence.

### Binding a project to ordinary Chat

A project may restrict browser delivery with a tracked `do-again-chat-route.json` at the root of its original checkout. A minimal pin looks like this.

```json
{"surface":"Chat","model":"GPT-6.2","effort":"High"}
```

The pin grants no permission to launch a browser or service. It checks the existing UI selection. It does not operate the picker. A pinned project requires positive evidence of the selected Chat control and the exact model and effort in visible controls outside message history. Unknown controls, automatic model labels, ambiguity and mismatches stop the send. The private project checkout must contain the pin. If the current Git revision contains a pin, its file must be present and byte-identical. Without a pin, guarded sends still require an unambiguous ordinary Chat selection and a visible model and effort. The source does not choose a fallback. Browser setup's standalone self-test has no project binding. UI observations cannot attest provider model internals or billing.

Project messages require the intended conversation, an empty focused editor and the exact inserted text before Enter. Acceptance requires a new matching user turn in the same destination. Only a new-chat bootstrap or rollover can acquire a new conversation ID. A changed destination, a missing turn or a timeout after Enter requires reconciliation. Never resend an uncertain turn. The private journal records the prompt digest, target and selection evidence for the isolated planner, its receipt, the successor handoff and receipt batches. The bounded rollover packet uses the same request order as the watchdog and retains the latest receipts by finish time. A readiness token alone cannot prove the agent retrieved additional context.

### Interrupted isolated work

A single isolated plan runs only its fingerprinted request. If the controller lost the local journal update after publication, it can recover from a request with the same canonical JSON fingerprint under the original ID on the designated remote branch. A dirty or divergent checkout or an absent or changed request prevents recovery. Isolated synchronization only fast-forwards. An isolated publication checks a private index against the remote parent and pushes the specific single-file commit. Local-only changes stay local. Older records without the new binding evidence require reconciliation. Do not delete a planning journal to force a retry.

A published plan with a pending receipt acknowledgment blocks a different plan. If the browser explicitly refused a receipt before its dispatch hook, a later invocation may try again with the identical request, execution context, receipt, prompt, conversation and route. The private journal allows three attempts total. It never retries on a timer. A crash with a reservation, a missing hook, any ambiguous send or an error after dispatch still requires reconciliation.

Receipt reuse checks the planned conversation, exact receipt digest, manifest, pinned image, test counts and local patch. Only a single unambiguous reply can confirm receipt. A count of zero executed tests cannot establish success. Sandbox advancement journals the proposed Git object before updating the private ref. A restart can adopt that exact clean commit after verifying the parent, tree, patch and receipt. A dirty working tree, changed ref or ambiguous earlier interruption remains blocked. Completion of a test cycle, delivery of a message and a model declaration of completion remain separate from product acceptance.

## Diagnostics

Recent history:

~~~bash
do-again history
do-again history --limit 50
~~~

Trace one request across request, claim, local ledger, receipt, and conflicts:

~~~bash
do-again trace <request-id>
~~~

Read or follow service logs:

~~~bash
do-again logs
do-again logs --stream stderr
do-again logs --follow
~~~

Repository-aware health checks:

~~~bash
do-again doctor
do-again doctor --fix
~~~

doctor --fix is conservative. It may repair deterministic local state such as missing runtime directories or a missing clean control worktree. It does not silently reinstall or restart services, overwrite the copied runtime, switch browser modes, or bypass ChatGPT authentication.

## Safe cancel and retry

To stop a queued request, use its original ID.

~~~bash
do-again cancel <request-id>
~~~

The command checks the remote request, claim, receipt and local execution records. A competing claim stops publication. The cancellation marker records intent. Wait for the matching terminal receipt before treating the cancellation as confirmed. If you provide `--reason`, it goes on the Git control branch. Omit private details.

To retry a verified failure or block, use the ID of that attempt.

~~~bash
do-again retry <request-id>
~~~

The first retry creates a new request with refreshed timestamps, the original time limit, arguments and expectations, and a link to the exact parent receipt. Calling the command again for the same parent finds the existing retry. If the child fails, inspect its receipt and use the child's ID for another attempt. The command prints IDs and status only.

Success, cancellation, ambiguous replay, incomplete evidence and a prior unverified retry all require separate handling. Use `trace` to inspect the original ID locally. Keep one-request read fixtures and isolated plans on their dedicated paths. See the [recovery record](docs/delivery-qualification.md#claim-cancellation-and-retry).

## Browser runtime

Do Again uses a dedicated automation profile rather than the user's normal Chrome profile. CDP is loopback-only.

Default browser mode is auto:

1. initial authentication may be visible;
2. the saved profile is tested in modern Chromium headless mode;
3. if that authenticated session is unreliable headless, Do Again falls back to a real background browser process;
4. later operation reuses the verified mode without normal foreground interaction.

Useful controls:

~~~bash
do-again browser status
do-again browser test
do-again browser login
do-again browser stop
~~~

Browser receipt delivery uses a durable outbox. Failed sends remain queued instead of losing the local receipt.

## Transactional conversation rollover

The configured conversation-length threshold or an explicit context warning can trigger a handoff. Do Again keeps the full private checkpoint and sends a [bounded successor prompt](docs/delivery-qualification.md#what-the-next-conversation-receives). It checks the current goal, cancellation state, Git heads and recent receipts.

Before Enter, the journal binds one target and prompt to the project. The original conversation remains active until the successor proves a matching exchange and its binding is durable. An interrupted send stays on hold. A failure archiving the predecessor can be reconciled later without sending the handoff again.

## Safe chat cleanup

Do Again never deletes conversations.

Automatic archival requires strong ownership provenance:

- the chat was created by Do Again and is recorded in the project's durable owned-chat registry; or
- a historical chat is independently verified by its project bootstrap content and corroborating local request/receipt evidence, a durable project rollover/checkpoint reference, or a URL from Do Again's dedicated Chrome-profile history. Both initial readiness and acknowledged rollover-handoff conversations are supported.

Every currently bound project chat is globally excluded from archival.

~~~bash
do-again chats discover
do-again chats verify --candidate <conversation-id>
do-again chats cleanup
do-again chats cleanup --apply
do-again chats status
do-again chats run
~~~

`chats discover` automatically surfaces predecessors from the saved project binding, rollover transaction, durable checkpoints, and read-only history of Do Again's dedicated Chrome profile without treating any URL alone as proof of ownership. Use `chats verify --candidate <conversation-id>` to confirm a historical candidate against its actual authenticated chat content before it becomes eligible. Cleanup is dry-run by default. Archival retries are idempotent. Unowned or active chats are blocked before archive UI interaction.

## Service lifecycle

Each project has a private runtime, control worktree, state directory, policy and service label. Keep these files intact during recovery. The [read-only storage inventory](docs/storage-cleanup.md) can inspect an explicit local project directory. Its results never authorize deletion.

## Continuous development and stall reporting

The following settings describe a separately admitted project. Continuous development is opt-in. Configuration alone cannot open a closed runtime.

~~~toml
continuous = true
idle_seconds = 1800
recovery_seconds = 900
report_stalls = true
stall_issue_repo = "YOUR_ORG/do-again"
~~~

With continuous mode enabled, Do Again evaluates project liveness after browser receipt delivery is drained. It waits for pending requests, preserves uncertainty through restart and escalates stuck work. Each accepted goal revision has one idle continuation per verified decision. A new receipt ID alone cannot renew it. A CI wait requires a successful, fingerprinted goal request with a goal ID. The default run attempt is 1. A new attempt needs an explicit matching `continuation.ci.run_attempt`.

Issue reporting is optional and requires an authenticated GitHub CLI with permission to create issues in the configured destination. Reports are sanitized and deduplicated; browser content, credentials, prompts, candidate/customer data, and raw private logs are excluded. If GitHub reporting is unavailable, local liveness state remains visible through do-again status.

Continuous mode does not make browser submission equivalent to acknowledged progress, does not replay uncertain non-idempotent claims, and does not change application/submission authorization. Disable continuous mode for intentionally completed or paused projects.

## Security model

Do Again is built around explicit operation, binary, and path policy; dedicated control-branch validation; bounded TTLs; request fingerprints; local exact-once ledgers; Git-backed distributed claims; project-scoped runtime state; a dedicated browser profile; localhost-only CDP; no stored ChatGPT credentials; no automatic replay of ambiguous mutations; and no archival without verified ownership provenance.

It should not be configured as unrestricted shell access.

## Validation and resilience

Full unit and regression suite:

~~~bash
PYTHONPATH=src python -m unittest discover -s tests -v
~~~

Disposable browser smoke:

~~~bash
python tools/browser_smoke.py
~~~

Isolated local-agent soak benchmark:

~~~bash
PYTHONPATH=src python tools/agent_soak.py --requests 250
~~~

The soak benchmark measures local Agent.process_path processing only. It excludes Git remote, browser, ChatGPT, and network latency.

A representative 250-request hardening run measured:

~~~text
requests:          250
executions:        250
duplicate replays: 250
restart replays:   250
exact once:        true

median: 5.624 ms
p95:   11.314 ms
max:   19.860 ms
~~~

These are empirical local-machine measurements, not an end-to-end SLA.

## Development

~~~bash
git clone https://github.com/Tran-Steven/do-again.git
cd do-again
python -m pip install .
PYTHONPATH=src python -m unittest discover -s tests -v
python tools/browser_smoke.py
PYTHONPATH=src python tools/agent_soak.py --requests 250
do-again doctor
~~~

CI covers Python 3.11, 3.12, and 3.13 across Linux, macOS, and Windows, plus browser-smoke, npm-package, and artifact-install validation.

## License

MIT

Rollout ignores only children positively identified as exited zombies. Live children and children with unavailable process state still block cutover. Process filtering does not override started-ledger or uncertain-delivery blockers.

Browser submission uses one Enter gesture. Missing composer acceptance and all exceptions after that gesture are uncertain and prohibit a fallback click or automatic resend. Pre-dispatch composer failures remain distinguishable. A durable pre-dispatch intent journal and separate acknowledgment are still required before M3 acceptance.
### Operator authority journal (integration foundation)

`AuthorityRegistry` stores explicit `active`, `paused`, `maintenance`, and
`stopped` intent, an accepted goal revision, and a monotonically increasing
authority epoch in a separate SQLite journal. Missing, corrupt, unsupported,
symlinked, or unregistered authority denies admission. Initialization grants
no project authority. Admission and pause use the same transaction lock:
operator pause waits for an effect's initiation boundary, then prevents new
admissions while admitted execution may drain. Project identity comes from
the trusted repository connection, never a request payload.

This module is an integration foundation, not a deployed security boundary.
Privileged entrypoints still need integration, and native confinement must
protect the journal before arbitrary scripts can run under its authority.
Do not deploy or claim M2 acceptance from these registry tests alone.

### Scoped local Git transactions (v1 integration foundation)

The dedicated-identity broker's local Git transaction primitives copy only Git
object, index and reference data into request scratch space. Repository hooks,
configuration includes, filters, alternates and replacement references are not
imported. A transaction binds an exact starting commit and a supervisor-reserved
`do-again/` branch; commits rebuild the index and accept explicit relative paths.
Candidate metadata is validated and copied to a fresh sealed directory before
any future authoritative promotion. Git must execute through the native
confinement boundary, never as the root supervisor.

The macOS bundle preparer seals an Apple-signed Git executable alongside Python.
Installation qualification now requires a real confined edit-to-commit transaction
in synthetic scratch space, including exact-path and unchanged-authority checks.
A missing native Git binary blocks qualification without host-tool fallback.

These primitives are not yet exposed by the installed broker. Guarded metadata
promotion, durable effect admission, repository publication, approved dependency
retrieval and immutable worker integration remain release blockers. Their fixture
tests do not qualify native execution or the autonomous development loop. Both
projects remain in maintenance until installed end-to-end evidence passes.

Native qualification retains escape-test evidence in its original scratch
space and allocates fresh roots for the following Git transaction. Forbidden
aliases remain rejected; proof sequencing does not relax confinement.

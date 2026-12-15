# Do Again

[![PyPI](https://img.shields.io/pypi/v/do-again?label=PyPI)](https://pypi.org/project/do-again/)
[![npm](https://img.shields.io/npm/v/do-again?label=npm)](https://www.npmjs.com/package/do-again)
[![CI](https://github.com/Tran-Steven/do-again/actions/workflows/ci.yml/badge.svg)](https://github.com/Tran-Steven/do-again/actions/workflows/ci.yml)
[![Python](https://img.shields.io/pypi/pyversions/do-again)](https://pypi.org/project/do-again/)
[![License](https://img.shields.io/github/license/Tran-Steven/do-again)](https://github.com/Tran-Steven/do-again/blob/main/LICENSE)
[![npm downloads](https://img.shields.io/npm/dw/do-again)](https://www.npmjs.com/package/do-again)

Do Again is a developer preview for controlled local work. A project can send a scoped request over Git and reconcile the result through a durable receipt. Projects that already have a controller can instead use the same ordinary Chat delivery code and keep their own rules for evidence, budgets and decisions.

**Start with inspection.** The macOS production migration and installed one-read exercise remain on hold. Package tests use disconnected data and loopback browsers. An installation, a successful send and a useful outcome each need separate evidence.

| If you need to… | Start here |
| --- | --- |
| Check a delivery or a stalled goal | [Recurring failures](docs/delivery-qualification.md#field-failures-through-128) · [Recovery rules](docs/delivery-qualification.md#recovery-evidence-on-december-14) |
| Connect an existing project controller | [Embedded review](docs/delivery-qualification.md#embedded-review) · [Mac restrictions](docs/macos-execution.md#delivery-only-projects) |
| Understand what can run on a Mac | [Maintenance and native qualification](docs/macos-execution.md) |
| Reproduce the isolated read exercise | [Fixture and evidence boundaries](docs/isolated-read-fixture.md) |
| Review unused branches or disk usage | [Branch inventory](docs/branch-cleanup.md) · [Storage inventory](docs/storage-cleanup.md) |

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

A stop saves a private recap in `session_reports/latest.md` and `session_reports/latest.json`. It covers the current session or, when the startup time is unknown, the past 24 hours. It separates verified results, unbound records, unknown outcomes and repeated blockers. Local commits can include unrelated changes. A wake records activity. Only a separate assessment can establish progress. Closing the tab leaves the service running.

Read a recap without stopping the project.

~~~bash
do-again summary
do-again summary --hours 8
do-again summary --json
~~~

An upgrade preflight inspects the execution ledger, pending deliveries, claims and executor state. An offline preflight still respects the installation gate. Keep incomplete records until their effects can be reconciled. Setup without a service can still configure the control branch and open a project conversation. Treat it as an explicit action, never as a health probe.

## Request and receipt safety

Requests and receipts live under `automation/do_again/{requests,receipts}/<request-id>.json` on the control branch.

Each ID is bound to the request content. Changed content under the same ID is a conflict. The runner takes a Git claim and records a local start before execution. Missing terminal evidence yields `blocked_ambiguous_replay`. A known terminal receipt can be published again from the ledger without re-executing the work.

### Operator acknowledgement and goal progress

Requests may include continuation metadata with acknowledged_receipts, goal_state, optional goal_id, and summary. Acknowledged receipt IDs must already exist durably.

The local ledger first records that a callback accepted a receipt for queuing. The browser uses one Enter gesture. An uncertain outcome stops automatic retries. A visible user turn proves submission only. The [delivery protocol](docs/delivery-qualification.md) requires a stable answer to that exact reserved turn and matching terminal fields before removing a batch. Independent retrieval, an accepted goal transition and useful progress each need their own evidence.

### Binding a project to ordinary Chat

A project may restrict browser delivery with a tracked `do-again-chat-route.json` at the root of its original checkout. A minimal pin looks like this.

```json
{"surface":"Chat","model":"GPT-6.2","effort":"High"}
```

The pin grants no permission to launch a browser or service. It checks the existing UI selection. It does not operate the picker. A pinned project requires positive evidence of the selected Chat control and the exact model and effort in visible controls outside message history. Unknown controls, automatic model labels, ambiguity and mismatches stop the send. The private project checkout must contain the pin. If the current Git revision contains a pin, its file must be present and byte-identical. Without a pin, guarded sends still require an unambiguous ordinary Chat selection and a visible model and effort. The source does not choose a fallback. The optional browser self-test has no project binding. UI observations cannot attest provider model internals or billing.

Project messages require the intended conversation, an empty focused editor and the exact inserted text before Enter. Acceptance requires a new matching user turn in the same destination. Only a new-chat bootstrap or rollover can acquire a new conversation ID. A changed destination, a missing turn or a timeout after Enter requires reconciliation. Never resend an uncertain turn. The private journal records the prompt digest, target and selection evidence for the isolated planner, its receipt, the successor handoff and receipt batches. The bounded rollover packet uses the same request order as the watchdog and retains the latest receipts by finish time. Local recaps count observed model and effort selections separately for pinned and unpinned wakes. A readiness token alone cannot prove the agent retrieved additional context.

A controller that owns its own scheduling and decisions can opt into an exclusive [embedded role](docs/delivery-qualification.md#embedded-review). That role has no ordinary service, executor or Git publication capability. `status` and `doctor` identify the role and leave native approval unchecked.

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

Do Again uses a dedicated profile and a local connection to Chromium. `browser status` and `doctor` inspect an existing tab. With none open, the current session is unverified. `browser login` signs in without sending a message. The old `--skip-test` option remains accepted. Automatic mode can check headless access or reuse a verified background process. Keep the visible model and effort selection under operator control.

~~~bash
do-again browser status
do-again browser login
do-again browser stop
~~~

Each new launch records a private instance identifier. The browser must confirm the same process, profile, arguments and local connection before use or shutdown. If a prior launch cannot be identified, preserve the state and inspect the dedicated browser before any restart. An interrupted launch without a recorded process ID needs manual reconciliation.

Only request `do-again browser test` when explicitly authorized to send a real test prompt to a new conversation. An incorrect or partial acknowledgment fails. Preserve an uncertain turn and inspect the original tab before considering another test.

The durable outbox retains a receipt until the exact reserved turn is acknowledged. An interrupted submission requires reconciliation.

## Transactional conversation rollover

The configured conversation-length threshold or an explicit context warning can trigger a handoff. Do Again keeps the full private checkpoint and sends a [bounded successor prompt](docs/delivery-qualification.md#what-the-next-conversation-receives). It checks the current goal, cancellation state, Git heads and recent receipts.

Before Enter, the journal binds one target and prompt to the project. The original conversation remains active until the successor proves a matching exchange and its binding is durable. An interrupted send stays on hold. A failure archiving the predecessor can be reconciled later without sending the handoff again.

## Safe chat cleanup

Do Again can archive its own inactive conversations. It never deletes them. A project binding, receipt, checkpoint or history entry can suggest a candidate. For an older chat outside the ownership registry, verification also needs the original project bootstrap or handoff and its matching reply.

Start with discovery and a dry run. Replace `CHAT_ID` with one conversation ID.

~~~bash
do-again chats discover
do-again chats verify --candidate CHAT_ID
do-again chats cleanup --candidate CHAT_ID
do-again chats status
~~~

After checking the selection, queue and process just that chat.

~~~bash
do-again chats cleanup --candidate CHAT_ID --apply
do-again chats run --candidate CHAT_ID
~~~

Omitting `--candidate` expands cleanup to the eligible set or runs the whole pending queue. Bound chats and unresolved transitions stay protected. After an uncertain click, inspect the queue and the actual conversation before acting again. See [archive recovery](docs/delivery-qualification.md#archive-recovery).

## Service lifecycle

Each project has a private runtime, control worktree, state directory, policy and service label. Rollout ignores only children confirmed to have exited as zombies. A live or unknown child, a started ledger or an uncertain delivery blocks cutover. Keep these files intact during recovery. The [read-only storage inventory](docs/storage-cleanup.md) can inspect an explicit local project directory. Its results never authorize deletion.

## Continuous development and stall reporting

Continuous development is opt-in for separately admitted services. These settings belong in the project's `[do_again]` section. An embedded controller owns its own schedule.

~~~toml
[do_again]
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

## Development and checks

Use a disposable checkout and a private test home. Tests use temporary projects and synthetic conversations. A browser smoke test opens a disposable profile against a local fixture. These commands do not install a service.

~~~bash
python -m pip install .
python -m unittest discover -s tests -v
python tools/browser_smoke.py
~~~

The full suite runs on Linux, macOS and Windows under Python 3.11–3.13. For a focused run use `python -m unittest discover -s tests -p 'test_handoff_recovery.py'`. Keep the package markers in each test folder so discovery reaches the nested files.

| Code | Coverage |
| --- | --- |
| [Browser](src/do_again/browser) | [Turns, binding, archives and recovery](tests/chat) |
| [Commands](src/do_again/commands) and [CLI](src/do_again/cli.py) | [CLI, platform and inventory checks](tests/commands) |
| [Requests, receipts and ledgers](src/do_again/core) | [Git control and replay](tests/git_control) |
| [Service](src/do_again/service) | [Liveness, restart and recaps](tests/service_state) · [Isolated planning and execution](tests/isolated) |
| [Supervisor](src/do_again/supervisor) | [Native and canary fixtures](tests/native) |

The [offline cycle test](tests/test_isolated_cycle.py) and its command in `cli.py` retain the paths watched by [container acceptance](.github/workflows/isolated-cycle-acceptance.yml). [Artifact verification](tools/verify_artifacts.py) checks the wheel, source archive, npm distribution and sealed source export. It runs the Chat group again against both Python installations.

The [local soak](tools/agent_soak.py) measures request handling only. A [historical 250-request run](https://github.com/Tran-Steven/do-again/blob/114de1cf48934eb73daf8d6e2abd3f019cd638b8/README.md#validation-and-resilience) recorded a 5.624 ms median and 11.314 ms p95. Remote Git, browser, model and network time were excluded.

## License

MIT

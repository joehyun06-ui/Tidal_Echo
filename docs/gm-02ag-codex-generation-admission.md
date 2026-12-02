# GM-02AG Codex generation admission

The functional parent is #315 at `0489a39c3d6a2e8b5f18c6bb34fc2298b393cf3d`.

AG admits an already persisted canonical Web message into the native Codex
SQLite job store. `codex_generation_jobs` is the admission receipt. Its unique
`canonical_message_id` binds the exact session, canonical input digest, server
generation ID, client message ID, callback identity and original creation time.
Status, leases, attempt counts, thread and turn bindings, assistant message ID,
errors and update time remain runtime state.

## Enablement

The canary loop can explicitly call `install_codex_admission_candidate()` in
`examples.api_loop_codex_canary`. The returned coordinator is bound to the
integration, runtime controller and their configured relay and native stores.
On the corresponding relay, call
`codex_canary_relay_integration.install_admission_ack(relay_module)` after
installing the existing canary relay integration. Both bindings are off by
default. Enable the relay ACK parser before enabling the loop coordinator so
legacy acknowledgments continue to work during the transition.

The existing authenticated `/loop/ingest` path performs Codex admission through
the installed coordinator. The candidate rejects request-supplied generation,
client message and callback IDs. Canonical Web provenance, text matching,
attachment limits, image digests, context inclusion and continuity rules reuse
the existing input contracts. Relay message reads and native admission lookups
use SQLite URI `mode=ro` and `query_only`.

Fresh admission requires Codex session authority and an active pinned native
session. The existing native enqueue transaction rechecks pin and compaction,
copies the thread snapshot and inserts a queued job with zero attempts and no
lease. An exact historical delivery can return an existing job across worker
state transitions, preserving evidence and current status. A changed session or
digest conflicts. Uninitialized or malformed native schema fails closed.

## Acknowledgment and recovery

| Result | Evidence |
| --- | --- |
| Fresh native admission | `admission_state=committed` and `current_status=queued` |
| Historical same input | `admission_state=committed` and the observed job status |
| Explicit recovery before admission | `admission_state=absent` |
| Explicit recovery after native commit | Original stable IDs and the observed status |

The relay's opt-in Codex parser checks the provider, session, canonical ID and
all three deterministic IDs. It accepts only known Codex statuses. Legacy Codex
queued ACK and API queued ACK retain their existing contracts. A loop timeout is
reported as uncertain and the relay sends a single request per invocation.

The trusted local `coordinator.recover(api_session=..., canonical_message_id=...)`
method reads the native job and checks its receipt identity and digest format.
Recovery uses durable native history even when relay input is unavailable.
It leaves leases, current state and worker execution untouched and performs no
Codex RPC. A missing native database returns an unavailable error without
creating the file. Admission and recovery introduce no native table or migration.

## Scope of the proof

Exactly-once applies to native admission for one already existing
`canonical_message_id`. Browser retry of `/app/send` can create another
canonical message. Canonical relay message creation and native enqueue remain
separate SQLite transactions. Successful native admission demonstrates queued
work or historical acceptance. Worker execution, model consumption, dispatch,
callback completion and startup recovery have separate boundaries.

All fixed capability flags, including `upstream_idempotency_supported`, remain
`False`. Production stays on hold. GM-00C and GM-01B retain independent gates.

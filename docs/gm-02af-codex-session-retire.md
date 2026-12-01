# GM-02AF Codex native retirement

The functional parent is #313 at `1a0f542b890ce2e223c5e8696fc87bee71ab603b`.

AF records Codex session retirement in the native SQLite database. Prepare
checks the current session and blockers and writes a sealed receipt. Execute
updates the active session and commits that receipt in one SQLite transaction.
Retirement records an eligibility change in `codex_sessions`.

## Enablement and transport

Use `CodexRetireCoordinator(path, identity_key, integration)` with the current
canary integration, its existing native store, and an explicitly supplied
stable server-owned key. Install it at setup with
`session_lifecycle_http_codex_retire.install_coordinator(integration, coordinator)`.
The installation binds the HTTP routes and internal callers to the same controller.
The default runtime has no installed coordinator.

Independently install `NativeRetireIngressFence(enabled=True)` with
`install_fence(app, fence)` on the outer relay and the loop web application to
require the retirement candidate for legacy HTTP writes. Candidate requests
require an installed coordinator and use their own protocol and derived loop
credential. The legacy loopback retirement URL identifies the canary admin
origin when the coordinator is installed and the fence permits legacy writes.
Candidate calls bind the precise outer origin to the ID and receipt. A direct
authenticated loop candidate defaults to the admin origin.

All candidate phases require a zero-byte body and
`X-GM02-Protocol: private-codex-session-retire-v1`. Outer routes require a single
Bearer authorization header. The outer route sets the origin and forwards the
derived loop credential via HTTP to the configured IPv4 loopback URL.

| Phase | Method and additional headers | Result |
| --- | --- | --- |
| basis | GET with `X-GM02-Phase: basis` | Active Codex session state SHA |
| prepare | POST with `X-GM02-Phase: prepare`, `Idempotency-Key`, `X-GM02-Created-At`, and `X-GM02-Retire-State-SHA` | Prepared evidence or the original committed result |
| execute | POST with `X-GM02-Phase: execute` and the original `Idempotency-Key` | Committed retirement or `absent` |
| recover | POST with `X-GM02-Phase: recover` and the original `Idempotency-Key` | Original committed retirement or `absent` |

Outer routes are `/app/sessions/{session_id}/retire` and
`/provider/canary/{session_id}/retire`. The loop route is
`/loop/provider/canary/{session_id}/retire`. The candidate response to a lost
loop connection is `uncertain_upstream`. The caller can explicitly recover
using the original route and request ID.

## Storage and crash boundaries

The state hash binds the complete native session row, a stable ordered summary
of nonterminal jobs, and pending compaction. The basis uses SQLite URI
`mode=ro` with `query_only`. First prepare creates the exact AF receipt table
and inserts its row in a transaction after eligibility checks. The schema version
and AE model table definition stay fixed.

Execute uses the prepared UTC timestamp for `retired_at` and `updated_at`.
The native transaction rechecks the prepared seal, source state and blockers,
and verifies the written target state before sealing the committed receipt.
Native generation enqueue and compaction reservation serialize against that
transaction and require an active session. Legacy retirement returns an already
retired row with its existing timestamps.

| Interruption | Durable result on restart |
| --- | --- |
| Before the retirement transaction commits | Active source row and prepared receipt. Recover returns `absent`. |
| After the session update and before SQLite COMMIT | SQLite rolls back the session update and retains the prepared receipt. |
| After COMMIT and before the response | Explicit recover returns the original retirement with its fixed timestamp. |
| After subsequent Web deletion or group cleanup | The committed native receipt remains historical evidence. |

## Production writer inventory

| Caller | AF-enabled authority |
| --- | --- |
| Session retire | The authenticated public origin uses the installed coordinator. |
| Canary admin retire and the direct loop route | The admin origin uses the same coordinator. |
| Version-group retire | The version route injects its coordinator callback. Each member ID is keyed by its origin, group root, member ID, and native creation time. The receipt binds the full source hash. A retry preserves earlier retirements and validates blockers. A member already retired through a public request can proceed without a group receipt. |
| Creation publication compensation | The integration passes the exact pinned native state to the coordinator. A keyed internal ID binds that state and session. One native transaction retires the session and writes the committed compensation receipt. The caller receives the original publication error on failure. |

Group retirement precedes the existing relay deletion, and their transactions
remain separate. Single-session hard delete requires prior native retirement
and no active jobs. Eligibility checks use read-only native connections.
Creation retains the interruption window between native pin and entry to
publication-failure compensation. Retirement preserves native job history
and existing app-server thread state.

## Remaining native boundaries

- Generation admission writes a native job based on canonical relay input.
  The worker has separate claim and lease, thread/turn RPC, reconciliation,
  relay callback, and native completion boundaries.
- Native fork spans the app-server RPC, native target binding, relay history
  and context copy, and Web session publication.
- External cleanup and G3 have separate ownership.

`cross_store_atomic`, `production_supported`, `all_writers_integrated`,
`http_integrated`, `native_integrated`, `runtime_dispatch_supported`,
`real_g3_verified`, `automatic_switch_ready`, `runtime_consumption_verified`,
`external_cleanup_supported`, `g3_delete_supported`,
`version_creation_integrated`, `runtime_selection_confirmed`,
`automatic_recovery_supported`, and `upstream_idempotency_supported` are
`False`. Production stays on hold. GM-00C and GM-01B retain independent gates.

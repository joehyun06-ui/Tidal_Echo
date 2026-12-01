# GM-02AE · Codex session model selection

AE covers the Codex next-message model and reasoning effort at
`/app/sessions/{session_id}/model` and its loop counterpart. The selected model
and its receipt commit together in the native SQLite store. The native session
row remains the authority for the next message. Runtime selection and consumption
remain unverified.

## Candidate and fence

Install a `CodexSessionModelFixture` with
`session_lifecycle_http_codex_model.install(loop_app, fixture)`. The fixture
takes the existing runtime and session integration, the runtime's native
database path, a stable server-owned HMAC key, and the trusted principal and
authorization context. Keep those inputs stable across restarts. The receipt
seal binds them to the database path. Existing installations start without
this fixture.

Use protocol `private-codex-session-model-v1` in `X-GM02-Protocol` and the phase
in `X-GM02-Phase`. The relay requires a single Bearer authorization value and
forwards a derived AE credential over HTTP on IPv4 loopback. The admitted caller
still needs the same installed fixture and resource scope to look up a receipt.

| Phase | Request | Result |
| --- | --- | --- |
| basis | GET with an empty body | Active Codex model, effort and state SHA |
| prepare | POST with `Idempotency-Key`, `X-GM02-Created-At`, `X-GM02-Model-State-SHA`, and JSON `model` with optional nullable `reasoning_effort` | Original request ID and prepared or committed state |
| execute | POST with the original `Idempotency-Key` and an empty body | Committed selection from the receipt, or `absent` for an unknown request |
| recover | POST with the original `Idempotency-Key` and an empty body | Original committed selection, or `absent` for a prepared or unknown request |

Model projection is read-only with or without the protocol. Both read paths
use SQLite URI `mode=ro` and `query_only`. A missing database stays missing.
The ordinary public projection retains the model, effort, session ID and
`effective: next_message`.

Set `NativeModelIngressFence(enabled=True)` explicitly with the native fence
installer on both applications to block the legacy model POST. Either
application can deny a legacy write independently. The fence is disabled by
default. A candidate without an installed fixture returns `unavailable`.
A loop connection failure returns `uncertain_upstream`. The caller can then
send an explicit recover request for the same request ID.

## Native transaction and restart boundary

The state SHA covers the complete native session row, including persona,
thread binding, and status. Prepare checks the exact basis and the existing
job and compaction gates. The auxiliary schema and prepared receipt are its
only durable effects. An identical prepare returns its original receipt
even after the session changes. Omitted and explicit-null effort have distinct
request identities and both request the catalog default.

Fresh execute calls `account/read` and `model/list` through the existing
activity gate. In a native write transaction it verifies the sealed receipt,
source state, provider, and busy gates again. The session gets the qualified
selection and the provided UTC creation time as its fixed `updated_at`. A
target byte-for-byte equivalent to the source state conflicts so that a
successful commit always advances the state fence. The target row SHA and
updated receipt seal commit with the session update.

| Process exit | Native evidence on restart | Explicit recover |
| --- | --- | --- |
| After qualification, before the native write | Original row and prepared receipt | `absent` |
| After the session UPDATE, before SQLite COMMIT | Original row and prepared receipt after SQLite rollback | `absent` |
| After SQLite COMMIT, before the response | Target row and sealed committed receipt | Original qualified selection |
| After a later selection commits | Later row and both committed receipts | Original result for the requested receipt |

Qualification after a pre-commit exit requires another explicit execute.
Historical lookup runs without qualification or a native write. The core
schema version remains 1. The optional native table has one exact accepted
definition. Unknown table shapes, seals, and receipt namespaces fail closed.

## Writer inventory

| Surface | Current authority and writer | Remaining work |
| --- | --- | --- |
| Model and reasoning selection | Native `codex_sessions` and AE receipt | Verify consumption separately |
| Session retirement and native session deletion | Canary integration and controller, native `retire_session`. Delete also coordinates separate Web session and cleanup state | Audit retirement receipts and delete ownership |
| Session creation, thread binding, job enqueue and claim | Canary controller, native store and generation worker | Establish boundaries for claims and process dispatch |
| Thread and turn start, callback and startup reconciliation | Generation worker, native job state, app-server RPC and canonical relay callbacks | Verify restart reconciliation and callback ownership |
| Native fork and version creation | `web_codex_fork`, app-server thread fork, native target pin, relay-side copied context/messages and Web session publication | Audit each cross-store publication and uncertain RPC boundary |
| Direct Python and SQLite writers | Existing native and relay code | Inventory and close ingress separately |

`cross_store_atomic`, `production_supported`, `all_writers_integrated`,
`http_integrated`, `native_integrated`, `runtime_dispatch_supported`,
`real_g3_verified`, `automatic_switch_ready`, `runtime_consumption_verified`,
`external_cleanup_supported`, `g3_delete_supported`,
`version_creation_integrated`, `runtime_selection_confirmed`,
`automatic_recovery_supported`, and `upstream_idempotency_supported` all remain
`False`. Production remains on hold. GM-00C and GM-01B retain independent gates.

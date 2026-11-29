# GM-02D · Explicit command bindings and authorized recovery

Feature parent is [PR #257](https://github.com/joehyun06-ui/Tidal_Echo/pull/257)
at `6d3d85b26f86da6d91ea72c5c68cd9b09921863c`. The
[writer inventory](gm-02d-writer-inventory.json) uses the Git blobs from
that exact tree. Static search does not prove coverage of all writers.

| Explicit function binding | Accepted mutation | Gate order |
|---|---|---|
| `examples.api_loop.update_config` | `history_n` on the existing unwrapped API config, including legacy no-op input | Common gate → intent SQLite |
| `WebSessionProviderAuthority.patch_session` | Existing session `title`, `pinned`, `active` under its immutable provider | Common gate → intent SQLite |
| Canary `install_legacy_globals` patch wrapper | Same existing-session metadata, with a distinct command action and read-only native historical pin evidence | Existing instance RLock → common gate → SQLite |

Only explicit command plus enabled fixture dependencies select this path.
The default branch still takes its old writer and validation path. The
candidate reuses history coercion, business validators and session patch
logic against the locked fixture. It computes the fresh business response
from the same snapshot. Canary admission, API route/credential mutation,
bulk save, creation, continuation publication, fork, delete, provider
migration and rollback retain their existing non-participating paths.
The candidate wires no HTTP identity or startup behavior.

## Command and authentication

A command is frozen and versioned. Its digest binds request ID, action,
stable non-credential principal, authorization context, target and
provider, exact canonical parameter bytes via their input digest,
expected config generation and file identity, optional lifecycle/canonical
observations, validation policy, and fallback identity. For API history
the fallback identity binds the default history value and full
environment route snapshot using a fixture HMAC key. Neither route secrets
nor that key enter the journal. A scope or parameter mismatch cannot call a
different transform. The journal contains IDs, generation/snapshot
evidence and digests. It never serializes the command parameters, the
principal, or the full config. The normal config and stage remain private.

The callable is an independently supplied, trusted fixture authorization
adapter. It must authenticate its own actor and return a decision for the
exact command digest, principal, action, target/provider and authorization
context based on current policy. The command is an assertion to verify.
Default calls supply no guard. Before the gate the binding checks the
decision before any config, stage or journal IO. Once under the gate it
rechecks before authority reads and again after matching the journal
request. The guarded publication path checks again at the rename and
finalization boundaries. A gate holder or a bearer of a historical receipt
does not thereby have authority. This boundary assumes a trusted local
process, fixture guard, directory and journal; it is not a defense against
arbitrary same-UID Python or filesystem access.

Canary checks for reverse acquisition before entering its RLock. The RLock
only serializes its local instance. Independent writers serialize through the
common file gate. SQLite does not hold a write transaction while the
guard, business transform or native read-only lookup executes. No provider,
model, dispatch or runtime operation is performed.

## Recovery and failure

A bound request journals the command digest alongside the legacy intent
identity. Old GM-02C requests retain their encoding. The unguarded primitive
cannot recover a bound request by omitting authorization or stripping the
digest. The same ID under a new authenticated subject, action, parameter
set, target, authority expectation or policy mismatches the stored
identity. A still-authorized same request may resume a sealed stage or
finalize a provably published stage. Fresh success returns the legacy
business value; restart, replay and recovery return a receipt rather than
reconstructing historical JSON.

Before writing stage bytes, the bound variant records the private
reserved inode and the expected output digest. After a crash following
stage fsync but before attestation, recovery may re-attest that same
inode with complete matching bytes and then publish, without ever
rerunning the transform. Missing, incomplete, changed or unrelated stages
cannot be published. Authorization is checked again while the staged
request remains locked. Withdrawal before publish leaves the live file
unchanged. Withdrawal after a completed rename prevents finalization
until the exact original command is again authorized. Nothing rolls back
or repeats an already proven rename. Config publication and journal
finalization remain distinct.

Legacy callers can bypass the gate. A detected replacement is rejected or
requires reconciliation. The last observation and an independent writer
can still race. No external auth revocation, native pin change or JSON
publication is made atomic with a separate store.

## Runtime evidence and verification

The existing GM-02C read-only adapter remains unchanged. API local task
terminal status, `upstream_unknown` and optional continuation are local
evidence. Native thread/turn, `dispatch_uncertain`, job and compaction
records remain partial. Provider completion, logical window consumption,
consumed message/source cursors, context epoch and safe switching remain
unproved. The fixture gate continues to reject switching from this evidence.

Differential tests compare business JSON, responses, errors, saves, provider
metadata and fallback under API local/Render validation and under both
session metadata entrypoints. Independent process and fault tests cover
same-generation races, late revocation, reserved/sealed stages, published
recovery, stable request identity, lock order and the legacy bypass.

`cross_store_atomic = False`, `production_supported = False`,
`all_writers_integrated = False`, `http_integrated = False`,
`runtime_dispatch_supported = False`, `real_g3_verified = False`,
`automatic_switch_ready = False`, `runtime_consumption_verified = False`.

GM-00C and GM-01B remain independent production gates. Production HOLD remains.

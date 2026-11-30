# GM-02G · Fresh API session config publication

The default-disabled candidate appends one empty API session row to an explicitly
installed GM-02C config fixture. It uses the existing command, common gate,
private stage and journal. The only persisted change in the config besides the
append is an optional raw `active_session` update. The candidate establishes no
runtime session and creates no canonical messages, versions or continuations.

## Contract

1. Obtain an authorized full GM-02F snapshot through the API, Web authority
   or Canary snapshot reader. Before calling the candidate, the caller fixes
   an `ApiSessionCreationAllocation` with a request ID, principal, auth context,
   target ID, normalized title, explicit UTC ISO timestamp, activate boolean,
   `snapshot.authority`, `snapshot.digest` and `snapshot.seal`. It uses version
   1 and policy `session-create-api-v1`. The fixed row contains exactly `id`,
   `title`, `created_at`, `provider: api`, `since_id: 0` and `pinned: false`.
   The candidate never allocates or substitutes an ID or a timestamp.
2. Supply a trusted `creation_guard` and explicit private canonical relay
   path to `prepare_api_session_creation`. It authorizes the requested
   scope and observes current fixture metadata and namespaces read-only.
   The returned `ConfigMutationCommand` binds `session.create.api.v1`, the
   exact fixed row, activate, request and principal/context, snapshot
   generation, config identity, metadata digest, sealed snapshot and namespace
   evidence. The command binds sensitive context through digests.
3. Pass an explicit `creation=ApiSessionCreation(...)` with allocation,
   snapshot, command, bindings, guard and path. For create calls pass
   `title` and `activate` matching the allocation. Any supplied session ID
   must match. `publish_row` takes the exact fixed row and activate flag.
   Incomplete candidate dependencies fail closed. Calls without a candidate
   retain legacy allocation, result type and publication.
4. Scoped authorization requires collection `create`, `list`, `read` for
   every snapshot row, target `write`, and `active` for the target and previous
   stored row when applicable. It runs before IO, under the gate, at
   reservation, publication and finalization, and during replay/recovery.
   The standard GM-02D guard separately authorizes the exact command digest.
   A historical receipt or possession of an allocation cannot grant access.
5. The candidate revalidates the exact file identity and generation, sealed
   metadata and ordered sessions, tombstones, provider evidence and raw active
   under the gate. A live row, tombstone or stale raw active reference to the
   target blocks reuse. Append to the current raw rows, preserving the previous
   rows and their extensions and all unrelated config values. When activate
   is false, retain the raw active field's presence and value including null
   or absence. JSON serialization can change.
6. Save a receipt for the fixed request and generation. Replay or recovery
   uses the original allocation, snapshot and command, including the original
   namespace evidence. Supply `recover=True` on the candidate to resolve
   an existing intent. An attested stage can resume without rerunning the
   append. A publication already made can finalize once its evidence and
   current authorization verify. An intent without a stage is rejected by
   the existing journal. Committed history never writes again, including
   after later title, pinned or active changes. Reusing a request ID with
   different command data is rejected.

## Explicit entry points

| Entry point | Snapshot scope |
| --- | --- |
| `examples.api_loop.create_session` | `api-sessions` |
| `WebSessionProviderAuthority.create_api_session` | `web-sessions` |
| `WebSessionProviderAuthority.publish_row` | `web-sessions` |
| Canary's installed synchronous `create_session` wrapper | `canary-sessions` |
| `CodexCanaryLoopIntegration.create_web_session(provider="api")` | `canary-sessions` |

The canonical path must match an entry point's relay path when configured.
Canary uses its configured native store for read-only metadata evidence.
Web authority with a historical resolver requires an explicit native store
path. Where a native store is configured its provider evidence is rechecked,
including absence of a pin for the target. The legacy resolver is outside
the candidate path. Canary's lock order is its process-local session lock,
then the common gate, then coordination SQLite. Reverse acquisition fails
before taking the session lock. An explicit Codex candidate is rejected
before native pin or runtime control can run.

## Namespace observations

The canonical DB must exist and have an ordinary `messages` table with
text metadata. The reader opens an SQLite `mode=ro`, `query_only`
transaction and performs no schema setup, repair, dequeue or backfill.
Missing WAL sidecars make observation unavailable. Files must be private.
Malformed JSON, duplicate keys, inconsistent alias fields, ambiguous
session references, incompatible inspected columns and exceeded work limits
fail closed.

| Location in the canonical DB | Session references |
| --- | --- |
| Messages | Strict `meta` and session aliases, root, version and branch origin |
| Versions and selection | Version, root and parent IDs |
| Context | Web session context, budget observations and companion context snapshots |
| Forks | API and Codex fork target receipts |
| Generation | API web generations and closed markers, channel conversations and jobs, Kelivo clients and requests |
| Lifecycle | State and receipt conversations, stored authority bindings and fence snapshots |

These optional tables are checked if present. Absence is recorded as
not applicable to the observed fixture, and a namespace appearing later
invalidates the observation. The target-bound digest includes the exact
DB path, file inode/device and schema of the inspected namespaces, including
absence. Queries check fresh absence at command preparation, under the
gate before reservation and publication, and before finalization.
Known references are bounded by scan limits and SQLite work limits.
Unrelated writes can proceed. Independent native, usage-ledger and unknown
stores are outside the scope of this canonical absence check. An observed
absence is not a global ID reservation.

## Publication gap

An unintegrated JSON writer can replace the config despite the common gate.
The fixture also demonstrates a separate gap. The legacy API ingress store
can read the new ID immediately after JSON publication and commit a message
and queued generation in the canonical fixture before the journal finalizes.
The final freshness check detects the observed collision, marks the intent
`reconcile_required` and leaves the published config and canonical rows
intact for reconciliation. The gate does not prevent those side effects or
cover changes after the last read. It does not make the stores atomic.

The receipt establishes config metadata publication at a recorded generation.
It provides no evidence of a provider, model or window having started or
consumed input. No HTTP integration, native creation, fork or runtime
dispatch is added.

```text
cross_store_atomic = False
production_supported = False
all_writers_integrated = False
http_integrated = False
native_integrated = False
runtime_dispatch_supported = False
real_g3_verified = False
automatic_switch_ready = False
runtime_consumption_verified = False
```

GM-00C and GM-01B remain independent production gates. Production HOLD
is unchanged.

# GM-02F · Session metadata snapshots and bulk save CAS

The candidate is disabled by default. It uses an explicitly installed private
POSIX GM-02C fixture, an enabled GM-02D command binding and independently
supplied authorization guards. The existing `save_sessions(rows, active)` calls
keep their original behavior, including the legacy ability to replace the list.

| Save entry point | Candidate scope | Snapshot entry point |
| --- | --- | --- |
| `examples.api_loop.save_sessions` | `api-sessions` | `examples.api_loop.read_session_metadata_snapshot` |
| `WebSessionProviderAuthority.save_sessions` | `web-sessions` | `authority.read_session_metadata_snapshot` |
| `CodexCanaryLoopIntegration.install_legacy_globals` save wrapper | `canary-sessions` | `integration.read_session_metadata_snapshot` |

## Snapshot

A trusted fixture explicitly supplies `bindings`, `metadata_guard`, `principal`
and `auth_context`. The guard receives a `SessionMetadataAccess` with the scope,
principal, auth context, permission, and any relevant session and provider.
List authorization runs before IO and again under the gate. Every row needs
read authorization. List and row authorizations are rechecked before return.
A denial rejects the whole request.

The gate protects the JSON observation and an installed journal read
transaction with SQLite `mode=ro` and `query_only`. Missing, dirty or unresolved
authority is unavailable. Snapshot reads do not reserve intents, update
generation, create databases, backfill rows or open runtime connections.
Where native evidence is configured the candidate reads `codex_sessions` from
an existing SQLite store. Canary uses its controller's store path. A Web
authority configured with a historical resolver needs the corresponding
read-only store path from the caller. The legacy resolver is outside this
path. A row without explicit provider needs positive native Codex evidence.
Invalid, conflicting or unavailable evidence cannot supply a provider.

The sealed versioned snapshot contains the journal generation and file
identity, keyed metadata and immutable digests, scope/principal/context and
ordered rows of `id`, `title`, `pinned` and provider identity. Raw stored active
has separate presence and value. Missing, null and stale stored IDs remain
distinct. Derived active is a display value, and the CAS binds only the stored
active field. Snapshot output excludes routes, URLs, credentials, native
details, message bodies and raw extensions. The original config reader limits
JSON to 1 MiB. The snapshot bounds session and tombstone lists to 512 each,
and existing GM-02D commands constrain canonical parameters to 32 KiB.

## Save and recovery

1. Supply all original session IDs in exact order. Each row can include a
   new `title` and/or `pinned`. Use an existing ID as `active` to select it or
   pass `None` to preserve the stored field including its presence.
2. Use `metadata_save_parameters(snapshot, rows, active)` as the body of
   `ConfigMutationCommand.create`. Bind action `session.metadata.save.v1`,
   target to the snapshot scope, config command provider to `api`, policy
   to `session-metadata-v1`, expected authority to `snapshot.authority` and
   fallback digest to `bindings.context_digest(None)`. The command provider
   names the config authority. Per-session checks use observed providers.
   Pass the original snapshot, exact scoped command, rows, active and
   guards to the same save entry point.
3. The common command guard authorizes before IO and at locked boundaries.
   The metadata guard under the gate checks list/read for every row, title
   and pinned independently for each supplied change, and active selection
   on the new ID and the previous stored ID when it names a current row.
4. Before stage and before publish, require exact generation and file
   identity, metadata digest, ordered IDs, immutable raw fields, tombstones
   and observed native provider evidence. Merge the permitted fields into
   freshly read raw rows. Raw values outside the command's scope survive
   including unknown nested extensions. JSON serialization can change.
5. The writer attests the stage, atomically replaces the config file, and
   checks the published file and immutable evidence before sealing the
   receipt and advancing generation in the journal. Historical receipts
   concern their recorded generation. Journal and receipt omit raw titles,
   credentials and config.
6. On interruption retry the original authorized operation with
   `recover=True`, the same scope, sealed snapshot, parameters and exact
   command. Recovery checks current authorization and can finish an attested
   stage or finalize an observed publication. It does not rerun the merge.
   An already committed operation returns its original generation. If access
   or evidence is lost after publication, the unresolved intent blocks new
   snapshots and the file stays as observed for reconciliation.

Lock order is Canary's process-local session lock → common cross-process
config gate → coordination SQLite. Native evidence is read-only and bounded.
Standalone API and Web authority calls start at the common gate. Reverse
entry fails before taking Canary's lock. Guards are trusted local fixture
callbacks. No application, provider or model dispatch occurs in these paths.

## Limits

Participating writers advance generation even if the metadata digest returns
to its original value. A stale generation or digest blocks new saves.
Unintegrated writers can change JSON while the gate is held. File and native
evidence observations can detect drift at their boundaries. Native evidence,
JSON and SQLite have no shared atomic fence. The receipt attests metadata
only. It contains no proof of current runtime session, window, context
epoch, consumed cursor, provider completion or handoff.

```text
cross_store_atomic = False
production_supported = False
all_writers_integrated = False
http_integrated = False
runtime_dispatch_supported = False
real_g3_verified = False
automatic_switch_ready = False
runtime_consumption_verified = False
```

GM-00C and GM-01B remain independent production gates. Production HOLD
is unchanged.

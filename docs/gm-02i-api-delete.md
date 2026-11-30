# GM-02I · Plain API canonical cleanup

This default-disabled non-production candidate supports an existing ordinary
API session through the explicit `deletion=ApiDeletion(...)` argument to
`delete_conversation`. Legacy calls and the HTTP route keep their existing
behavior. The candidate requires a GM-02H-style authority and canonical
journal binding. The normalized relay path must match the configured relay
and the coordinator's SQLite main database, verified by `PRAGMA database_list`
and the fixture binding marker. The marker is an observed file-identity
check, without a guarantee against independent path replacement races.

## Preparation and transaction

1. Obtain an authorized GM-02F Web metadata snapshot. Freeze an
   `ApiSessionDeletionRequest` with the request/target/principal/context, UTC
   time, generation and digest, expected target row and optional `next_active`.
   The candidate removes only an explicit API row. At least one valid API
   row must remain. Pass an existing, authorized API successor when the
   **exact raw stored** active ID is the target. For other targets omit
   `next_active`; the raw value and presence are preserved, including null,
   missing and stale values. The candidate never creates a replacement.
2. `prepare_api_deletion` observes config and canonical contents read-only in
   the explicit fixture. The snapshot contains only bounded metadata, exact
   selected IDs and digests of raw target evidence, canonical content,
   shared references, jobs, context, fork state and relevant schema. The
   snapshot supplies no message body, credential, route secret or settings
   payload. It cannot authorize a mutation. The exact command binds these
   observations and the fixed tombstone.
3. Inside `BEGIN IMMEDIATE`, the coordinator checks the original authorization,
   config generation and identity, canonical plan, and supported dependency
   boundary. Only terminal API jobs with an observed end and
   `upstream_unknown=0` are removed. Queued, running, stopping, unknown or
   ambiguous jobs reject. It does not cancel or settle a job.
4. One commit writes the `api_web_closed_sessions` marker, cleans owned
   messages, jobs and Web context/observations, and records a signed
   `gm02i_deletions` proof plus the coordinator's pending JSON intent.
   The proof binds the request, command, principal digest, original
   generation, timestamp, closed marker, and counts and digests of
   deleted/redacted IDs and cleaned context. Failures roll back all effects.
   A matching legacy plain branch receipt may be removed when its copied
   origins establish the original `branch` fingerprint. Incoming fork
   links, incompatible receipts and GM-02H receipts are excluded.

## References and supported cleanup

The planner enumerates SQLite's declared foreign keys using
`PRAGMA foreign_key_list`. It resolves the parent table case-insensitively,
checks the actual integer message primary key, and accepts a one-column
reference to explicit `id` or the implicit primary key. Referenced parents
are kept as ID/timestamp/direction plus `kind=deleted`; text is empty and
metadata carries only the deletion sentinel. Structural child rows and
known Memory evidence rows remain unchanged. Only IDs with no declared
child references are physically removed. Foreign keys stay enabled, and
SQLite's integrity check and retained evidence are verified before commit
and again during pending recovery. In the cascade fixture no retained
child rows, including rows belonging to the surviving session, were removed.

Unknown payload-bearing child rows, unsupported FK shapes or actions,
unreviewed cleanup triggers and incoming dependencies on cleanup-owned
ancillary tables fail closed. Known non-FK version/message relationships,
lifecycle/fence references, MCP, channel, native, continuation and local
usage-ledger relationships are outside the plan. Any attachment evidence
requiring external cleanup is also excluded. `upload_dir`, `codex_store`
and `usage_ledger` must all be absent. The candidate declines authorities
that require an independent native historical resolver. Checks apply to
known relationships in the bound fixture.

## Publication, authorization and replay

After the canonical commit, the authorized request may stage and publish
a JSON update removing the target row, adding the fixed tombstone and
changing active only as specified. Unrelated raw rows and extension
fields are preserved. Read and cleanup scopes are checked on preparation,
inside the transaction and at publication/finalization. Authorization
withdrawal after canonical commit cannot restore removed canonical content.
While publication is pending, the config can retain the old session row.

Use the original command with `recover=True`. Recovery authenticates the
canonical proof and verifies cleanup, the closed marker and retained
children without repeating purge or redaction. It resumes publication
on the original config identity. Independent config or canonical drift
requires reconciliation. Already-committed replay returns a historical
receipt without claiming current global deletion. A tombstone without the
exact candidate proof cannot produce a candidate success receipt.

The real API Store rejects new target input as soon as the marker commits,
before the JSON tombstone is visible. A direct fixture database writer can
still add rows before publication or between JSON replacement and
finalization. Observed drift returns `reconcile_required` and preserves
those rows for review. This marker is a participating-store check.

## Acceptance boundary

The result establishes canonical logical content cleanup in the supported
fixture, plus the marker and recoverable config publication. SQLite
freelist, WAL history, filesystem remnants, backups, caches, uploaded
attachments, native databases, usage ledgers, G3 and external logs are
outside the proof. Derived Memory evidence may persist. No external
cleanup or secure erase is provided.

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
external_cleanup_supported = False
g3_delete_supported = False
```

GM-00C and GM-01B remain independent production gates. Production HOLD is
unchanged.

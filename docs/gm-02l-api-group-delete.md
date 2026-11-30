# GM-02L unified API version-group deletion

GM-02L is a default-off candidate for an explicitly authorized fixture call.
The caller supplies the fixed request, bound canonical database, session
RLock, coordinator and trusted authorization callbacks. Existing callers of
`web_message_versions.delete_versions` retain their legacy path.

## Snapshot and plan

`prepare_api_group_deletion` performs a read-only, query-only preflight under the
session RLock and common gate. The snapshot seals the ordered config row
identities and digests, raw active state, existing tombstones, complete published
API group, edge graph, stored selection and exact content/reference plan.
It contains bounded IDs, counts and digests without message text or config secrets.

The group includes its logical root and all nested alternatives. Incomplete
graphs, unsupported providers, unsettled or uncertain jobs, prior group closed
markers and unsupported cleanup references block preparation. The fixture lane
rejects unreviewed table shapes even when empty, with an exception for verified
payload-free structural foreign keys. It retains and redacts a message parent
when an allowed reference still needs the row. Attachments and native, ledger,
external and G3 cleanup requests remain outside this lane. Existing independent
branches with verifiable provenance keep their config, messages and context.

At least one external visible API session must survive. An active group member
requires a fixed authorized visible API fallback. An active value outside the
group retains its original value and presence. No replacement session is
created.

## Canonical transaction and publication

Under the common gate and a single SQLite write transaction, the candidate
reauthorizes and rechecks the full sealed snapshot. It writes every group
closed marker, deletes or redacts all planned content, removes supported
context, observations, terminal job rows and verified internal creation
fingerprints, removes graph and selection, and commits one deletion proof and
one pending publication intent. A partial effect rolls back as a unit. Foreign
keys are enabled during the effect and checked before commit.

Once canonical cleanup commits, the real API Store refuses new acceptance for
each closed member. The coordinator verifies the aggregate effect, then removes
the whole group and appends its fixed tombstones with one config rename. A
restart, authorization revocation or filesystem error can leave the effect
committed with publication pending. Recovery requires the exact original
request, snapshot and command. It verifies the fixed group from the proof
without rediscovering the deleted graph or re-running the purge. Unexpected
messages, auxiliary references, graph, selection, marker or redaction drift
require reconciliation and leave the newly observed data intact.

After finalization, replay returns historical evidence with committed cleanup
and publication states and message counts. It makes no assertion about data
written after commit.

## Visibility and bounds

Between canonical commit and config publication, config readers can still see
old sessions while the graph is absent. Legacy readers can temporarily treat
those rows as standalone. API closed markers block normal Store acceptance.
Unintegrated SQL writers can bypass them.

This transaction covers logical canonical cleanup. The receipt excludes WAL,
freelist, backups, caches, copied independent branch history, uploads, external
logs, ledger, native stores and G3. All prior boundary flags remain false.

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
version_creation_integrated = False
runtime_selection_confirmed = False
```

GM-00C and GM-01B remain independently gated. Production HOLD remains in force.

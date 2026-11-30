# GM-02H · Recoverable ordinary API branch

This default-disabled fixture path handles only an explicit `mode="branch"`
for an ordinary, visible API source. The HTTP route, legacy branch, edit and
regenerate behavior, version writer, Codex fork and runtime are unchanged.

## Installation and preparation

1. Create a private, existing canonical relay SQLite fixture and JSON authority
   in the common gate's private directory. Explicitly construct
   `ConfigWriter(gate, config, canonical_path=relay_db)` and install it. The
   explicit installation binds this gate to the canonical journal with a
   private path and device/inode marker, and installs the existing GM-02C
   head and intent tables in the canonical database. A sidecar journal and
   canonical journal cannot share a gate. No existing deployment is migrated.
2. Use the GM-02F Web authority snapshot to fix the principal, auth context,
   config identity, generation, metadata digest and ordered rows. Construct
   an immutable `ApiBranchAllocation` with its source, boundary and fixed
   target `ApiSessionCreationAllocation`. The target has a caller-fixed
   request ID, ID, normalized title and UTC timestamp. To match the legacy
   title, truncate the parent title to fit and add ` · 分支` when allocating.
   The target row is API, `since_id=0`, `pinned=false` and inactive.
3. Call `prepare_api_branch` with the allocation, GM-02F snapshot, bindings,
   guard and canonical path. If using independent native history, pass the
   same read-only store used in the metadata observation. The read-only
   transaction observes the source prefix and settings and the target's
   known namespaces. It creates neither tables nor pending state and stores
   no copied message bodies in the returned snapshot. The signed snapshot
   commits to ordered source message IDs, exact history and copied payload
   digests, count and byte bound, context digest and namespace evidence.
4. Pass the prepared snapshot and exact command in `branch=ApiBranch(...)`
   to `fork_conversation`. The command binds `session.branch.api.v1`,
   the original allocation and snapshot, source, boundary, mode and exact
   target row. The request body must match the original request ID, message
   ID and mode. The normalized relay path must match the explicit binding
   and the Web authority's configured relay path, when present. The writer
   checks SQLite's actual main path and checks the observed file identity
   against its marker. These checks do not guarantee inode-level protection
   from an independent replacement race.

Before any IO and at transaction, publication, recovery and finalization,
authorization rechecks the source and target scopes. The scoped guard requires
collection and source metadata read, source branch and copied history read,
context read/copy, and target create/write. GM-02D authorization separately
binds the exact command. The snapshot, allocation and receipts grant no
authority by themselves.

## Copy and recovery

- Under the common gate the coordinator owns a canonical `BEGIN IMMEDIATE`.
  It revalidates config identity and generation, source metadata and history,
  source settings, and target absence using the same SQLite connection.
  The prefix must end at the requested source message. Later source messages
  beyond that boundary can arrive before the transaction. Changed or deleted
  prefix rows, changed settings, a version/parent/root edge or selection
  relationship reject the request. Internal version metadata is rejected.
- The fixed operation inserts one fork proof, the target context at revision
  1, and copies the bounded `user`, `voice` and `reply` prefix. It preserves
  timestamp, direction, kind, text and supported existing attachment
  references, and adds branch-origin metadata. SQLite allocates target
  IDs. Context uses existing normalization, and an absent source settings
  row copies defaults. Target context time is the frozen allocation time.
  Only the fork proof and required target context table can be created,
  and only within this transaction when they are absent.
- The coordinator accepts the fixed branch effect type and checks its bound
  command. Callers cannot provide an arbitrary effect callback. The effect
  can insert into the three named canonical tables. Its SQLite authorizer
  denies transaction control, arbitrary writes, SQL functions and trigger
  side effects. A transaction or SQL failure rolls back the copy, fork proof
  and pending publication entry together.
- The same commit inserts a canonical `gm02c_intent` entry and signed
  `gm02h_forks` proof. The proof binds request, source and target, mode,
  boundary, command and principal, fixed allocation and source and copy
  digests. It includes hashes of the allocated target message IDs and exact
  target context. It records `canonical_committed` only.
- Publication verifies that proof and the target copy and known namespace
  observations, then appends just the frozen row to the current raw config
  under the original identity. Stored active retains its exact presence and value,
  including absence and null. Existing JSON values remain intact, though
  serialization may change. The existing stage records and identity checks
  govern replacement. Finalization rechecks the copied state and updates
  the journal in one canonical SQLite transaction.
- After a process exit before the canonical commit, an authorized fresh
  attempt can start again if its original observations are still valid.
  An explicit recovery lookup alone returns `absent`. After the canonical
  commit, reuse the original envelope with `recover=True`. Recovery reads
  the target proof and copy, not the source history or settings for copying.
  Later source messages and settings need no reconstruction. If needed,
  build the config stage from the original allocation and exact authority
  only. A stage or publication already present uses the existing recovery
  check. Committed replay authenticates the historical proof and returns
  its generation without requiring current target contents to match history.
- A transient filesystem publish failure leaves a pending copy for the
  original authorized request. Revocation denies publication and can be
  retried only with current authorization. Target corruption, unknown stage
  or incompatible authority moves to `reconcile_required`. No automatic
  compensation removes an already committed copy. Other coordinated
  config writes in this fixture observe the pending journal and stop.

## Known visibility gaps

A separate canonical reader can see the committed target messages and
context before the config row exists. In the fixture the legacy API ingress
store also accepted a synthetic message and job when given that target ID
directly, both before config publication and after JSON replacement but
before finalization. Normal authority-based lookup had no target row in
the first window. The pending proof rejects the added rows and preserves
the database and published JSON for reconciliation. These observations
do not establish any legacy HTTP bypass, runtime behavior, or global
reservation. Unintegrated writers can still act outside the shared gate,
including after the last JSON observation.

The receipt establishes canonical copy history and tracks config publication.
Window creation, runtime consumption and handoff remain unverified.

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

GM-00C and GM-01B remain independent production gates. Production HOLD is
unchanged.

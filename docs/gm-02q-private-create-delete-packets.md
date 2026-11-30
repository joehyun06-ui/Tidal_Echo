# GM-02Q private packets for fresh API creation and plain API deletion

These two independent adapters are explicit, default-off fixture candidates.
They use GM-02M's immutable private packet store and call the existing operation
for their one action.

| Adapter | Packet contract | Fixed entry point |
| --- | --- | --- |
| `PrivateApiSessionCreate` | `api-session-create.v1` | `publish_api_session` |
| `PrivateApiSessionDelete` | `api-session-delete.v1` | `publish_api_deletion` |

## Prepare and execute

Prepare runs the real GM-02F web-session metadata snapshot and the G or I
preflight under the caller's session RLock. It writes only the private packet.
No target is reserved, no canonical intent is created, and no generation or
configuration changes. Target and authority drift still reach the original
operation's CAS and namespace checks on fresh execution.

- **Create.** The packet preserves the caller's session ID, title, UTC time and
  explicit `activate` value. It includes the full credential-free metadata
  snapshot, original authority, target namespace evidence and command evidence.
  The existing G activation rules and permissions apply.
- **Delete.** The packet preserves the exact target row, UTC time, explicit
  `next_active` or absence, original metadata and complete I cleanup plan.
  The plan includes the deleted and retained/redacted IDs, counts, and
  digests of schema, context, jobs, fork and reference evidence. Titles of
  normalized metadata rows are included for the existing seals. Message text,
  sensitive message metadata, context contents, attachment bytes, raw config
  and credentials are outside the packet format.

The packets bind principal and auth context with keyed digests in the access
scope. Execution supplies the current stable identities, reauthorizes M
access and then invokes G or I authorization. Dataclasses and canonical
command bytes are reconstructed from the packet and checked against its
original digest and seals. The M timestamp uses UTC Z spelling while the
operation preserves its exact original spelling. Each adapter only accepts
its own action and contract, with the existing M storage bounds.

Execution takes the expected target, original reference, current identity
and explicit recovery mode. The trusted fixture supplies the resources,
callbacks and RLock. It does not refresh metadata or regenerate a request.
Deletion requires all external cleanup dependencies to be absent. Neither
adapter adds packet discovery, background processing or HTTP wiring.

## Reopening

For both operations, a packet alone returns `absent` in recovery mode.
G can recover the original admitted stage or finalize an already-published
row. An unattested or absent stage still follows the coordinator's existing
rejection or reconciliation rules. G historical replay leaves later title
and active-session edits in place.

After I commits cleanup, explicit recovery checks the original deletion
proof and publishes the same tombstone and fallback. It does not plan or
apply cleanup again. Unexpected writes after cleanup are retained and
reported as `reconcile_required`. A historical receipt describes the original
operation and does not make any claim about current content. The existing
closed marker remains effective for the reviewed API store.

## Canonical fixture binding

Q requires a bound `ConfigWriter`, a matching explicit, absolute and resolved
relay DB, and the namespace from that writer's canonical DB, config and gate.
A configured authority relay path must match when present. Paths in a packet
serve only as equality evidence. The lock order remains session RLock, common
gate, then SQLite. M packet I/O stays outside the gate and SQLite transaction.

The actual G/I command connections go through the existing ConfigWriter
`_head()` and `_canonical_binding()` checks. Tests observe
`PRAGMA database_list` on successful writes and redirect the actual command
connection to a structurally equivalent SQLite clone. Both adapters fail
before changing either DB. I also checks the binding inside its canonical
effect transaction. The private binding-file mismatch test and the unbound
sidecar compatibility test exercise the existing formats and behavior without
changing ConfigWriter. These are private fixture checks with no hostile
replacement or anti-rollback guarantee.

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
automatic_recovery_supported = False
```

GM-00C and GM-01B remain independent production gates. Production HOLD remains
in force.

# GM-02P private packets for API branch and version selection

Both adapters are default-off fixture candidates. They compose GM-02M's
immutable packet store with one existing operation each.

| Adapter | Packet contract | Fixed entry point |
| --- | --- | --- |
| `PrivateApiFork` | `api-branch.v1` | `publish_api_branch` |
| `PrivateVersionSelection` | `api-version-selection.v1` | `select_api_version` |

## Prepare

The branch adapter takes the caller's fixed source, message boundary, target ID,
title, UTC creation time and request ID. Under the caller's session RLock it
uses the current authority's read-only GM-02F metadata snapshot and real GM-02H
preflight. It saves the complete normalized allocation, ordered metadata
snapshot, original message IDs, and the history, copy, context, namespace and
command evidence. The target stays an inactive plain API session. The packet
contains metadata titles required by the H seal, but no messages, copied
context contents, raw config or credentials.

The selection adapter takes a fixed request ID, logical root, requested version
and caller-supplied UTC packet creation time. It uses the real GM-02J snapshot,
preserving the entire group, edges, previous selection, authority, DB, schema and
canonical evidence. The J command and M access use the root as target. The
requested member is independently bound by the packet and checked at execution.
The packet contains no titles, message bodies, raw config or credentials.

The two contracts preserve the original seals and command evidence. The current
principal and authentication context are bound by keyed digests in the M access
scope. The trusted caller supplies those same current stable identities to
reconstruct the original dataclasses and exact canonical command bytes. A packet
reference authenticates the bytes for lookup. Both current M access authorization
and the operation's H or J authorization still apply.

Prepare changes only the private packet store. It creates neither a canonical
receipt nor a target, and it cannot change generation, messages or selection.
M's existing 256 KiB packet limit applies to both contracts. Oversize snapshots
fail without truncation.

## Execute and reopen

The caller explicitly passes the original reference, both expected scope IDs
and an execution mode. Execution reconstructs the original request and never
runs the adapter preflight again. Fresh execution uses the original CAS. A
prepared-only packet returns `absent` in recovery mode.

- **Branch.** If H already committed the copy but had yet to publish JSON, a
  new process can publish the same target row. H checks the target proof,
  copied rows and copied context. Later source messages are left out of the
  copy. Unexpected target ingress requires reconciliation and stays intact.
  Once published, historical replay leaves later target history intact.
- **Selection.** J commits selection, generation and receipt in one canonical
  SQLite transaction. Reopening after a lost response returns the historical
  receipt. Replay leaves a newer selection in place, and both initial no-op
  selection and its replay leave generation unchanged. J never publishes JSON.
  A stored selection provides no evidence of a runtime switch.

Both adapters require explicit, matching config and canonical paths on the
authority and the same coordinator resource namespace on the packet store.
Paths in packets serve as comparison evidence. The trusted fixture supplies
actual I/O resources, guards, the RLock and the recovery flag. The order remains
session RLock, common gate, then SQLite. Packet reads and writes use that same
RLock outside the common gate and SQLite transaction.

Packet storage and canonical effects are separate. A packet can exist with no
operation, a pending H publication or a committed operation. Losing the
packet or reference removes this recovery path. Neither adapter scans, dispatches
other operations, or starts recovery at launch.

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

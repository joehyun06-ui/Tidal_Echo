# GM-02R private packets for row publication and metadata drafts

Both adapters are explicit, default-off fixture candidates. They store immutable
requests in the private GM-02M packet store and call the existing web-session
authority methods.

| Adapter | Packet contract | Authority method | Existing command |
| --- | --- | --- | --- |
| `PrivateApiRowPublish` | `api-row-publish.v1` | `publish_row(..., creation=...)` | GM-02G fresh API creation |
| `PrivateSessionMetadataSave` | `session-metadata-save.v1` | `save_sessions(..., snapshot=..., command=...)` | GM-02F metadata save |

## Fixed row publication

The caller supplies the complete API row, a stable request ID and an explicit
activation choice. Allowed rows have exactly the existing G identity, title, UTC
creation time, `provider='api'`, `since_id=0` and `pinned=False`. Prepare uses the
current authorized metadata and G preflight to seal the allocation and target
namespace. It only writes the packet.

Execute validates the expected ID and reconstructs the exact G candidate.
It sends the stored row and activation to the real
`WebSessionProviderAuthority.publish_row` candidate branch. G's existing
freshness, authorization, recovery and historical replay rules apply. Reopening
can recover the same stage or finalize publication. Replay leaves subsequent
title, pin and active-session changes intact. Q's direct G entry point remains
a separate adapter and packet contract.

## Metadata draft and its original fence

The caller captures the generation and snapshot seal before editing. Prepare
requires that original `expected_generation` and `expected_snapshot_sha`, and
accepts an optional original metadata digest for an additional comparison.
It reads the real F snapshot and compares all supplied fence values before
constructing or writing a packet. A concurrent change that occurred before the
comparison rejects the draft without leaving a packet. The packet records the
original fence and never substitutes a newer basis.

The packet preserves the full normalized metadata snapshot, exact ordered
requested rows, optional active value and exact F command evidence.
`metadata_save_parameters` provides the canonical parameters. R reconstructs
those bytes and checks the original command digest. F's scope checks and merge
preserve raw immutable metadata, extensions, routes and any unrelated config.
An `active=None` request preserves the raw active key and value, including a
missing key. An explicit ID remains fixed in the packet.

A change after prepare makes fresh execution stale under F's original CAS.
Recovery does not read a fresh snapshot or rerun the merge. Historical replay
returns the original receipt and preserves later edits. A packet without a
command intent returns `absent` on explicit recovery for either adapter.

## Storage and authority boundaries

M authorization and the G or F command authorization are independent. The
packet binds current principal and authorization context with keyed digests
and carries no raw config, route secrets or credentials. The 256 KiB packet
limit applies to the whole ordered draft and snapshot; no rows are truncated.

Row publication requires a bound canonical coordinator. Metadata supports
both canonical and the existing F sidecar fixture mode. The sidecar namespace
requires explicit opt-in and uses a separate namespace domain keyed to the
actual sidecar journal, config and gate paths. The canonical namespace bytes
remain unchanged. Canonical transactions still use ConfigWriter's existing
checks on the real connection. No storage mode is migrated.

The caller injects the current trust configuration, including the session
RLock and any read-only native metadata evidence path. If used, the packet
binds that checked path and inode through a digest. F's snapshot independently
binds the referenced provider history. Mixed API/Codex metadata can proceed
when the original evidence and current fixture match, without native session
changes or runtime calls. Packet paths never choose resources. The lock order
is session RLock, common gate, then SQLite. Packet I/O uses the same RLock
outside the gate. No process starts a packet automatically.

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

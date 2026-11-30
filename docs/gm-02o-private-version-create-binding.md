# GM-02O private API version-create binding

This default-off fixture adapter binds GM-02K API edit or regenerate creation
to a private GM-02M original-request packet. The caller supplies the fixed K
allocation, current stable identity, resource dependencies, both authorization
guards and the session RLock already used for K.

| Explicit call | Outcome |
| --- | --- |
| `prepare(allocation, access=...)` | Runs K's read-only preflight and persists the original allocation, sealed snapshot and command evidence. Returns the M packet reference. |
| `execute(root, target, reference, ..., recover=False)` | Authorizes loading the exact packet, reconstructs K's original request and calls `publish_api_version`. K checks the current state against the original preconditions. |
| `execute(root, target, reference, ..., recover=True)` | Loads the same packet and asks K to recover. A prepared-only packet yields `absent`. If pending, K validates the recorded target effect and can continue publication. If committed, K returns its historical receipt. |

Both execute modes use the fixed K entry point. Neither mode reruns the adapter
preflight or replaces the sealed snapshot. The adapter preserves K's receipt
and publication state. A missing packet or reference has no discovery path.

## Packet and authorization

The `api-version-create.v1` contract binds the original request, logical root,
direct source, point and mode, fixed target, title and UTC timestamp, and
exact selection flag. It preserves the complete original group, stored
selection, parent edges, new edge, authority and canonical DB evidence, and
source history, copy, context and graph digests. The target and all fields are
caller-allocated before prepare.

The packet contains structural evidence and normalized parameters. Message
bodies, prompts, replies, route credentials and raw identity context are
outside the format. Principal and auth context are keyed digests in M's access
scope. The trusted caller supplies the same current stable identities when
executing. K's canonical command parameters are deterministically encoded from
those identities, the original allocation and the sealed snapshot. The
reconstructed command must match the recorded input and command digests.
The original UTC spelling used by K remains intact when M uses an equivalent
Z timestamp. M's existing immutable slot, privacy checks and packet limits apply.

The SHA identifies the packet bytes. Current authorization is checked for
packet access and separately for the K command, including its source, group,
target and optional selection. The namespace must match the current canonical
DB, config authority and coordinator gate. Resource paths in the packet are
evidence for comparison. The current fixture supplies all execution dependencies.

The lock order is session RLock, then the common gate, then SQLite. M filesystem
operations occur under the same injected RLock, outside the common gate and
SQLite transaction. There is no background execution or startup integration.

## Recovery boundaries

A prepared packet creates no version and reserves no source, target, graph,
selection or generation. Fresh execution can fail stale. During pending
recovery, K verifies the committed edge, copied target, selection effect and
publication evidence. Source messages may change after canonical commit without
being recopied. If a source title change alters the config authority proof before
publication, K requires reconciliation. Unexpected target ingress or a changed
proof also requires reconciliation and leaves data intact.

Tests exit a real subprocess after canonical commit and before JSON publication,
then reopen both stores in a separate process. Recovery uses the reference and
current identity and rejects any attempt to rerun preflight, recopy or reapply
the canonical effect. Separate coverage verifies finalize-only recovery and
historical replay, including preservation of later messages and selection.
GM-02J can read and select the result directly through its existing candidate
interface. The selection stored in SQLite does not confirm a runtime switch.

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

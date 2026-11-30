# GM-02N private API group-delete binding

This default-off fixture adapter binds the existing GM-02L API group deletion
to a GM-02M private original-request packet. Trusted callers inject the same
session RLock, group authorization, L bindings and canonical authority that
they already use for L, plus an authorized private packet store.

## Prepare and execute

- `prepare(...)` checks the current resource namespace and access identity. Under
  the injected session RLock it runs L's query-only preflight for the complete
  group, including fallback authorization. It saves a fixed request and complete
  sealed snapshot in M and returns only a packet reference. The packet is the
  sole durable side effect of prepare.
- `execute(root, reference, ..., recover=False)` loads the exact packet with M's
  current authorization. It checks the fixed `api-version-group-delete.v1`
  contract and rehydrates the request, snapshot and command. It calls only
  `publish_api_group_deletion` and returns L's receipt.
- `execute(root, reference, ..., recover=True)` follows the same path, explicitly
  passing recovery mode to L. A prepared-only packet yields L's `absent` receipt.
  A pending command can continue publication. A committed command returns a
  historical receipt.

The wire format retains the exact original group, graph, selection, authority
and cleanup preconditions, snapshot seal, cleanup-plan digest and command
evidence. Fixed dates and fallback remain unchanged. The original L UTC
spelling is retained even when M's envelope uses the equivalent Z timestamp.
The command parameters are deterministically encoded from the original request
and snapshot using L's fixed parameter contract. Their digest and the complete
command digest must match the persisted evidence.

Principal and authentication context are HMAC-bound in the M access envelope.
The trusted caller supplies the current stable identities for reconstruction.
Raw credentials and message text are outside the format. M's 256 KiB and
structural limits apply to the complete packet. An oversized L snapshot fails
before any packet publication.

## Resource, authorization and lock boundaries

M's namespace must exactly match the resolved L canonical DB, config path and
gate identity. The recorded canonical path is evidence. Calls use the current
fixed resource dependencies and compare that trusted path to the evidence.
Packet data cannot set recovery mode, guards, bindings, paths for I/O or the
method to call.

Both phases use the same caller-injected RLock. L follows its existing order of
session RLock, common gate, then SQLite. M file operations run under the session
RLock outside the common gate and SQLite transaction. Calls entered with a
common gate or repository transaction already held fail the existing lock-order
check. L and M code, transaction boundaries and authorization remain intact.

The packet SHA establishes identity of bytes. Both current M access and L's
command/group authorization are still required. L verifies the original seal,
CAS, canonical proof and publication stage. Execute and recover do not rerun
preflight, rebuild a deleted graph or refresh preconditions. The process tests
restart a nested-group deletion between canonical commit and JSON publication,
with network calls blocked in both processes. Additional bypass data requires
reconciliation and remains intact.

Packet storage and L's mutation remain separate. A packet may exist before an
attempt, during a pending operation or after commitment. If the packet or its
reference is lost, the caller cannot rediscover it by scanning. There is no
startup hook, dispatcher or automatic recovery.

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

GM-00C and GM-01B remain independently gated. Production HOLD remains in force.

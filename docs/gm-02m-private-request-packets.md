# GM-02M private original-request packets

The default-off store exposes `prepare` and `load` for explicit trusted fixture
callers. The caller supplies an existing private directory under the resolved
coordinator gate directory, a canonical coordinator namespace, and independent
authorization and argument-validation callbacks. There is no startup integration,
dispatcher, discovery, or command execution.

## Request and reference

The v1 envelope holds its schema and version, coordinator namespace binding,
request ID, action, target, stable principal and auth-context digests, operation
contract/version, fixed UTC creation timestamp, complete normalized arguments
and argument digest. The caller's trusted operation-specific validator must
accept the exact credential-free argument shape. Common credential fields and
recognized credential values are also rejected.

Canonical encoding is UTF-8 JSON with sorted keys, compact separators and no
nonfinite numbers. It rejects duplicate keys and noncanonical bytes on load.
The complete envelope may be at most 256 KiB. Arguments are limited to depth
32, 16,384 nodes, signed 64-bit integers and bounded JSON keys. The loaded
envelope uses immutable mappings and tuples. Its representation omits the body.

`prepare` returns only the request ID, envelope SHA-256 and reference version.
The caller retains this reference independently. `load` requires the reference,
the expected namespace binding and current access scope. The namespace commits
to the resolved canonical DB, config authority and coordinator gate identity
by path/version. The guard is invoked on prepare and load with the exact packet
digest, actor/context digests and operation scope. A reference supplies integrity,
and the guard supplies authorization. The specific command still applies its own
authorization and evidence checks.

Packet persistence preserves a supplied durable reference. It offers no way to
discover or recreate a missing reference.

## POSIX publication

The store uses directory-relative calls anchored to a verified directory FD.
The directory must be owner-only mode 0700. Packet files must be owner-only
mode 0600, regular files of bounded length. Load requires exactly one link and
verifies file identity, mode, link count and size before and after reading.
Trusted local POSIX storage and cooperating writers are fixture assumptions.

Under a directory lock, prepare writes a same-directory staging file, fsyncs and
checks it, hard-links to the request slot without overwrite, unlinks the stage,
and fsyncs the directory. Identical prepares return the same reference. Any
different successfully published bytes conflict. Slot names come from the
namespace and request ID. The unique stage name for that exact packet also binds
the full envelope digest.

A crash before link can leave an orphan stage. An explicitly repeated exact
prepare can reuse an intact, byte-identical stage at its deterministic name.
Incomplete or unexpected stages fail closed. If a crash follows the link,
load rejects the double link. An exact authorized prepare may finish it only
after checking that the expected stage and final slot share the same inode,
both links are private and their bytes match the candidate packet. Unknown
aliases are left in place. The store never scans for stages.

A directory fsync failure can leave publication uncertain. An exact prepare can
recheck and fsync the existing slot. A different prepare still conflicts with
its existing bytes. The SHA checks current bytes against the supplied reference.
Directory-level rollback, signatures, encryption at rest and malicious same-UID
tampering remain outside the guarantee.

## Explicit recovery

Packet storage, canonical SQLite intent and config publication are separate
effects. A packet can exist with no command attempt, with a pending attempt or
with a historical result. An intent can exist without its original packet.
Loading only returns the original arguments and CAS evidence. It does not
refresh a snapshot or decide which command to run.

A real subprocess fixture persists a packet and runs the existing GM-02D
history-update command to a crash boundary. A fresh store and coordinator
reopen the packet using its saved reference, and a fixed test adapter explicitly
calls the original command with `recover=True`. The test covers a prepared-only
packet, pending publication, lost responses and a stale snapshot. Existing
command callers keep their original interfaces.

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

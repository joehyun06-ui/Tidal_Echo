# GM-02Z API session context

Z provides an explicitly installed candidate for API session context. Install a
`SessionContextHttpFixture` on the context loop app with the same session
authority and session lock used by the route, an enabled canonical fixture, and
the authorized private packet store. Ordinary GET and per-send snapshot reads
always open relay SQLite in URI read-only mode with `query_only`. Missing context
schema projects revision 0, no timestamp, and the usual defaults.

The X ingress fence blocks legacy API context PATCH at relay and loop. The loop
rechecks the provider under its session lock. Legacy Codex context PATCH and
ordinary GET remain available. Candidate basis and fresh writes require a live
API session and a live API context root. Versions share the root's context.
A copied branch keeps its independent row.

Use `X-GM02-Protocol: private-session-context-v1` with strict Bearer
authentication. The relay uses a separate derived Z credential over the
fixed local loop route. M authorizes packet preparation and use independently
of HTTP admission.

| Method and phase | Additional headers | Body |
| --- | --- | --- |
| GET basis | None | Zero bytes |
| PATCH prepare | Idempotency-Key, X-GM02-Created-At, X-GM02-Context-SHA | Full existing `revision` and `config` object |
| PATCH execute | Idempotency-Key, X-GM02-Packet-SHA | Zero bytes |
| PATCH recover | Idempotency-Key, X-GM02-Packet-SHA | Zero bytes |

Each request specifies the phase in `X-GM02-Phase`. Basis returns revision,
timestamp, validated config, path session ID, resolved root ID and state SHA.
The SHA distinguishes the presence of the schema and row and incorporates
the resolved root and normalized stored values. Prepare stores the original
state fence, normalized target config and fixed UTC update time in one
immutable packet. An exact authorized retry returns its original reference
even after a later context edit.

Execute rechecks live authority, root, revision and source state under a
canonical SQLite write transaction. It creates any missing fixed tables in
that transaction, increments the revision once, and inserts a sealed receipt
alongside the context row. The receipt contains IDs, digests, revisions and
the timestamp. The config content stays in the packet and context row. The
adapter checks the coordinator's canonical database connection and identity.
The ConfigWriter journal and generation are untouched.

A pre-commit exit rolls back both rows and any new schema. Recovery in this
case returns `absent`. A post-commit response loss returns
`already_committed` on explicit recovery. Historical replay preserves later
edits. A relay timeout returns `uncertain_upstream` without retry or recovery.

## Writer inventory

| State | Paths |
| --- | --- |
| Read-only | Context GET, candidate basis, per-send context snapshot |
| Candidate-covered | API context PATCH |
| Still separate | Codex context PATCH, API message admission and generation, reply persistence, Codex model and retire, upload and ledger cleanup, direct Python and SQLite writes |

Production remains on HOLD. GM-00C and GM-01B stay independently gated.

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

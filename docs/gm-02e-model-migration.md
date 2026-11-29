# GM-02E · Provider model CAS and receipt-constrained rollback

Feature parent is [Draft #259](https://github.com/joehyun06-ui/Tidal_Echo/pull/259)
at `1ba89343802b33fb1d754d94356d4fba5bcbf673`. The baseline
`backend/provider_model_migration.py` blob is
`4bfbe92896fddba5948a7ca9f0c0a2bc1a8b22c8`.

This is an explicit, default-disabled fixture path. Ordinary
`migrate_primary_provider_model` calls continue through the existing
legacy implementation, including its fallback, no-op, validation and
`_restore_original` behavior. The provider model migration HTTP route
and startup plumbing are unchanged. Partial candidate arguments fail
closed. Candidate calls require an already installed private config,
the GM-02D command and enabled fixture authorization bindings.

## Model-only publication

| Item | Bound value |
|---|---|
| Action | `provider.model.migrate.v1` or `provider.model.rollback.v1` |
| Target and provider | `primary-api-route`, `api` |
| Validation policy | `provider-model-cas-v1` |
| Command body | `expected_model`, `model`, and keyed `route_digest`. Rollback also requires the original `source_request_id` and `source_signature` |
| Authority | Expected generation and complete observed input config identity |
| Route identity | HMAC over exact URL/key values, scoped to the API primary route. The model is compared separately |
| Authorization | Request ID, action, principal, auth context, exact parameters, target, provider and validation policy remain part of the immutable GM-02D command digest |

The candidate accepts exactly one materialized route that passes the
existing payload and API settings URL validators. It rejects missing or
public config files, empty or multiple routes, invalid route shapes,
equal model identifiers, stale authority and model mismatches. It never
uses an environment route. Existing URL, key, whitespace, number syntax,
extensions and session metadata are preserved byte-for-byte. Publication
replaces only the top-level primary route's JSON model string token.
The full staged JSON is decoded and compared with the planned object
before it can be sealed. Nothing probes the provider or starts a worker.

GM-02D authorization remains in front of config and journal IO and is
rechecked within the common gate, including on retry, publish and
finalization. Config CAS and any source receipt constraints are checked
before reservation, before rename (including pending recovery), and
again before finalization. Recovered stages retain the GM-02D inode and
content checks and do not re-run the transform. A recovered publication
that already has the expected stage inode and bytes only finalizes the
intent. A normal model change advances generation once. Separate
A→B→A operations each advance it, even when their final bytes match.

## Receipts and rollback

The shared journal keeps only bounded command metadata, model identifiers,
keyed principal/route digests and the committed file identity. The
committed identity and a keyed seal join the existing generation and
intent finalization in one SQLite transaction. There is no new table
or alternate journal. Existing C/D request encoding and stage records
remain unchanged. The HMAC key is supplied by the trusted fixture,
never stored in the journal. Recovery requires that same key.

A receipt returned from a sealed committed record includes request ID,
command digest, action, target, principal/route digests, both models,
base/committed generations, request and input/output config digests,
output identity digest, completion and an HMAC signature. A caller
cannot create a receipt by recomputing hashes of supplied values.
Recovery reloads and checks the persisted seal. Successful replays
return the original historical proof. A historical receipt says
nothing about which model is live now.

Rollback requires a new request ID and independent rollback authorization.
The candidate additionally requires the same stable principal that
authorized the source migration. Under the gate it compares the
supplied receipt against the sealed committed migration in the same
journal, checks that the models describe the exact reverse operation,
and verifies that current generation and complete config identity equal
the source output. The current model must be the migrated model until
the rollback stage is published. After publication, finalization
validates the compensating model instead and still checks the original
source receipt against the prepublication journal head.

A later coordinated history, session or model update invalidates the
old rollback even if its model value happens to match. An unrelated
uncoordinated edit also fails closed if its config identity differs.
An eligible rollback reads its current file and changes its model token.
A verification failure after rename yields `reconcile_required` without
writing the original snapshot. Later uncoordinated writes detected in
that window are left intact. The last observation and an unintegrated
writer can still race. This fixture assumes a trusted process,
authorization adapter, HMAC key, gate and private journal and does
not make SQLite and the config file a single atomic store.

## Verification boundary

Tests cover multi-process CAS for model/model, model/history and
model/session writes, byte-level preservation, phase-aware recovery,
revocation, receipt tampering, old rollback rejection and the legacy
error/restore contract. A successful receipt proves a configuration
commit. It provides no observation of provider reload, availability,
model use, runtime consumption or window switch.

`cross_store_atomic = False`, `production_supported = False`,
`all_writers_integrated = False`, `http_integrated = False`,
`runtime_dispatch_supported = False`, `real_g3_verified = False`,
`automatic_switch_ready = False`, `runtime_consumption_verified = False`.

GM-00C and GM-01B remain independent production gates. Production HOLD remains.
Bulk writers are outside GM-02E.

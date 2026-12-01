# GM-02W HTTP candidates for API versions

W is opt-in. Send `X-GM02-Protocol: private-api-versions-v1` and one
`X-GM02-Phase` on one of these existing routes. Requests without a protocol
header keep the legacy behavior, including legacy group cleanup. A request
with a protocol header remains on the candidate boundary even on error.

| Public route | Loop route | Phase `prepare` body | Fixed adapter |
| --- | --- | --- | --- |
| `POST /app/sessions/{source}/versions` | `POST /loop/sessions/{source}/versions` | `{"message_id":123,"mode":"edit"}` or mode `regenerate` | O / K version creation |
| `POST /app/sessions/{root}/version-selection` | `POST /loop/sessions/{root}/version-selection` | `{"version_id":"api-fork-example"}` | P / J selection |
| `DELETE /app/conversations/{root}` | `DELETE /loop/conversations/{root}` | Zero bytes | N / L group deletion |

All phases require a stable `Idempotency-Key`. On prepare include a fixed
UTC `X-GM02-Created-At`. Group deletion also takes
`X-GM02-Fallback-Session` on prepare exactly when the raw stored active row
belongs to the group. L validates that the supplied fallback is a live,
independent API survivor. Prepare returns `phase: prepared`,
`schema: gm02-http-reference-v1`, `request_id`, `packet_sha` and the route's
source/target, root/version or root identifiers. The timestamp binds request
identity and supplies the fixed creation/deletion time where applicable.

Execute and recover take the same request ID, same URL and the original
`X-GM02-Packet-SHA`, with a zero-byte body and no created-at or fallback
header. On selection they also take the original `version_id` in
`X-GM02-Version-Id`. This binds the selector before loading the packet.
The SHA is an opaque reference. Packet I/O requires current authorization.
Save the SHA on prepare for later execution or recovery. An exact prepare
retry checks existing ingress and original command authorization before
reading any live state. Changed inputs under the same request ID conflict.

## Authority and recovery

- The relay checks its existing auth and the strict single Bearer shape.
  The loop receives a W-specific HMAC of the base internal token and verifies
  it before looking up the fixture. Browser credentials stay on the relay.
  O/P/N then enforce their own packet, business and command authorization.
- Trusted API-only guard code may explicitly install the three adapters
  with a shared authority, bindings, packet store, canonical DB and injected
  session RLock, plus server-owned principal and auth context. W retains the
  existing route owners. There is no default installation. Native-aware
  canary routes return unavailable after candidate auth.
- Version creation derives the deterministic target from a canonical UUID
  request ID, and derives the root and title using a read-only canonical
  source observation under the session lock. K independently validates the
  graph and freezes the allocation with selection enabled. K owns the
  canonical copy and edge publication. The candidate invokes none of
  legacy prepare, fork, context copy or finish.
- Selection records only the canonical stored choice. J keeps selection and
  its receipt in one SQLite transaction. An already-selected target
  produces a receipt without advancing the generation. Recovery after a
  lost committed response returns the historical receipt and preserves
  later selections.
- Group deletion uses L's complete frozen group and aggregate logical
  cleanup. Upload, native and usage-ledger cleanup resources are excluded.
  On restart K and L check their saved effect proofs before publishing JSON.
  Unexpected target ingress is preserved and returns conflict. Historical
  replay preserves later data. Prepared-only recovery returns `absent`.
- Responses contain only the phase, identifiers and projected state. Errors
  use fixed categories and statuses: invalid request 400, unauthorized 401,
  conflict 409, uncertain upstream 502 and unavailable 503. A transport
  failure requires an explicit client decision on recovery.

## Scope flags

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

Production remains on HOLD. GM-00C and GM-01B retain their independent gates.

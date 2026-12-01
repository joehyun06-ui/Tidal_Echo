# GM-02V authenticated HTTP routing for plain deletion and ordinary branching

These default-off API fixtures use the existing public P3 relay routes and the existing loop route owners. The relay requires the existing authentication check followed by exactly one Bearer header for candidate traffic. The guard can explicitly install the shared Q/P fixture. The canary's candidate branches fail closed after authentication. Legacy requests retain their existing auth, payload and routing behavior when the protocol header is absent.

| Existing route | Candidate operation | Prepare input |
| --- | --- | --- |
| `DELETE /app/sessions/{target}` | Q/I plain API logical deletion | Zero bytes, the fixed deletion time, and optional `X-GM02-Next-Active`. |
| `POST /app/sessions/{source}/fork` | P/H ordinary API branch | Exactly `{"message_id": 123}` and the fixed creation time. |

The protocol is `X-GM02-Protocol: private-session-structural-v1`. `X-GM02-Phase` accepts `prepare`, `execute` and `recover`. Every phase uses a stable `Idempotency-Key`. Delete uses an existing ConfigCommand ID. Fork requires a canonical lowercase UUID and uses `api-fork-` plus the UUID's hex as the stable target. Prepare accepts UTC `X-GM02-Created-At` ending in `Z`. Execute and recover send the original ID and `X-GM02-Packet-SHA` with zero bytes. Path IDs are authoritative and the target header is rejected.

Fork prepare accepts up to 1 KiB of strict UTF-8 JSON with a positive bounded integer message ID. The mode is fixed internally to branch. Candidate traffic rejects duplicate protocol fields, ambiguous body framing, non-identity content encodings and query credentials. The relay sends one fixed loopback request using a V-derived credential in `X-API-Loop-Internal-Token` and an explicit header allowlist. The V credential domain is independent of T, U and the base internal token. A pre-V peer rejects that credential at its authentication boundary.

## Prepared identity and recovery

Trusted Python fixture setup calls `examples.api_loop_provider_guard.install_gm02_structural_candidate` with prebuilt Q delete and P fork adapters and a stable server-owned principal and auth context. The adapters share the guard's session lock, non-native API authority, ConfigCommand bindings, canonical relay DB and packet store. HTTP authentication, M packet authorization, the Q/P domain guard and ConfigCommand authorization are independently enforced. The V branches use the current route registrations.

The optional M envelope evidence binds operation, source where applicable, target, resource namespace and the original prepare inputs. The existing Q/P business packet contracts and H/I transaction proofs apply. A matching prepare retry reauthorizes the original packet and command before returning its reference. Fresh fork reads source metadata under the same lock, derives the title with the legacy branch suffix and 120-character limit, then checks that P observes the same metadata seal. The title stays fixed in the allocation.

I checks the raw stored active value. If the delete target is raw active, the caller must explicitly select a different existing API session. Otherwise the next-active header must be absent. Callers can inspect the U basis as a separate explicit read. Candidate deletion uses Q with all three external cleanup dependencies set to null.

V fork calls P directly. H handles the bounded message prefix, target context and proof in its canonical transaction. The legacy fork handler and its additional context-copy step stay on the legacy path. Fork sources with version or selection relationships and non-API sources are rejected.

Prepare returns the `gm02-http-reference-v1` schema, phase, request ID, target and packet SHA, with source for fork. Execute and recover return the request identifiers and the operation state. The response excludes packet contents and proofs. A prepared-only recover returns `absent`. Historical replay preserves later data. The fixed errors are `invalid_request` (400), `unauthorized` (401), `conflict` (409), `uncertain_upstream` (502) and `unavailable` (503). A timeout or dropped response returns an uncertain result after one upstream attempt. Recovery is an explicit client call.

Acceptance tests run against the actual relay and guard loop over TCP, exit the loop after canonical commit, and recover using the original SHA. Unexpected delete or fork target ingress before JSON publication yields a conflict and preserves the incoming data.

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

Production stays on HOLD. GM-00C and GM-01B remain independent gates.

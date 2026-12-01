# GM-02T authenticated HTTP routing for global config packets

This default-off fixture connects two existing POST routes to their fixed GM-02S adapters. The existing request format and behavior apply without the protocol header.

| Public route | Candidate authority | Prepare body |
| --- | --- | --- |
| `/app/loop_config` | Relay forwards one POST to `/loop/config`. The loop uses `PrivateHistoryConfigUpdate`. | Exactly `{"history_n": ...}` (4 KiB maximum) |
| `/app/provider/model` | P3 relay uses `PrivateProviderModelMigration`. The adapter reads the current materialized model and route identity. | Exactly `{"model": "..."}` (1 KiB maximum) |

## Request and response contract

| Header | Prepare | Execute | Recover |
| --- | --- | --- | --- |
| `X-GM02-Protocol` | `private-global-config-v1` | same | same |
| `X-GM02-Phase` | `prepare` | `execute` | `recover` |
| `Idempotency-Key` | Stable ASCII command ID | original ID | original ID |
| `X-GM02-Created-At` | Fixed UTC timestamp ending in `Z` | omitted | omitted |
| `X-GM02-Packet-SHA` | omitted | original lowercase SHA-256 | original lowercase SHA-256 |
| Request body | Strict UTF-8 JSON | zero bytes | zero bytes |

The relay authenticates the request before parsing its candidate fields, then requires one unambiguous Bearer header and rejects query tokens. Candidate requests with a malformed protocol or missing dependencies fail closed. Prepare rejects duplicate JSON keys, non-finite numbers, compressed bodies and inconsistent content lengths. The timestamp binds packet identity. Authorization and CAS use the current server guard and the packet's original preconditions.

Prepare returns `ok`, `schema: gm02-http-reference-v1`, `phase: prepared`, `request_id` and `packet_sha`. An exact, currently authorized prepare retry reissues that reference, including after the authority advances or the command commits. This path compares the original contract, namespace, identity, timestamp and business body before authorizing the original S command. A changed request conflicts. Both execute and recover require the full reference and current authorization.

Execute and recover responses contain only `ok`, `phase`, `request_id` and `state`. D history can report `already_committed`. E model migration reports its signed original completion as `committed` for both the first completion and historical replay. Both can report `absent` on explicit recovery of a prepared-only packet. The response excludes config and proof material. Fixed errors are `invalid_request` (400), `unauthorized` (401), `conflict` (409), `uncertain_upstream` (502) and `unavailable` (503). A timeout or dropped connection returns an uncertain response. The client can explicitly choose recovery with the original reference.

## Fixture installation and authorization

Trusted Python fixture setup explicitly calls `examples.api_loop.install_gm02_history_http_candidate` and `backend.p3_relay_app.install_gm02_model_http_candidate` with the prebuilt S adapter, a non-credential principal and a non-credential auth-context ID. HTTP cannot provide these arguments. Config or credential rotation can be represented by an explicit new auth-context ID. Every call still goes through M packet authorization and independent ConfigCommand authorization.

History candidate forwarding uses exactly one plain HTTP request to the configured IPv4 loopback origin. It sends the selected protocol fields and `X-API-Loop-Internal-Token` in addition to HTTP transport framing. This header carries a history-v1 derivative of the existing shared internal token. An older peer rejects that derivative at its legacy authentication boundary. The candidate loop checks the derivative independently, with no forwarded user Bearer, cookies, query or caller-provided identity. Legacy loop requests continue to use the original internal token.

The candidate uses the API loop without Codex wrapping. Rollback keeps its explicit Python entry point. The only executable scope is the two fixed POST routes above. Production HOLD and the independent GM-00C and GM-01B gates continue.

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

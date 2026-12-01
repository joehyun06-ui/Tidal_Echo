# GM-02U authenticated HTTP routing for session creation and metadata drafts

The existing session routes opt in through `X-GM02-Protocol: private-session-metadata-v1`. Omitting the header retains the existing relay and loop behavior, including query-token authentication and the relay's message cursor default on create.

| Public method and path | Phase | Candidate input |
| --- | --- | --- |
| `GET /app/sessions` | `basis` | Zero bytes and no request ID, target, timestamp, packet SHA or fence. |
| `POST /app/sessions` | `prepare` | Header target plus exactly `{"title": "...", "activate": true}`. |
| `PATCH /app/sessions/{id}` | `prepare` | URL target, original fence and optional `title`, `pinned`, `active` fields. |
| Same POST or PATCH | `execute`, `recover` | Original request ID, original target, packet SHA and zero bytes. |

Every candidate request sends `X-GM02-Phase`. Mutations use `Idempotency-Key` for the stable command ID. POST supplies `X-GM02-Target` in all three phases. PATCH takes its target from the URL and rejects the target header. IDs use the existing safe ASCII command syntax. Prepare supplies a fixed UTC `X-GM02-Created-At` ending in `Z`. Execute and recover replace that header with the exact lowercase `X-GM02-Packet-SHA`.

PATCH prepare sends the editing fence with `X-GM02-Expected-Generation` and `X-GM02-Snapshot-SHA`. `X-GM02-Metadata-Digest` is optional and checked if supplied. All three values are available from basis. Prepare accepts bounded strict UTF-8 JSON up to 4 KiB. Titles are strings and booleans are strict. Candidate traffic rejects duplicate headers and JSON keys, non-finite numbers, content encoding other than identity, transfer encoding and mismatched content lengths.

## Authority and packet binding

Trusted Python fixture setup calls `examples.api_loop.install_gm02_session_http_candidate` with prebuilt Q and R adapters, a stable server-owned principal and auth context. Both adapters use the injected RLock, bindings and packet store. The canonical writer and relay database match the loop's configured resources. Candidate requests require a single Bearer header after existing relay authentication. Relay forwarding uses one fixed loopback request and only selected candidate headers. The internal credential is derived from the existing internal token for U's protocol. T and U use independent credential domains. Packet access, metadata guards and ConfigCommand authorization remain separate.

Q creates a fresh empty API row with the supplied fixed target and timestamp, the G-normalized title, `since_id=0` and `pinned=false`. Activation follows the original boolean. Legacy create still allocates its own ID and time and fills the cursor from the relay when applicable.

Basis reads the real F/R metadata snapshot. It returns `ok`, `schema: gm02-session-metadata-basis-v1`, `phase: basis`, `generation`, `snapshot_sha`, `metadata_digest`, `stored_active_present`, the derived `active_session` and ordered `rows`. Each row contains `id`, `title`, `pinned` and `provider`. The read leaves the config, journal, generation and packet directory intact.

PATCH checks the original fence, accepts only an API target, and applies the existing title and pinned patch semantics to that row. R receives all row IDs in snapshot order and only the explicitly changed fields. R independently reads and checks the same fence before publication of the draft packet. `active=true` selects the target. False or omitted active preserves the raw active key and value. Read-only trusted native evidence can account for Codex rows in a mixed snapshot.

The existing Q/R contract names, argument fields, command construction, and CAS semantics apply to the stored packets. For U, the M envelope additionally carries keyed SHA-256 bindings for the ingress scope and original request. This preserves exact title spelling, field presence, original fence and target for retry while the R draft holds normalized metadata. A matching prepare retry reauthorizes the original packet and command before returning the original reference, even if the live generation advanced. Execute and recover bind the URL or header target to the stored ingress scope.

## Response and recovery

Prepare returns `ok`, `schema: gm02-http-reference-v1`, `phase: prepared`, `request_id`, `target` and `packet_sha`. Execute and recover return `ok`, `phase`, `request_id`, `target` and `state`. An explicit recover of a prepared-only packet returns `absent`. Historical replay preserves later metadata. A timeout or dropped connection returns `uncertain_upstream` (502). The caller chooses explicit recovery with the original reference. The other fixed errors are `invalid_request` (400), `unauthorized` (401), `conflict` (409) and `unavailable` (503).

The candidate scope is disabled by default and limited to Q fresh API create and R API metadata drafts. Production HOLD and the independent GM-00C and GM-01B gates continue.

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

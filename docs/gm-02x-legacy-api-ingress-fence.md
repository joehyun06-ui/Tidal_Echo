# GM-02X legacy API ingress fence

The `api-candidate-cutover-v1` fence is off by default. Trusted setup can
explicitly install `LegacyApiIngressFence(enabled=True)` with
`backend.session_lifecycle_legacy_ingress_fence.install(app, fence)` on the
serving relay, base loop, provider guard, or native-aware canary app. Install
on each serving application whose legacy ingress should be fenced. No
deployment bootstrap installs it. Candidate fixture installation and the
legacy fence are independent.

A protocol header selects the existing candidate route before the fence is
checked. Candidate admission, private packets, recovery and CAS are
unchanged. A bad protocol or missing candidate fixture fails closed. Legacy
requests still authenticate first. Denied legacy API operations return
HTTP 409 with `{"ok":false,"error":"gm02_candidate_required"}`. Unknown or
unavailable session authority returns HTTP 503 with
`{"ok":false,"error":"gm02_authority_unavailable"}`. Neither response exposes
config, provider credentials, a packet location, or a generation.

| Application ingress | Loop ingress or writer | Cutover alternative |
| --- | --- | --- |
| `POST /app/loop_config` | `POST /loop/config` | T history candidate. The fence blocks the entire legacy config mutation. |
| `POST /app/provider/model` | Relay's direct-file model migration | T model candidate |
| `POST /app/sessions` | `POST /loop/sessions` | U API create |
| `PATCH /app/sessions/{id}` | `PATCH /loop/sessions/{id}` | U metadata draft |
| `DELETE /app/sessions/{id}` | `DELETE /loop/sessions/{id}` | V API delete |
| `POST /app/sessions/{source}/fork` | `POST /loop/sessions/{source}/fork` | V ordinary API fork |
| `POST /app/sessions/{source}/versions` | `POST /loop/sessions/{source}/versions` | W API version creation |
| `POST /app/sessions/{root}/version-selection` | `POST /loop/sessions/{root}/version-selection` | W stored API selection |
| `DELETE /app/conversations/{root}` | `DELETE /loop/conversations/{root}` | W API group delete |

API is the create default. The relay checks before deriving the message cursor.
A Codex create may continue on a legacy loop that honors provider selection.
The base loop always constructs API rows, so it cannot serve this exception.
For existing targets, the relay asks the loop for a provider-only projection
of its current session authority. With the loop fence active, the actual
route checks authority under its session lock. Missing, deleted, duplicate,
malformed, and unavailable authority are rejected. Codex targets still use
their applicable native legacy guards. A live API member in a legacy native
group is rejected by the fenced group route before cleanup.

## Authenticated read projection

An enabled loop fence serves `GET /loop/conversation-versions` through
`public_state_readonly`. An enabled relay also requests the read-only
projection with a separately derived internal token, including when the loop
fence is off. This token is accepted only by the two fixed GET readers
(`/loop/sessions` for provider classification and
`/loop/conversation-versions` for listing). It cannot authenticate a mutation.
An older loop rejects the projection credential. The relay forwards no
client-provided mode, credential, or bypass header.

Version listing opens the absolute relay DB using SQLite URI `mode=ro` and
`query_only`. Edges and stored selection are read from the same SQLite
snapshot. Missing version tables contribute empty results. Listing visible
edges and selections does not invoke `finish`, create schema, annotate copies,
or write a selection. A visible incomplete legacy edge may still appear in
the projection. With both fences off, ordinary GET retains the previous
repair-on-read behavior.

## Remaining writers

| Status | Storage | Current ingress or caller | Why X leaves it in place | Future gate needed |
| --- | --- | --- | --- | --- |
| **UNINTEGRATED** | `LOOP_CONFIG.main_chain` and provider credentials | `POST /app/provider/api/config` → `POST /loop/provider/api/config` → `provider_settings.save_api_config` | Changes route URL, credential, and model together. T covers a model migration only. | Review secret-bearing staged writes, route CAS, redaction, recovery, and credential handling before cutover. |
| Unintegrated | `LOOP_CONFIG` session, history, and provider fields | Direct Python `save_config`, `save_sessions`, `update_config`, and direct model migration | In-process and external callers do not pass through these HTTP routes. | Enumerate callers and require the matching authority at write boundaries. |
| Unintegrated | Relay SQLite `web_session_context` and context evidence | Session context PATCH and context actions | Separate revisioned writes consumed by branch and runtime code. | Coordinate context revision, branch evidence, durability and recovery. |
| Unintegrated | Relay SQLite `messages`, `api_web_generations`, `api_web_closed_sessions`, and channel jobs | Message accept, `/loop/ingest`, generation claim/route/finish/stop, reply and close-marker writes | Normal API runtime transitions and message persistence are outside API config and session-command ingress. | Prove admission, close-marker ordering, reconciled state and runtime consumption. |
| Unintegrated | Native Codex generation/session store and provider auth state | Session model POST, native pin and job flows, retire, provider login/logout | Existing native authority and external provider boundaries are unchanged. | Separate native topology, generation, and provider auth cutover evidence. |
| Unintegrated | Upload files, usage ledger, Codex store | Existing native/legacy deletion and cleanup | External effects have their own lifecycle. Coordinated API candidates retain their current resource exclusions. | Establish per-store identities, cleanup receipts, and restart/reconciliation evidence. |

This is an HTTP ingress fence for the covered routes. Direct Python, SQLite,
runtime, and external writers remain possible. The provider API config writer
needs its own credential-safe design before it can be fenced.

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

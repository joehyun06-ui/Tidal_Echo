# GM-02S private packets for history and materialized provider model changes

These are three explicit, default-off fixture adapters. They use the GM-02M
private packet store and the existing GM-02D/E commands.

| Adapter | Fixed contract | Existing seam |
| --- | --- | --- |
| `PrivateHistoryConfigUpdate` | `api-history-update.v1` | `examples.api_loop.update_config` |
| `PrivateProviderModelMigration` | `provider-model-migrate.v1` | `provider_model_migration.migrate_primary_provider_model` |
| `PrivateProviderModelRollback` | `provider-model-rollback.v1` | `session_lifecycle_model_migration.rollback_primary_provider_model` |

## Original requests and authorization

Each packet records the original authority, stable request ID, current scope,
fixed UTC packet creation time and exact command evidence. The trusted caller
supplies the session or shared command RLock. The order is RLock, common gate,
then the coordinator's writer. Packet filesystem I/O uses that RLock outside
the gate. Namespace validation uses the existing explicit canonical or sidecar
mode. The history adapter verifies that the loop's config is the current
writer's config and that the loop candidate seam is unwrapped.

Packet access and command authorization are independent. Principal and auth
context are bound through keyed digests; the current trusted identities
reconstruct the original command at execution. The history packet accepts
only a scalar `history_n` value, including numeric text accepted by the local
D path, with no conversion or clamp at preparation. D performs its existing
local/render validation and clamp. The packet carries the exact fallback
digest computed from D's shared context helper. It contains no env route.
Changed env policy or fallback context is rejected under the original scope
and authorization checks.

Migration requires one existing materialized primary route. The adapter
checks the caller's expected model against the observed model, computes the
existing keyed route digest, and stores only the models and digest. URL, key
and raw configuration are excluded. E's unchanged byte transform changes
only the model token. The environment materialization and restore branches
remain outside this path.

Rollback uses a new request ID with an exact signed source migration receipt.
The models, route digest, source ID and signature come from that receipt.
Prepare checks receipt structure and its fixture signature. Execute still
requires the current journal record, generation and config identity from E.
A later command or an A→B→A→B sequence leaves an earlier receipt stale even
when the model name matches. No route secrets or raw requests are persisted.

## Execution and restart

A prepared-only packet returns `absent` in explicit recovery. Fresh execution
uses the original generation and CAS no matter how long the packet is kept.
Pending operations recover the original stage. Historical replay returns
the original D or E result and leaves newer config or model values in place.
The three action scopes and packet contracts are separate. The adapters
provide neither packet discovery nor automatic execution.

The tests exercise process exits after stage admission and separate-process
recovery for all three operations, with networking blocked. Independent
processes also compete on history vs migration, metadata vs migration,
two migrations, and migration vs rollback. Each competition leaves one
winner and a stale losing packet.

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

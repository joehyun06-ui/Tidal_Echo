# GM-02J API version-selection CAS

GM-02J is an explicit, default-off candidate for private fixtures. It selects a
stored version in an existing published API group. The production route and
ordinary callers of `select_version` continue to use the legacy path.

## Read-only snapshot and authorization

Supply the existing session RLock, a canonical-bound fixture coordinator, an
absolute relay DB path, the root and requested target, and trusted local
authorization callbacks. The snapshot opens the existing canonical database in
read-only, query-only mode using one SQLite read transaction. It checks the
coordinator binding against `PRAGMA database_list` and validates the JSON
authority under the same common gate used by participating writers. Path and
fixture identity bind the stores used by the command. This is no guarantee
against an adversary replacing a database file while it is open.

The snapshot binds the group, exact edges and parent chains, current stored
selection, schema/table presence, configuration generation and metadata digest,
and local job/message evidence digests. A missing stored row is represented by
`None`. The root will remain the logical root when selecting a nested member.
The reader checks edge points, prompt keys, and copied prefixes against existing
message IDs and metadata. Groups with missing, dangling, unannotated, or
ambiguous relationships are rejected. The reader collects no message text.
Session titles, raw metadata, credentials, route configuration and job payloads
are absent from the returned snapshot and receipt.

Both legacy version tables and the canonical messages table must exist.
Optional tables for API jobs and closed markers, relay/native jobs, native pins,
and MCP settings/actions use explicit absence evidence. When present, active or
uncertain API jobs, incompatible job/message bindings, closed members, and
group-local MCP, native, or other unsupported job records block selection.
Historical-provider resolvers and unspecified provider evidence fall outside
this API fixture lane. Optional table absence describes the bound DB only.

Trusted local guards authorize the operation before store reads and cover the
global action, root read/write, target read/use, and every discovered member's
read and metadata scope. The snapshot and command bind actor and auth context.
The transaction rechecks both command and group permissions, including before
commit. Historical replay rechecks permissions for the original scope. These
callbacks use fixture-local evidence and must perform no network calls or
recursive SQLite writes.

## SQL-only selection and receipts

The caller's session lock precedes the common config gate and the canonical
`BEGIN IMMEDIATE`. The command `version.selection.api.v1` binds the exact
sealed snapshot and requested version. The transaction checks it against fresh
graph, stored selection, config identity, generation, and job evidence. A
participating config mutation also invalidates an older selection snapshot when
the version edges are unchanged.

| Previous stored selection | Requested version | Effect | Coordinator generation |
| --- | --- | --- | --- |
| Row absent | Root or a member | Insert exact row | +1 |
| Row present | Different root or member within the group | CAS update against exact previous value | +1 |
| Row present | Same version | Record committed receipt only | Unchanged |
| Matching historical request | Original target | Return sealed prior receipt | Unchanged |

A real A→B→A transition advances the coordinator generation twice. If the GM-02B-2
fixture fence is present, its exact selection triggers also advance that fence
in the same transaction. Unknown selection triggers are rejected.

Selection, coordination generation, and the committed operation receipt share
one canonical transaction. The existing `gm02c_intent` journal stores a
committed row directly, with the deterministic request slot as an identifier.
There is no pending publication, stage file, or rewrite of the JSON authority.
The sealed receipt binds the actor digest, request and command, root, requested,
previous and resulting selection, original and committed generation, and graph
and selection digests. An interruption before commit rolls the three writes
back together. If the caller loses the response, it can recover the historical
receipt by resupplying the original command and snapshot. The same request ID
with a different command conflicts. An explicit recovery lookup for an absent
request has no mutation.

## Boundaries

The SQL transaction proves what was stored at commit for this fixture.
Runtime selection, provider context, consumed cursors, and handoff remain
unverified. An unintegrated writer can bypass coordination. In a fixture
without the GM-02B-2 fence, an uncoordinated A→B→A can escape observation.
Changes to JSON after the final identity check can also escape this transaction.
GM-02J creates no versions and performs no version annotation or backfill.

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
```

GM-00C and GM-01B remain independent production gates. Production HOLD remains
in place.

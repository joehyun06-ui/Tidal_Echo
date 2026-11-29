# GM-02B-2 · Common writer protocol and runtime observation fence

Feature parent is [PR #253](https://github.com/joehyun06-ui/Tidal_Echo/pull/253)
at `ca165bba76a1d4d7819e56cbe1ce9bea2a507812`. The fixture protocol is
disabled by default. Both the caller-owned GM-02B-1 repository and the
fence must be explicitly enabled, then the fence schema explicitly
installed in a file-backed synthetic relay database. No startup integration
or changes to GM-02A, existing writers, migrations, or deployment paths.

## Canonical writer protocol

Installation verifies the named tables and installs versioned,
namespaced generation and operation tables plus a fixed set of SQLite
triggers. A trigger increments the single database-wide generation for
each affected row, in the transaction that writes that row. One
transaction may add several ticks. Updates to unrelated conversations
may invalidate a fence conservatively.

| Participating writers on the instrumented fixture | Coverage |
|---|---|
| Version selection and fork edge writers | Insert, update and delete on `web_version_selections` and `web_message_versions` |
| Canonical message writers, including message redaction | Insert, update and delete on `messages` |
| Channel and managed API job writers | Insert, update and delete on `generation_jobs`, `api_web_generations` and `api_web_closed_sessions` |
| GM-02B-1 lifecycle writes | A separate lifecycle revision checked inside the repository transaction |
| Config, native Codex database, in-memory runtime, tools, provider calls and G3 | Independent observation or unsupported; outside the canonical generation |

Ordinary writers retain their own transactions and connections. The database
serializes writers, rolls back increments with the DML, and exposes committed
generations after reopening. A→B→A updates increment even with the same final
selection, and row updates can invalidate an old message boundary even when
its high-water mark did not move. A rolled-back transaction is invisible
to other processes. Protection is scoped to DML on that instrumented file.
Direct schema/generation edits, restored copies, other files and uninstrumented
tables are outside the protocol. Schema validation refuses an incomplete
trigger set instead of repairing it.

## Fence and lock order

The immutable, versioned fence records logical conversation, selected version
and root, current canonical generation, lifecycle revision, scoped message
boundary and refs, JSON authority identity, runtime identity and confidence,
and a diagnostic timestamp. The timestamp carries no ordering guarantee.
Request ID and digest bind the exact checkpoint, input binding and snapshot.

1. Observe fixture progress under its process-local lock and release it.
   Canonical runtime evidence is read with plain SQL in a read transaction.
   Any optional native database observation occurs after the canonical transaction.
2. Prepare or commit under a fresh single-file SQLite write transaction.
   Recheck generation, revision, owner and scoped canonical/JSON evidence.
   The bounded local JSON reader acquires no coordination lock. The canonical
   writer lock is SQLite's own writer lock, shared by the repository on that file.
3. Release SQLite. Observe independently again and report known changes
   as `reconcile_required`. No external runtime/provider callbacks or network
   activity are performed under the transaction.

Both nested runtime→SQLite and SQLite→runtime coordination are refused by
the fence entry points. Existing writers are not required to acquire a Python
lock. The progress lock protects only its local instance and does not exclude
an independent writer process.

**JSON writer generation is unavailable.** The borrowed fixture reader
compares bounded file identity and hash before and after SQLite commit.
A changed file fingerprint can be detected even when bytes match. A matching
fingerprint proves only that the observations match. It cannot prove no
intervening write or invalidate another writer's path. JSON, runtime, G3,
and SQLite share no lock or atomic commit.

## Read-only runtime evidence

Both adapters require an explicit input reference in the canonical boundary.
Neither calls runtime status methods that may expire jobs, nor starts
provider, tool, or App Server work.

| Capability | API managed Web observation | Native Codex observation |
|---|---|---|
| Logical conversation and selected version | `durable` for the canonical fixture root/selection, with independent JSON authority and fixture logical owner binding | Same canonical and JSON observation; separate native pin carries no logical ownership |
| Session/window | `durable` session ID; distinct runtime window `unavailable` | `durable` active pinned session and thread for a bound job; unfenced handoff ID `unavailable` |
| Run identity | `durable` exact API job and managed canonical input with matching generation ID | `durable` exact job/client/thread/turn/attempt binding when present, otherwise `unsupported` |
| Pending response | `durable` queued/running/stopping job evidence, with absent or unresolved evidence represented explicitly | `durable` bound job status can indicate pending; aggregate native pending `unavailable` |
| Streaming | Existing runtime progress `observable-ephemeral`; candidate fixture epoch/revision is `synthetic-only`, and absence says nothing about stream completion | Existing progress is `observable-ephemeral`; independent candidate streaming proof `unavailable` |
| Tool state | Durable action records are partial and settled-tool proof is `unavailable` | Native and relay actions span boundaries; settled-tool proof `unavailable` |
| Completion | `durable` local managed job + correlated canonical reply when available; uncertainty stays unknown | Native status alone leaves completion `unknown`, even if the local native row says completed |
| Consumed message and source cursors | `unavailable` | `unavailable` |

API and native identities never substitute for each other. No cursor is
inferred from input, latest row, version, reply, budget or provider metadata.
A native bound identity does not allow commit in this candidate. An API
fence can commit a closeout or reentry checkpoint as storage evidence.
A switch checkpoint always fails the missing consumed-cursor gate.

## Receipt and recovery

`prepared` records the exact immutable fence and command. `committed`
means the checkpoint, existing repository receipt, and the fence receipt
were written in one canonical transaction. A stale prepared operation is
`rejected`. An observed mismatch after commit is `reconcile_required` and
retains the committed revision. Every operation has `dispatch_not_started`
because no dispatch path exists. Runtime observations may report
`dispatch_started_unknown` (may have crossed the boundary) or
`completion_confirmed` for independently correlated local evidence.
These are observations about a named runtime job, never completion or
permission to send for a fenced operation.

After a lost response, a new process can query by operation ID and digest.
Reconcile uses read-only transactions, preserves the historical result, and
can report currently detectable drift without modifying it. Duplicate
operations return their recorded receipt, and wrong request or command
digests are refused. No path resends or promotes missing evidence to success.

`cross_store_atomic = False`, `production_supported = False`,
`runtime_dispatch_supported = False`, `real_g3_verified = False`,
`automatic_switch_ready = False`.

GM-00C and GM-01B remain independent production gates. This fixture
adds no production connection, schema install, dispatch, or switching.
Production HOLD remains in effect.

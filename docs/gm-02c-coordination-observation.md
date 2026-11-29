# GM-02C · Common config writer coordination and runtime-store observation

Feature parent is [PR #255](https://github.com/joehyun06-ui/Tidal_Echo/pull/255)
at `97a3d93880abd9abff2c097f39a7fae7dcc40149`. The gate and observer are
disabled by default. A caller explicitly supplies an existing private
fixture directory, the config path and any runtime database paths.
`ConfigWriter.install_fixture()` is an explicit fixture step. There is no
startup, HTTP, environment or real writer binding.

## Gate and publication

The candidate uses a permanent, owner-private lock file on a local POSIX
filesystem and a bounded nonblocking `flock` loop. It checks file identity
after acquisition and records the lock's device and inode in the journal.
Separate cooperative processes take the same lock. Process exit releases it.
The caller owns the private directory and its ancestors and must keep the
lock file in place. A foreign, missing or replaced lock cannot be used by an
installed writer. There is no Python lock fallback or non-POSIX coordination.

The existing JSON document stays in its business format. The journal contains
only bounded request/action/target identifiers, the expected generation and
file fingerprint, a caller-supplied input SHA-256, the staged file name and
identity (including output SHA-256), creation time, lifecycle/canonical
generation snapshots, state and any committed generation. Snapshots are
caller-provided request evidence; committing JSON does not revalidate or
commit state in the canonical database. The complete JSON exists only in
the private stage and config. The transform is a trusted, synchronous
fixture callback over the strict JSON object. Command authorization and
binding the transform to an authenticated principal belong to GM-02D.

1. Acquire the gate and compare the request's generation and identity.
   An existing exact request uses its recorded state. A different digest
   or binding for that ID is rejected. A new stale request is rejected
   before its transform. To try an independent action after a known CAS
   rejection, a caller needs a fresh observation and a new request.
2. Reserve the request before the transform. Serialize strict, bounded JSON
   into a private sibling file, fsync the file and its directory, then commit
   the complete stage attestation to the journal.
3. Recheck the input and stage. Use the same file-publication semantics as
   the existing writer (`os.replace` and directory fsync), publishing the
   *attested* sibling. Retain inode, size, mtime and content digest across
   rename. ctime may change while publishing.
4. Verify publication, then finalize the intent and increment generation
   together in one journal transaction. Each successful publication advances
   once, including A→B→A. File timestamps and hashes are evidence for an
   observed file, not generation counters.

| Crash or unexpected state | Same-request recovery |
|---|---|
| Before reservation | Absent; no transform or file write was recorded |
| Reserved but no stage | Rejected. The recorded request cannot run the transform again |
| Stage exists, attestation missing | Reconcile required. The stage may be incomplete and stays private |
| Attested stage and original JSON match | Resume by publishing the existing stage, with no transform replay |
| Stage absent and published inode/content match | Finalize already published state, with no second rename |
| Finalization committed, response lost | Return the historical committed generation |
| Stage, path, permissions, authority or generation inconsistent | Reject or reconcile required; new writes cannot proceed through an unresolved intent |

No ambiguous operation is automatically repaired or discarded. Recovery tests
kill processes on each publication boundary; the results establish process
failure recovery on the fixture. They do not qualify power-loss durability or
a distributed filesystem. The file and journal commit at separate boundaries.

## Lifecycle repository order

When explicitly configured on the same JSON authority, the repository acquires
the common gate before opening its SQLite transaction. Repository save holds
it through all SQLite phases and the post-commit JSON observation. The
observed generation must be clean and match the live authority at entry.
An incomplete intent blocks the gated repository. Lifecycle rollback affects
SQLite only; it cannot finalize a JSON intent. Existing ungated repository
callers retain their transaction behavior.

Order is any already-held session-local lock, then common gate, then repository
SQLite. This candidate does not acquire existing session-local locks. An
attempt to acquire the gate from a repository-owned SQLite transaction,
or to enter a nested SQLite transaction in the gated repository, fails before
opening a connection or waiting for the gate. Neither runtime lookup nor an
external transform is called while a repository SQLite write is held.

An independent, unintegrated process successfully replaced the JSON while a
participating writer held the gate. Prepublication checks catch observed drift.
A replacement after the last observation can still race the returned receipt.
The next observation can flag detectable drift, including a replacement with
the old bytes and a new file identity. No comparison proves there was no
unobserved writer.

## Read-only runtime stores

The observer opens existing SQLite files using URI `mode=ro` and
`query_only`, with a bounded timeout and read snapshots. It calls no runtime
manager, job expiry, reconciler, initializer, ledger writer or native RPC.
Missing files/tables give `unavailable`; a queryable store without the named
row gives `unknown`. Optional evidence is scoped by exact session and
request, with no provider fallback.

| Evidence | API | Codex |
|---|---|---|
| Named job and local terminal state | Durable `api_web_generations` status, input/reply IDs, timestamps and `upstream_unknown` | Durable `codex_generation_jobs` status, generation/client IDs, attempt counts and native `dispatch_uncertain` |
| Session evidence | Partial closed marker from `api_web_closed_sessions`; a missing marker does not prove a live session | Durable session pin or retirement from `codex_sessions` |
| Additional task evidence | Partial canonical `generation_jobs` status and generation/stream IDs, if available | Native job; no API substitution |
| Thread and turn | Unavailable | Observable matching job and active pinned thread/attempt/CWD; partial runtime evidence |
| Continuation | Partial named receipt and creation phase from the optional usage ledger | Same ledger tables, scoped separately to Codex |
| Compaction | Unavailable in the API adapter | Partial named status from `web_codex_compactions` |
| Provider completion, window ID and epoch | Unknown or unavailable | Unknown or unavailable |
| Consumed message/source cursors, streaming/tool boundary, packet delivery and handoff success | Unavailable | Unavailable |

A locally terminal job can still carry `upstream_unknown` or lack provider
completion evidence. No output is a `SessionSnapshot` or `WindowReceipt`.
Both adapters deny switching for missing consumed-cursor evidence. The
read-only verification checks DB bytes, schema and contents on rollback-journal
fixtures. It also observes an uncheckpointed WAL row on an isolated fixture
with existing sidecars and checks unchanged logical contents and WAL bytes.
WAL snapshots depend on SQLite shared-memory locking; a main-file hash
cannot provide that assurance. Missing WAL sidecars give unavailable at
preflight. No immutable connection that could ignore WAL content is used.

`cross_store_atomic = False`, `production_supported = False`,
`all_writers_integrated = False`, `http_integrated = False`,
`runtime_dispatch_supported = False`, `real_g3_verified = False`,
`automatic_switch_ready = False`, `runtime_consumption_verified = False`.

GM-00C and GM-01B remain independent production gates. Production HOLD remains.
Explicit bindings for real writer entrypoints are reserved for GM-02D.

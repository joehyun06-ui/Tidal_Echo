# GM-02AI Codex thread dispatch ambiguity

The AH claim generation and a valid lease guard the native job at the dispatch intent, the final local transport-entry check, and every outcome write. The core native schema, AE/AF receipt SQL and AG enqueue transaction are unchanged. This change applies to thread creation for Codex generation.

## Durable boundary

| Evidence | Durable result | Next action |
| --- | --- | --- |
| The current attempt is still `processing` with an unbound session. No thread dispatch intent was established. | Normal claim and existing attempt limits apply. | A worker can establish a first dispatch intent. |
| Local preparation fails before entering the `thread/start` transport. The protocol supplies explicit unsent evidence. | The live owner may clear the marker and requeue under the existing transient-error rules, or record a definitive local failure. | A fresh attempt is permitted only for a requeued job. |
| A committed `thread_dispatching` marker has no credible, durably bound result. This includes timeout, transport failure, RPC error, invalid result, process death and lease loss. | The live owner or one eligible recovery claim records `dispatch_uncertain` with `codex_thread_start_uncertain`. | Recovery claims skip the quarantined row. It remains a blocker for the session. The normal max-attempt sweep leaves it alone. |
| The protocol has validated the remote ID and expected response contract, and the current owner can bind it. | The existing binding transaction updates both native session and job, returning the job to `processing` with the thread ID. | The worker can continue with the bound ID. Reclaim uses that same binding. |

A durable intent precedes the transport invocation. The final lease check runs after catalog qualification, immediately before entering the transport. The application cannot atomically commit a SQLite marker and write a remote request. A crash between them leaves the same unresolved marker as a request whose reply was lost. The transport can also perform internal preparation after entry. All errors after entry are conservatively ambiguous because this runtime has no authoritative side-effect-free refusal contract for `thread/start`.

A live worker can bind a validated response in one local transaction. If the worker dies after receiving an ID but before committing it, that result is lost to recovery. An expired or superseded owner cannot use a late response to update either row. If the binding transaction reports failure, the worker stops local processing and the next eligible owner reads the durable state after lease expiry. There is no automatic replay of the RPC or discovery of orphaned threads. A marker written by a previous version is treated as ambiguous. Rows whose previous version already erased an attempt marker cannot be reconstructed from this evidence.

## Process and transport fixtures

The fake transport commits request and allocation counters independently of the native database, so they survive hard exits. Tests reopen the store from independent processes and rerun scanners. Counts below are cumulative through the subsequent recovery scan.

| Fixture fault | Calls | Threads created | Native outcome |
| --- | ---: | ---: | --- |
| Exit before intent | 0 → 1 | 0 → 1 | Safe reclaim obtains the first thread. |
| Exit after intent, before send | 0 | 0 | Quarantined, session unchanged. |
| Exit after request arrives, before creation | 1 | 0 | Quarantined, session unchanged. |
| Exit after creation and before response | 1 | 1 | Quarantined, session unchanged. |
| Exit after successful response and before bind | 1 | 1 | Quarantined, session unchanged. |
| Exit after successful binding | 1 | 1 | Binding persists and is reused. |
| Qualified response followed by binding COMMIT failure | 1 | 1 | Both native changes roll back. The next recovery claim quarantines the intent. |
| Read-only qualification failure before thread send | 0 → 1 | 0 → 1 | Safe transient retry obtains the first thread. |
| Transport disconnect with no fake allocation | 1 | 0 | Quarantined, session unchanged. |
| Post-send refusal, response loss, invalid reply or late result | 1 | 1 | Quarantined, session unchanged. |

Turn dispatch and reconciliation retain their existing behavior. Production remains on HOLD. GM-00C and GM-01B retain independent gates. Local fencing leaves provider dispatch, consumption, upstream idempotency and automatic recovery unverified.

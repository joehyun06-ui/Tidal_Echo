# GM-02AJ native Codex turn dispatch ambiguity

AJ extends the accepted AI feature head. The native schema, AE/AF receipt SQL and AG admission transaction stay unchanged. The shared worker and store keep AH's claim generation, lease CAS, recovery-first order and expiry cutoffs. AI's thread creation methods and quarantine behavior remain intact. All 15 capability flags stay false. Production remains on HOLD. GM-00C and GM-01B remain independent gates.

## Durable outcomes

| Evidence | Durable job result | Allowed follow-up |
| --- | --- | --- |
| No turn intent for the current claim | `processing` without a turn ID | An eligible worker may perform the first send under the existing claim limits. |
| Local protocol preflight proves the turn transport was never entered | Fenced `failed` with the original fixed preflight category | No automatic resend is added. |
| Intent committed with no credible committed binding | `turn_dispatching`, then `dispatch_uncertain` / `codex_turn_start_uncertain` | One eligible recovery claim may park the row. Further scans skip it. |
| Valid ACK committed by the current owner | `in_progress` with a durable turn ID | Existing bounded reconciliation can use that exact ID on the bound thread. |
| Observed progress or completion event | No binding effect | The bounded inbox can buffer events before ACK. Consumption requires a bound turn and a matching thread. Completion remains a separate boundary. |

A durable marker is committed before entering the protocol transport. SQLite does not prove whether an intent was followed by a request. On restart an unresolved marker is therefore treated as ambiguous, including an exit before the first byte. The shared RPC transport matches a JSON-RPC result to its originating request and App Server process. The turn facade also rejects conflicting thread or client-message fields when supplied. Transport errors, RPC rejections, missing acknowledgements and malformed results enter quarantine. The current upstream contract provides no authoritative evidence that those errors were side-effect free.

The live owner freezes the existing canonical input digest, canonical message identity, session/version ID, generation and client message IDs, attempt and recovery counters, pinned thread/attempt/workspace, model/provider/effort and persona identity. The existing input digest covers text and, when applicable, the canonical image metadata and content digests. The turn transport receives the validated input from this claim with the frozen model parameters and fixed environments policy. This snapshot is a live witness for the same request at pre-send and ACK time. Recovery never reconstructs a turn request from current inputs. The durable intent already records that a send may have happened, so a schema addition is unnecessary.

ACK binding runs inside the native write transaction with a current claim generation and active lease. A local heartbeat failure or canceled task also disqualifies a late response even if time remains on the last lease. An ACK binding commit failure leaves the durable intent to be classified at recovery, or leaves the exact binding if COMMIT won. The session row is unaffected by the turn bind. An unresolved turn never enters history lookup, event-driven binding, callback or automatic requeue. Existing reconciliation and callback state transitions require the exact turn ID previously bound by ACK. The legacy requeue helper rejects missing-turn evidence.

A valid ACK establishes remote acceptance only. A completed remote turn, canonical reply and lifecycle switch each have separate authority. Remaining uncertainty includes intent-to-wire, lost ACK, and validated ACK-to-binding commit. AJ does not provide remote discovery, retry, upstream dedupe, orphan cleanup or end-to-end completion.

## Persisted fake upstream matrix

The fake transport records calls, created turn IDs, events and completion in a separate SQLite database. Native worker and subprocess restarts read these counts back. Each test starts with an existing native thread binding unless explicitly exercising AI quarantine. Thread calls and new thread creations are zero throughout. The table shows counts after repeated recovery/scanning. An arrow records the safe first send after the restart. A dash in the local turn column means the native job has no turn ID.

| Fault or transition | Thread calls / creates | Turn calls / creates | Events / completed turns | Local thread / turn | Final job | Final session |
| --- | ---: | ---: | ---: | --- | --- | --- |
| Hard exit before intent | 0 / 0 | 0 / 0 → 1 / 1 | 0 / 0 | fixture / turn-1 | in_progress | active, original thread |
| Hard exit after intent, before transport | 0 / 0 | 0 / 0 | 0 / 0 | fixture / — | dispatch_uncertain | active, original thread |
| Hard exit after transport entry, before remote create | 0 / 0 | 1 / 0 | 0 / 0 | fixture / — | dispatch_uncertain | active, original thread |
| Hard exit after remote create, before ACK | 0 / 0 | 1 / 1 | 0 / 0 | fixture / — | dispatch_uncertain | active, original thread |
| Hard exit with valid ACK before local bind | 0 / 0 | 1 / 1 | 0 / 0 | fixture / — | dispatch_uncertain | active, original thread |
| Local binding COMMIT failure | 0 / 0 | 1 / 1 | 0 / 0 | fixture / — | dispatch_uncertain | active, original thread |
| Hard exit after bind, then re-claim exact ID | 0 / 0 | 1 / 1 | 0 / 0 → 1 / 1 | fixture / turn-1 | completed after existing callback | active, original thread |
| Proven local preflight failure | 0 / 0 | 0 / 0 | 0 / 0 | fixture / — | failed | active, original thread |
| Timeout after creation | 0 / 0 | 1 / 1 | 0 / 0 | fixture / — | dispatch_uncertain | active, original thread |
| Connection reset before fake allocation | 0 / 0 | 1 / 0 | 0 / 0 | fixture / — | dispatch_uncertain | active, original thread |
| RPC rejection, false no-send signal, malformed ACK | 0 / 0 | 1 / 1 | 0 / 0 | fixture / — | dispatch_uncertain | active, original thread |
| First event before valid ACK | 0 / 0 | 1 / 1 | 1 / 0 | fixture / turn-1 | in_progress after binding | active, original thread |
| First event, then ACK lost | 0 / 0 | 1 / 1 | 1 / 0 | fixture / — | dispatch_uncertain | active, original thread |
| Remote completion, then ACK lost | 0 / 0 | 1 / 1 | 1 / 1 | fixture / — | dispatch_uncertain | active, original thread |
| Delayed ACK and final event after lease expiry, with and without a new owner | 0 / 0 | 1 / 1 | 1 / 1 | fixture / — | dispatch_uncertain | active, original thread |
| Failed renewal, cancellation suppressed by transport returning ACK | 0 / 0 | 1 / 1 | 0 / 0 | fixture / — | dispatch_uncertain | active, original thread |
| Concurrent recovery workers, repeats and max-attempt scans | 0 / 0 | 1 / 1 | 0 / 0 | fixture / — | dispatch_uncertain | active, original thread |
| Actual runtime start/close with historical unbound marker | 0 / 0 | 1 / 1 | 0 / 0 | fixture / — | dispatch_uncertain | active, original thread |
| Response thread or client identity mismatch | 0 / 0 | 1 / 1 | 0 / 0 | fixture / — | dispatch_uncertain | active, original thread |
| Input digest mismatch before dispatch | 0 / 0 | 0 / 0 | 0 / 0 | fixture / — | failed | active, original thread |
| Input, model or session thread changed before ACK commit | 0 / 0 | 1 / 1 | 0 / 0 | original job thread / — | dispatch_uncertain | active, preserves independently changed values |
| Job thread mismatch before intent | 0 / 0 | 0 / 0 | 0 / 0 | stale fixture job thread / — | failed | active, original thread |
| AI thread ambiguity, before or after its quarantine | 0 / 0 | 0 / 0 | 0 / 0 | — / — | AI dispatch_uncertain | active, unbound |

Recovery for unknown outcomes conducts zero `thread/resume` lookups, including when the fixture knows the remote completed the turn. Existing bound recovery conducts one lookup using the same ID and never sends a second `turn/start`. All fixtures use synthetic data and a fake transport.

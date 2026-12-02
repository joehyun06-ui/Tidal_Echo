# GM-02AL Native automatic completion capability ceiling

AK event reconciliation, AKR snapshot reconciliation and AKV upstream qualification are BLOCKED. Native automatic completion stays disabled and production stays on HOLD. GM-00C and GM-01B retain independent gates.

## Provider boundary

| Proven capabilities | BLOCKED_BY_UPSTREAM_CAPABILITY |
| --- | --- |
| Worker claim generation, lease and takeover fencing | Authoritative event continuity, detectable gaps and complete cross-reconnect replay |
| Ambiguous thread/start and turn/start fail closed | Authoritative terminal snapshots and reconstruction of final results |
| Bound thread, turn, session and transport epoch identity fences | Automatic Native completion, reliable automatic reconciliation and callback advancement |
| Stale owner rejection and isolation of uncertain dispatch | Lifecycle advancement based on Native completion evidence |
| Realtime advisory progress and temporary inbox | |

The writer gate is independent of process state and deployment flags. `0.160.0`, `0.161.0`, `0.171.0` and `0.173.0` are `NOT_QUALIFIED` because each reproduced C1. Unknown versions are also `NOT_QUALIFIED`. An independent qualification can record `QUALIFIED_FOR_REVALIDATION` for a fixed version that meets an authoritative contract. That state permits rerunning AK or AKR while the automatic writer gate stays closed.

An event contract requires stable event identity, gap detection, durable portable replay cursors and terminal continuity. A snapshot or final-result contract requires a bound thread/turn query, complete terminal payload, stable item identity and ordering, explicit completeness including detection of a missing final item, and deterministic results across restarts.

## C1 and rejected evidence

A completed turn can have an earlier and a true final answer. Removing the true final item from persisted history still allows Codex to return `completed`, `itemsView=full`, `nextCursor=null` and the earlier `final_answer`. The pinned-binary contract test retains the negative experiment. The AL regression feeds that shape through the bound-turn worker and checks for an uncertainty hold and zero completion writes. Rerun C1 before any version qualification.

These inputs cannot authorize completion individually or together.

- Terminal notification, `completed`, full items view, and exhausted pagination.
- Earlier or multiple `final_answer` items, and a final-looking item on the current page.
- Repeated identical snapshots and identical results after restart.
- Normal-looking realtime, a gap, reconnect, or `thread/realtime/list` coverage of `ready`.
- Historical `thread/resume` data, a terminal timeline projection, a cached answer, and legacy callback evidence.

## Write and recovery boundaries

- Worker inbox and realtime progress retain advisory behavior. The existing fenced history observer can write an uncertainty hold. The legacy pending and completed writer helpers reject advancement.
- Recovery parks eligible legacy `callback_pending` rows using the active claim and the existing unique thread/turn and session binding checks. Parking requires zero remote reads. A stale claim, expired lease or replaced binding cannot write the hold. The status endpoint projects legacy pending and the durable hold as `dispatch_uncertain` with unavailable completion evidence and a manual reconciliation requirement.
- Legacy relay scheduling, direct canonical reply helper, installed relay adapter and base outbound reply paths reject Native completion. A stream that has ever carried Native metadata retains that classification through its terminal chunk. Existing generic and Telegram paths retain their handling for non-Native replies.
- Legacy canary recovery cannot rearm a failed turn. A pre-existing Native reply cannot advance continuation success. Runtime observation grants no switch permission and provides no completion or consumption receipt. API completion semantics are unchanged.

There is no fallback from missing event evidence to guessed history, assistant text, cached output or old completion state. No persistence schema, admission transaction, Codex version or deployment setting changes are required.

Reopen qualification only when an upstream version has repeatable schema, source and runtime evidence for an authoritative contract. Continue holding Native automatic completion through AK or AKR revalidation.

# GM-02AK bound-turn event and reconnect audit

**BLOCKED at upstream event continuity.** The fixed parent is AJ #323 at
`e79099dda7d5106f9cc6bf67783daf7d8a7c6d30` with tree
`82183568bf3d5bacd914c8f8be7ad8eb7cafd1bc`. All 15 capability flags remain
false. Production HOLD. GM-00C and GM-01B retain independent gates.

## Evidence from Codex CLI 0.160.0

Generated offline with the dependency pinned by this repository and a temporary
isolated home. The official [App Server protocol documentation](https://learn.chatgpt.com/docs/app-server)
also describes the notification and JSON-RPC response surfaces separately.

| Wire object | Evidence available | Event reconciliation consequence |
| --- | --- | --- |
| `turn/started`, `turn/completed` | `threadId` and `turn`, whose fields include turn ID and status | Identifies a turn and an observation of its status. Completeness of the notification stream remains unknown. |
| `item/started`, `item/completed` | Thread, turn, item and lifecycle timestamp | Identifies the item and observed lifecycle phase. |
| `item/agentMessage/delta` | Thread, turn, item ID and delta | Identical delta strings can be legitimate separate chunks. A payload digest would collapse them with a duplicate delivery. |
| Server notification envelope | Optional `emittedAtMs` | A timestamp supplies neither delivery identity nor a contiguous position. |
| `thread/resume.initialTurnsPage` | A `thread/turns/list` page, requested by this runtime with a bounded summary view | Fresh history observation after subscribing. |
| `thread/turns/list.cursor` | Opaque pagination cursor after the last **turn** in a page | Cannot resume from an acknowledged event or prove that missing notifications were replayed. |
| Shared transport `connection_epoch` | Process-local owner generation, with changes on startup and teardown | Fences obsolete process observations. It carries no remote event position or gap evidence. |

The existing bounded inbox can evict notifications. The provider can also send a
terminal observation after subscription changes while earlier notifications are
unavailable. The existing bound-turn completion paths consume a terminal
notification or correlated history snapshot. Those paths can still reach
`callback_pending` without proof of contiguous event delivery. That is the
specific **open AK gate**. A durable event ledger or completed receipt based on
fabricated upstream fields would not close it.

## Partial hardening

- Stamp observations with the locally current App Server epoch at projection.
  Stop fan-out when the source owner or epoch changes. Filter queued observations
  against the current epoch at consumption and check again before acting.
- Apply thread filtering to the reliable worker as well as the base worker. An
  incomplete identity is discarded. A buffered pre-ACK observation can only
  reach existing lifecycle code under the exact durable thread and turn binding.
- Before acting on an asynchronous notification or history result, verify the
  local worker has not lost renewal or been canceled. The native transition
  rechecks claim generation, lease and the current active session, thread,
  workspace and exact already-bound turn in the same write transaction.
- Tests use synthetic, already-bound turns and a separate SQLite fake upstream.
  They check wrong thread/turn/session, incomplete identity, epoch rollover
  during queue wait and before promotion, lease expiry and takeover, and a
  history result that arrives after renewal failure despite an unexpired SQL
  lease. The fake asserts zero thread/start calls, new threads, turn/start calls
  and new turns in every AK fixture.

Native schema, AE/AF receipt SQL and AG admission remain unchanged. AH ownership
and AI/AJ dispatch ambiguity quarantine are preserved. This draft adds no durable
event acceptance, reconciliation cursor, replay writer or completion receipt.
Closing AK requires a verified upstream or broker contract with stable per-event
identity, gap-detectable ordering, resumable positions and end-of-stream evidence.
If the proposed authority is a complete terminal snapshot instead, its
completeness and permitted progression must be reviewed as a separate contract.

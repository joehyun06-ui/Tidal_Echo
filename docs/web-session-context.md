# Web conversation context · contract v1

The P3 production entrypoint exposes authenticated `GET` and `PATCH /app/sessions/{id}/context`, forwarding to the existing internal loop authority. Responses are private/no-store. Missing, deleted or invalid sessions cannot read or update settings. No MCP, memory or provider permission is added.

PATCH is a full replacement `{revision, config}`. GET returns `{ok, contract_version: 1, root_id, revision, updated_at, config}`. Revision 0 means defaults; concurrent/stale saves return 409 without overwriting. Validation failures return 400. There is no automatic write retry.

`config` has three boolean switches: `state_enabled`, `relationship_enabled`, `time_enabled` (default true), plus these strings (default empty):

| Fields | Maximum characters |
| --- | --- |
| user_name, assistant_name, mode, timezone | 80 each |
| relationship, tone, avoid | 500 each |
| recent, project, agreements | 1000 each |

Timezone is an IANA zone; blank uses the sending device's `/app/send.timezone`, with UTC as the fallback. The server supplies its receive time, corresponding local time/offset, the previous selected-history message time/role, and nonnegative elapsed seconds. Missing or invalid prior timestamps do not produce invented intervals. DST uses zoneinfo. This is timing context, not a sleep/emotion inference.

Settings live in the additive `web_session_context` table in the existing relay SQLite database. Message alternatives resolve to the visible conversation root. Explicit branches copy once and then diverge; replaying a fork never overwrites the branch's edits. Conversation deletion purges its settings in the existing message-purge transaction; independent branches retain their copy.

The P3 relay freezes enabled settings and server time into trusted canonical message metadata `web_context_v1` before dispatch. Raw message text is untouched; values in disabled sections are omitted (null). Editing settings while a response is running applies to later accepted messages. API input gets one current user-background message immediately before the raw user input; existing persona/history/image handling remains. Codex's canonical input includes the same background before the current text, and its existing input digest covers that frozen background and images. Its persona hash, account/model/session gates, RPC allowlist and tool isolation remain unchanged.

Old messages without a snapshot preserve their original protocol and digest. New snapshots explicitly replace earlier configuration hints, including when disabled; previously sent context can remain in provider conversation history. This does not erase chat history, promise provider-side forgetting, or write these settings into long-term memory. New independent conversations start with defaults; cross-window continuation packs are a later checklist item.

Verification uses isolated SQLite, synthetic messages, fake Codex transport and the real P3 relay against a synthetic API model. No production account inference is needed.

## Compact rendering for new Web messages

The settings HTTP contract and metadata key stay unchanged. New frozen
snapshots carry internal version 2. Its one offset-aware local timestamp uses
second precision. The zone, previous speaker and nonnegative elapsed seconds
are retained when available. Exact timestamps stay on the original messages.
An empty settings block explicitly clears earlier preferences. A v1 snapshot
still renders byte for byte with the original JSON order and wording, including
for queued jobs and recording checks. Deploy the reader and writer together.
If reverting the writer, keep the v2 reader for already admitted messages.

The API places populated or reset preferences in a user message after the
persona and before history. Timing, handoff, trace hints and the current
question stay at the end. With no history the two context parts can share
one message. This offers a stable prefix without elevating the user's role.
Cache admission remains under provider control.

API rolling excerpts operate only on the existing visible history slice.
Above 32,000 plain-text characters they shorten older long messages first.
They keep speaker and order, both ends and at most one matching middle
passage per shortened message. Gaps are marked. Matches use literal terms
from the first 512 characters of the current question. The newest four
messages, image parts, current input, persona and handoff are protected.
The target is soft and excludes images. It is not a token limit. Original
messages and stored memories are untouched. Removed passages can contain
important information. No extra lookup beyond history_n or generation is
performed. A zero history setting still yields zero historical messages.
Only the number of excerpts goes in the answer's public process evidence.

Codex retains its native thread. On resume, at most three consecutive
plain-text turns can refer to a matching full preference block on the native
page. Local completed jobs, session and thread binding, turn and client IDs,
visible Web inputs and the exact rendered anchor must agree. Require a
correlated latest observation with headroom. A compaction, uncertain receipt,
changed preference, recording, image, or unavailable evidence restores the
full block. The canonical digest always covers the full frozen input.
No extra RPC, automatic compaction, persistent memory write or new thread
is required. The existing time and trace behavior remains turn-local.

### Synthetic checks

Run python -m unittest backend.tests.test_web_prompt_budget
backend.tests.test_web_context_budget backend.tests.test_codex_image_deletion_native
from the repository root. Native tests use the pinned App Server with a
loopback provider. For size comparisons, count text with o200k_base,
excluding chat framing, tools, images and provider-maintained thread history.
With a two-token greeting, default settings, an Asia/Singapore clock and
a 30-second gap, the Codex text added in one turn fell from 233 to 76
tokens. Disabling all three sections changed 148 to 37. These measurements
do not estimate subscription quota, billing, or actual cache hits.

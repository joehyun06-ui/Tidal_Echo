# GM-02AA · API Web durable admission

The HTTP candidate is disabled by default. An explicit trusted call to
`backend.session_lifecycle_http_api_runtime.install(relay)` enables it on a
relay with API generation controls installed. The loop must advertise AA
support on its authenticated read-only API session projection. AA uses that
projection to verify the session's API provider and fails closed if the loop,
provider or relay database is unavailable. Legacy Web, Codex and other
channel admission continue through their existing paths.

## HTTP contract

Send `POST /app/send` with a single `Authorization: Bearer …` header,
`X-GM02-Protocol: private-api-runtime-admission-v1` and an
`Idempotency-Key` of 1–128 safe ASCII ID characters. The candidate rejects query
credentials and duplicate protocol, authorization or idempotency headers. Use
a JSON object of at most 512 KiB with an explicit `api_session`. If provided,
`session_id` must agree. Supply text or attachments using the existing Web
metadata format. Text is trimmed and bounded to 64,000 characters. The
optional `timezone` and `client_request_id` are included in request identity.
`client_request_id` is still only history/SSE correlation.

The response remains `{"id": canonical_message_id}`. Retry a lost response
with the same idempotency key and normalized body. A changed request or
inconsistent canonical receipt evidence yields HTTP 409. A distinct key
represents a distinct send and remains subject to the per-session busy rule,
closed-session rule and 32-active-job limit.

## SQL state and restart boundary

One relay SQLite `BEGIN IMMEDIATE` commits the canonical message, queued
generation and `gm02aa_api_admission_receipts` row. The receipt contains IDs,
the canonical request digest, creation time and version. The first successful
admission creates the receipt table in that same transaction. Text and attachment
metadata remain in the canonical message. Replay checks the original message
and generation against the receipt before reusing the message through the
normal dispatch and SSE seam. Group cleanup recognizes the exact receipt
schema and preserves the receipt. Replay after cleanup fails closed when the
canonical message or job is gone. The loop uses the existing canonical message
ID and only a successful queued-to-running claim can schedule its task.
Repeated fan-out or delivery does not create a second SQL admission.

| State | Durable meaning |
| --- | --- |
| queued | Canonical admission committed and the loop has yet to claim the job. |
| running | The loop committed its claim. Provider execution may be pending, in flight, or uncertain. |
| stopping | Local cancellation was requested. The upstream outcome is uncertain. |

The API generation status GET opens the relay SQLite database in read-only
mode. A queued row older than 45 seconds is projected as failed with
`api_dispatch_not_started` and a deterministic effective end timestamp. The
underlying row remains queued until explicit mutation or startup
terminalization. Claim and stop persist expiry before applying their own state
transitions. If the generation table is missing, GET returns no generation
and leaves schema creation to initialization.

Startup terminalization marks abandoned queued, running and stopping rows
failed with `api_process_restarted`. Only prior running/stopping rows set
`upstream_result_unknown` true. Terminal rows are preserved across repeated
startup. There is no startup redispatch. A recorded model identifies the
local route that was selected for an attempt. Provider acceptance and model
consumption remain unverified. A reply and terminal generation state commit
in the same SQLite transaction. Late finish is a no-op and duplicate
notification reads the same reply.

## Writer inventory

| Surface | Storage | Boundary |
| --- | --- | --- |
| AA Web API send | Relay SQLite | An installed AA candidate binds canonical admission and a receipt in one transaction. |
| API generation status GET | Relay SQLite | Read-only projection, including expired queued state. |
| Claim, route, finish, stop, notification and startup terminalization | Relay SQLite | Existing SQL runtime transitions. Finish commits reply and terminal state together. |
| Provider dispatch and model consumption | Provider transport | Acceptance and outcomes need separate evidence at the real call seam. |
| Legacy Web send, Telegram, voice, call and autonomous wake | Existing channel stores and transports | Keep current entrypoints and semantics. Their writers require separate review. |
| Codex generation and session state | Native/Codex stores | Separate authority and recovery boundary. |
| External cleanup and direct Python or SQLite writers | Relay DB, native stores, files and ledger | Outside AA admission and need their own integration and evidence. |

Production remains on HOLD. All existing capability flags remain false.

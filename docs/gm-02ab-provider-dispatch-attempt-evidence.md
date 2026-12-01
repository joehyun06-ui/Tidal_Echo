# GM-02AB · Per-provider-send attempt evidence

AB is opt-in through a trusted `ProviderAttemptStore` passed to
`ApiWebRuntime(..., provider_attempts=store)`. Use the same canonical relay
SQLite database and provide a stable, server-owned identity key of at least
32 bytes. The default runtime creates no attempt schema. Enabling AB does
not require a usage collector.

The four ordinary POST helpers and the MCP round-trip helper allocate
independent attempts. The primary key is the canonical message ID plus the
one-based, increasing send index. An ordinary safe fallback and each MCP
model round each get a new row. A tool invocation is outside the provider
POST boundary. An earlier completed provider round remains completed even
if tool invocation or a later round fails.

## State and process boundaries

| State | Durable evidence |
| --- | --- |
| `prepared` | The attempt exists. Its send barrier remains uncrossed. |
| `dispatching` | The local send barrier committed. The request may or may not have left the process. |
| `response_received` | HTTP status and receipt time committed before reading the response body. |
| `completed` | The helper finished validating a complete successful response. |
| `explicit_failed` | The existing provider response classifier established an explicit rejection. The existing safe-fallback classification is retained. |
| `uncertain` | The send barrier committed and evidence is insufficient to classify the result as complete or explicitly rejected. |
| `not_sent` | This individual attempt stopped before crossing the durable send barrier. |

The prepared insert and dispatching transition commit separately. The call
to HTTPX follows the dispatching commit. Once that barrier is crossed, all
transport exceptions and local cancellation are conservative. A 408, 429,
5xx, broken stream or malformed successful-status response is uncertain.
Response failure categories are fixed and transition writes verify the
expected prior state. Terminal rows and timestamps are immutable.

An explicitly enabled runtime initializes the existing generation store
and the AB schema, terminalizes prior-epoch attempts, then applies existing
generation and MCP startup cleanup. Prior prepared rows become `not_sent`.
Prior dispatching and response-received rows become `uncertain`. Terminal
rows are kept as recorded. Startup makes no provider calls.

Attempt and generation outcomes are separate. A generation may restart from
running to failed with upstream result unknown while a specific prepared
attempt becomes `not_sent`. A generation may also fail at startup while one
or more response-validated attempts remain completed. A completed attempt
contains no reply body, and startup cannot reconstruct a reply from it.
An earlier tool effect or completed attempt is another reason why
`not_sent` does not authorize replay of the generation.

## Stored evidence and boundaries

The table stores bounded IDs, a validated requested-model name, endpoint
protocol, surface, timestamps, HTTP status and fixed state/error categories.
The route fingerprint is an HMAC with domain
`gm02ab-provider-route-v1` over URL, key, requested model and protocol. Raw
routes, credentials, prompts, tool inputs/outputs and provider bodies stay
outside this table. Opted-in route logs keep the fixed category and HTTP
status and omit provider-supplied error identifiers. The optional
provider-reported model is omitted.
`api_web_generations.model` continues to mean local route selection.

Internal inspection opens SQLite in `mode=ro` with `query_only`, returns
immutable rows ordered by attempt index, and returns no rows on a missing
table. The public generation response exposes no attempt fields. API group
cleanup recognizes the exact AB schema and retains attempts after their
canonical message and generation are removed. There is no foreign key
cascade.

AB evidence writes are required in the opted-in path. A pre-barrier write
failure blocks the provider call. A post-barrier evidence failure returns
uncertainty and leaves the last durable state for startup terminalization.
Usage-ledger failures remain independent. The existing fallback policy and
MCP tool policy stay in force. No new upstream headers, retries or
cancellation API are used.

Loopback tests and real process exits verify the local SQL evidence and
wire boundary. Production provider delivery, model consumption and tool
side effects remain outside this proof. All existing capability flags stay
false and production remains on HOLD.

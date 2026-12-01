# GM-02AC · Provider-returned response evidence

Enable AC explicitly with
`ProviderAttemptStore(relay_db, identity_key=key, response_evidence=True)`
and pass the store to the API Web runtime. The default remains AB-only.
The AB table definition and existing attempt states are unchanged. The
provider's body-reported model and response ID are recorded in
`gm02ac_api_provider_response_evidence`, keyed by the same canonical message
ID and attempt index. The AB requested model and local generation route
remain separate.

| Status | Meaning for the completed response |
| --- | --- |
| `absent` | Neither identity field was observed in a qualifying response. |
| `partial` | One safe field was observed. |
| `observed` | Both safe fields were observed and agree across repeated values. |
| `invalid` | At least one supplied identity field was unsafe or out of bounds. |
| `conflict` | Multiple different safe values occurred for an identity field. |

Invalid and conflicting evidence contains no identity values. A conflict
among safe values takes precedence over invalid input. Identical repeats
are accepted. The accumulator holds at most the first safe model and
response ID, and writes to SQLite only at completion. Model aliases can
contain Unicode. Response IDs use a bounded printable ASCII identifier
syntax, with a namespace label required for longer IDs. Credential-like
strings, route credentials and URLs are excluded. Requests, response bodies,
tool data, usage data and response headers are outside this schema.

Chat reads the JSON response identity or each validated SSE chunk. Responses
reads JSON identity when the body declares completion. A compatible JSON
Responses result accepted by AB with omitted `status` keeps its business
success and receives `absent` companion evidence. For Responses SSE,
identity comes from the nested `response` object on completion and can be
checked against nested identity on earlier lifecycle events. Generic event
IDs and HTTP tracing headers are outside the evidence contract. Every
completed MCP provider round receives its own row, including rounds that
precede a failing or uncertain tool invocation.

A `BEGIN IMMEDIATE` transaction checks the exact AB predecessor, inserts
the companion, applies the AB completion CAS and commits the pair. Any
companion or completion write failure leaves the AB attempt at its prior
durable state. The runtime returns uncertainty without a resend. Startup
terminalizes nonterminal AB attempts and leaves AC rows alone. A crash
after the paired commit preserves both records even if the generation has
yet to write its reply. A crash before the transaction leaves no AC row.
API group deletion validates the exact schema and preserves both records.

The internal read path uses read-only SQLite and immutable projections.
Ordinary generation status, canonical messages and reply metadata contain
no AC fields. Missing, invalid, conflicting or mismatched identity does
not change the provider's existing business success or fallback rules.
The usage collector remains optional and independent of the completion
transaction. Safe returned model values still flow to its existing pricing
rules. In AC mode unsafe identity values are withheld from the collector
so reflected credentials cannot be persisted through that observation.

Loopback testing establishes receipt of provider-supplied metadata in a
complete response. Internal serving model, exactly-once delivery and
upstream idempotency require separate evidence. No new provider request
headers are sent. All capability flags remain false. Production HOLD.

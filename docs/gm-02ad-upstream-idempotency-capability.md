# GM-02AD · Upstream inference idempotency capability

The current inference configuration has no authoritative endpoint-specific
idempotency contract. The server-owned contract registry is empty.
`chat_completions_inference_idempotency` and
`responses_inference_idempotency` are both `unverified`. The same conclusion
applies to direct OpenAI-style routes and OpenAI-compatible gateways under
this configuration.

| Surface | Exact inference path below its configured base | Protocol | Idempotency | `safe_retry_uncertain` |
| --- | --- | --- | --- | --- |
| Ordinary chat, streaming and non-streaming | `/chat/completions` | chat | unverified | false |
| Ordinary responses, streaming and non-streaming | `/responses` | responses | unverified | false |
| MCP chat round | `/chat/completions` | chat | unverified | false |
| MCP responses round | `/responses` | responses | unverified | false |
| Each ordinary fallback route | Path for that route's protocol | chat or responses | unverified | false |

## Contract review and matching

A trusted `ProviderInferenceCapability` records provider identity, the
normalized HTTPS base and exact inference path, protocol, HTTP method,
review date, evidence source class and reference, and capability revision.
It requires an explicit header name, key format and length, scope and
retention, same-body replay, changed-body and in-flight behavior,
lost-response retry conditions, response and conflict semantics, and
streaming applicability. A reviewed provider document or agreement for the
exact endpoint is the authoritative source. Constructor validation checks
the completeness and form of reviewed inputs. The reviewer establishes
authenticity and applicability before trusted code supplies the contract.

Matching uses the exact normalized base, protocol, path and method.
Normalization folds host case and the default HTTPS port, removes trailing
base slashes as the existing send code does, and preserves the base path's
case and nondefault ports. Ambiguous endpoint forms, credentials in the
authority, wildcards, query and fragment components are rejected. Unmatched
or ambiguous contracts and streaming outside a contract's coverage resolve
to `unverified`. Model names, provider IDs, compatibility styles and usage
ledger dialects have no authority in this decision. Browser provider
settings remain scoped to URL, key and model.

Inspection returns only an immutable status projection. A synthetic
verified contract can demonstrate exact matching in tests while
`safe_retry_uncertain` remains false. Runtime sends have no capability
activation path. They add only application authorization and content type
headers, and retain the existing request bodies. There is no public
capability API or capability database table.

## External evidence

Reviewed on 2026-12-02. OpenAI's create references for Chat Completions and
Responses did not supply the full server deduplication contract required
here, including exact replay, retention, conflict and streaming behavior.
OpenAI's API overview describes request IDs for debugging and support
correlation. The Ruby SDK reference separately describes client retry
behavior. This audit leaves both inference endpoints `unverified`.
[Create chat completion](https://developers.openai.com/api/reference/resources/chat/subresources/completions/methods/create)
· [Create a response](https://developers.openai.com/api/reference/resources/responses/methods/create)
· [OpenAI API overview](https://developers.openai.com/api/reference/overview#debugging-requests)
· [OpenAI Ruby SDK](https://developers.openai.com/api/reference/ruby)

Stripe's API v1 documents a separate `Idempotency-Key` contract for its POST
surface, with result replay, parameter conflict handling and retention
rules. Its scope is Stripe API v1. The review result for current inference
routes remains `unverified`.
[Stripe idempotent requests](https://docs.stripe.com/api/idempotent_requests)

## Identity and retry boundaries

| Identity | Scope |
| --- | --- |
| AA admission `Idempotency-Key` | Local API Web admission of the same request |
| AB provider attempt identity | One local durable provider-send attempt |
| AC provider response identity | Body-reported ID from that completed attempt |
| Provider tracing ID | Request correlation, such as `x-request-id` or `request-id` |
| Future upstream inference idempotency key | Only the verified replay scope of its upstream endpoint contract |

An AC response ID or matching reported model leaves upstream deduplication
and actual serving-model consumption unverified. AB `not_sent` only
describes that attempt's local send barrier. Earlier attempts and MCP tool
effects remain independent. An AB `uncertain` attempt has no automatic
resend after timeout, rate limiting, server error, interrupted or malformed
response, process restart or cancellation. MCP uncertainty also leaves
earlier rounds and tool executions intact. Existing safe fallback follows
the established explicit provider rejection classifier.

All capability flags remain false, including
`upstream_idempotency_supported`, `runtime_dispatch_supported`,
`runtime_consumption_verified`, `runtime_selection_confirmed` and
`automatic_recovery_supported`. Production HOLD. GM-00C and GM-01B stay
independently gated.

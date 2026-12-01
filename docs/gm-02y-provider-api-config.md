# GM-02Y provider API config candidate

Y covers `POST /app/provider/api/config` and the matching
`POST /loop/provider/api/config`. The candidate is off until trusted code
installs a `ProviderApiConfigHttpFixture` with an enabled
`PrivateProviderApiConfig`, explicit packet and ConfigWriter authorization, a
stable principal and auth context, and a session lock. Install it on the serving
loop app, including when the app is the provider guard. The HTTP routes do not
construct this fixture from deployment settings.

With the X cutover fence enabled, a request without a candidate protocol
receives HTTP 409 `gm02_candidate_required` at both relay and loop. A candidate
with no installed fixture receives HTTP 503 `unavailable`. With the fence off,
ordinary POST follows the former provider settings behavior. GET continues to
return only `url`, `model`, `has_key` and `scope`.

## Explicit request protocol

Use `X-GM02-Protocol: private-provider-api-config-v1`, a stable
`Idempotency-Key`, and `X-GM02-Phase`. The relay admits one Bearer header and
rejects query-token authentication for the candidate. It sends a bounded POST
to a fixed loopback route using its own Y-derived internal credential. The
loop checks that credential before packet I/O. The packet store and config
command guard authorize each use separately.

| Phase | Additional header | Request body | Result |
| --- | --- | --- | --- |
| `prepare` | `X-GM02-Created-At`, fixed UTC timestamp | Required `url` and `model`, optional `key`. Omitted, null and empty key request reuse. | Private packet reference only |
| `execute` | `X-GM02-Packet-SHA` | Fresh replace requires only `{"key":"<same key>"}`. Reuse requires zero bytes. An existing replace attempt can be queried or resumed with zero bytes. | Fixed command outcome |
| `recover` | `X-GM02-Packet-SHA` | Zero bytes in every mode | Existing attempt outcome, or `absent` |

URL and model validation use the provider settings rules. A reuse request
requires exactly one effective route at the same normalized URL with a usable
previous key. This includes the existing environment fallback when there is no
configured effective route. A different URL requires explicit replacement
material. Explicit replacement can rotate a key in place, change the URL, or
materialize a route in an already initialized private config fixture.

Prepare reads exact authority and records the original request as an immutable
private packet. It creates no ConfigWriter intent or publication stage. An
exact retry (including normalized URL, original timestamp and material mode)
returns the same reference even after another config writer commits. A changed
key, URL or model with the same request ID conflicts. Fresh execution checks
the original generation and config identity and will not inherit from a new
source. The route digest and the replacement material binding use separate
keyed domains. Reuse also verifies the inherited key matches the original
binding before constructing the target.

## Credential storage and recovery

Packet arguments and command parameters hold URL, model, material mode, keyed
material/route bindings, and command evidence. The packet has no key field.
The canonical journal's request column holds the ordinary ConfigWriter
identity and digest evidence. Neither stores the replacement key. Prepare
uses the submitted key transiently to build the original binding. The first
fresh replacement execute receives the original key again and compares the
keyed binding in constant time before a new intent can be created.

The final private `LOOP_CONFIG` and its existing owner-only
`.gm02c-stage-*` publication file contain the configured key. ConfigWriter
keeps its original file identity, durability and cleanup checks. HTTP
responses never expose material bindings, route digests, command digests,
raw credentials, or stage paths. Prepare, execute, and recover make no
provider calls.

| Interruption point | Zero-byte recovery behavior |
| --- | --- |
| Packet exists before any intent | Returns `absent`. Config, journal and stage remain untouched. |
| Intent reserved before stage exists | ConfigWriter rejects the original attempt. The packet cannot reconstruct the missing key or stage. |
| Stage attested before publication | Completes publication from the original private stage without any key resupply. |
| Target published before journal finalization | Accepts the exact target route and finalizes the original intent without any key resupply. |
| Original attempt already committed | Returns historical status and preserves the latest coordinated config, including later key rotations. |

A relay timeout produces `uncertain_upstream`. The client can explicitly
request recovery. The relay never retries the request body or initiates
recovery automatically.

## Remaining writers

Session context PATCH still writes the relay SQLite context revision directly
through `web_session_context.save`. API message admission, generation state,
and reply writes still use runtime storage paths. Codex model, retire and
native generation retain their existing native store. Upload and usage-ledger
cleanup remain separate. Direct Python and external SQLite/file writers remain
outside the HTTP ingress fence.

```text
cross_store_atomic = False
production_supported = False
all_writers_integrated = False
http_integrated = False
native_integrated = False
runtime_dispatch_supported = False
real_g3_verified = False
automatic_switch_ready = False
runtime_consumption_verified = False
external_cleanup_supported = False
g3_delete_supported = False
version_creation_integrated = False
runtime_selection_confirmed = False
automatic_recovery_supported = False
```

Production remains on HOLD. GM-00C and GM-01B retain their independent gates.

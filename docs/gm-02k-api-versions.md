# GM-02K API composite version creation

GM-02K is a default-off, in-process fixture candidate for API edit and
regenerate alternatives. The caller supplies the fixed allocation, the existing
session RLock, the canonical DB binding, and trusted authorization callbacks.
The legacy prepare, fork, finish and HTTP/UI callers retain their existing
behavior.

## Preparation

`prepare_api_version_creation` returns an immutable snapshot and a bounded
`version.create.api.v1` command. The snapshot binds the allocation, config
identity and generation, published API group, parent chain, stored selection,
source history, point and prompt keys, root context, target namespace and known
canonical task evidence. It exposes digests and identifiers without message
text. Existing canonical SQLite reads use read-only, query-only access. A
fixture where both version tables are absent can prepare its first alternative.
Partial and foreign version schemas fail closed.

Preflight and commit require authorization for creation, root use, source
history, target writes and group metadata. An initial selection also requires
root selection permission. Any change in the relevant source history, including
an append after the requested point, invalidates the plan. The candidate accepts
only a published API root and group. Active or uncertain jobs, closed members
and known unsupported task, tool or native references block creation.

An edit copies the history before the chosen input. A regenerate copies the
history before the preceding prompt. An eligible first-input edit can have an
empty prefix. A selected prompt with attachments is rejected. Earlier
attachments retain legacy historical references only. Copies have their final
branch origins, stable keys and optional display-only history usage when
inserted. Nested edits preserve the original logical root and record the direct
source as parent. The existing context lookup follows the edge to the root, so
the candidate creates no independent target context.

## Commit, publication and restart

Under the session RLock and common fixture gate, a single SQLite transaction
revalidates the preparation and commits the edge, annotated prefix, legacy
fork fingerprint, sealed creation proof, optional selection and coordinator
intent. The transaction also owns any necessary fixture DDL. With selection
disabled, a missing selection remains absent and an existing selection remains
exactly as stored.

After the canonical commit, the coordinator verifies the persisted target
effect and appends the fixed, inactive API row to the config. It reauthorizes the
request before publication and finalization. A response lost after finalization
can be replayed using the original allocation, snapshot and command. Recovery
after the canonical commit validates the persisted target and proof without
re-planning or re-copying source history. A damaged target or extra ingress
requires reconciliation. A filesystem error or authorization revocation can
leave the original effect pending. The candidate preserves that effect for
recovery.

The interval between SQLite commit and JSON publication is visible to canonical
readers. An edge or stored selection can name the target before the config row
exists. A writer outside the common gate can reach that target. Verification
before publication and again before finalization detects known changes, with
no cross-store atomic visibility guarantee.

## Boundaries

A completed target is available to the GM-02J selector with its annotations
already present. The receipt covers canonical version creation and config
publication. Model execution, runtime selection, consumption and production
readiness remain unverified.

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
```

GM-00C and GM-01B remain independently gated. Production HOLD remains in force.

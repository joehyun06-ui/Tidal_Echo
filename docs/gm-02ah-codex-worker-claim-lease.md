# GM-02AH Codex worker claim generation and lease fencing

The functional parent is #317 at `2b0ad2cea0ea96d810ab1d70b62981007d74610c`.

## Ownership contract

Each worker tick tries a recovery claim before a normal claim. SQLite serializes
claim transactions. A normal claim grants the next `attempt_count`, and a
recovery claim grants the next `recovery_count`. Both counters and the job ID
form the immutable internal claim generation. The claim snapshot carries that
identity outside its row mapping.

A live processing lease protects the job from both reclamation and the
`max_attempts` sweep. The sweep may terminalize exhausted queued jobs and
expired or unleased processing jobs. An expired eligible processing job below
the limit can be claimed again. Recovery uses its existing statuses and has
a separate counter and no new attempt limit. The existing running sibling gate
still applies to normal claims.

Lease comparison uses canonical UTC ISO timestamps. A deadline equal to the
current time is valid. Claimers accept a null deadline or a strictly earlier
well-formed deadline. A malformed persisted deadline prevents claim, renewal
and worker mutation for that job.

## Renewal and handoff

Production leases are 180 seconds with renewal every 60 seconds. The worker
constructor can inject a test interval at most one third of the lease. The
renewal transaction matches the job ID and both counters, checks that the job
is running and its lease is still live, then extends only `lease_until`.
A time sample is taken after acquiring the write lock. Renewal uses an
existing-file SQLite open with a bounded write-lock wait.

The heartbeat covers normal processing and recovery, including an in-progress
turn wait or a pending callback. The current owner keeps its lease when
reconciliation advances to either state. A completed or failed transition
clears the lease. Existing requeue and uncertain-dispatch transitions give up
ownership. A callback attempt that returns without an accepted message ID
explicitly gives up its pending lease so a later recovery claim can proceed.
This handoff is guarded by the same claim generation.

An observed renewal failure cancels local claimed work and records only the
fixed internal event `codex_generation_lease_lost`. This path leaves the native
row alone. Normal shutdown cancels and awaits claimed work and its heartbeat.
An in-flight SQLite renewal is allowed to finish before heartbeat shutdown
returns. Process death stops renewal, so a replacement worker must wait for the
last committed deadline to expire.

## Fenced writes and scope

Every native write in the base, reliability, resubscription, and MCP worker
paths carries the original claim. A counter and live-lease check runs under
`BEGIN IMMEDIATE` in the same transaction as the business write. First-thread
provider binding validates ownership before either the session or job changes.
The worker also checks live ownership before existing reconciliation,
interruption and delivery calls. Remote calls already in flight can still
produce effects. The thread, turn and relay delivery contracts retain their
separate verification boundaries.

The native schema, indexes, and AE/AF receipt SQL stay byte-identical. AG
admission retains the existing enqueue transaction. Status and progress
publication use read-only SQLite connections. Stop remains an independent
control operation.

All fixed capability flags, including `upstream_idempotency_supported`, remain
`False`. Production stays on hold. GM-00C and GM-01B retain independent gates.

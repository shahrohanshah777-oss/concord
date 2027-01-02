# 11. A job that reads an older copy than one already seen tries again

Status: accepted

## Context

Concord never trusts a webhook's payload. It reads the record again, from the system that owns it
([ADR 2](0002-fetch-then-apply.md)). That assumes the read returns the newest state. Large services
answer reads from replicas, and a replica can lag behind for a moment. Neither HubSpot nor Microsoft
Graph promises read-after-write consistency for reading one record, so we can't rule this out.

The convergence test found what goes wrong ([bug 1](../bugs-found.md)). Reconciliation sees from the
list of all deals that one has changed, and queues a job to repair it. The job reads the deal from a
lagging copy, gets the old state, finds nothing to do and finishes. The change was lost until the
next night, and if the same thing happened then, longer.

The nightly convergence run later found a second way ([bug 3](../bugs-found.md)). HubSpot's
`updatedAt` has milliseconds, and two edits can land in the same one. A lagging copy from between
them then carries the same version as the newest, so the version check above lets it through.

## Decision

- **A job can carry the lowest version it expects to read** (`jobs.min_version`). Reconciliation
  sets it to the version it saw in its scan, and the Lists change feed sets it to the version the feed
  reported.
- **If the record read is older, the job fails with a retryable error** and tries again with the
  usual backoff. After the usual number of attempts it goes to the DLQ, where an operator sees it.
- **Reconciliation also records what the record said at that version** (`jobs.seen_hash`, a hash
  of its deal id and canonical fields). A read of the same version that says something else may be
  the older copy, so it is tried again like one.
- **The last attempt takes such a read** and writes an `ambiguous_read_accepted` audit record. It can
  also be a later edit in the same millisecond, and no number of reads tells the two apart; a read
  that keeps saying the same thing over the retries' few minutes is most likely the newest. If it was
  the lagging copy after all, the next reconciliation finds the difference again.
- **Jobs that absorb others keep the highest version** any of them expected, with its hash.

## Consequences

- A repair or a change from the Lists feed can no longer be lost to a lagging read.
- A webhook from the CRM gives no version to expect. It has an `occurredAt`, but HubSpot doesn't say
  how that relates to the `updatedAt` we compare, so we don't use it. A change whose only job read a
  lagging copy is found by the next reconciliation instead.
- **Versions in Lists have whole seconds**, because Graph's `lastModifiedDateTime` has. A lagging read
  of an item that changed twice within one second has the same version as the newest. For a repair
  queued by reconciliation, the hash now catches that too; for a change from the feed, which reports
  versions and not content, nothing does. The eTag changes with every save, but it is opaque, so we
  don't compare it. The convergence test therefore still lets only the CRM simulator answer from a
  lagging copy.
- A repair whose record keeps answering with the seen version and other values takes its retries'
  few minutes before it is applied. That is the price of not applying a lagging copy at once.
- A record restored from a backup with an older version than a waiting job expects ends in the DLQ
  after its retries, rather than being applied silently.

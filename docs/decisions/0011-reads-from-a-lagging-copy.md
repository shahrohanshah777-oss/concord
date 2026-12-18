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

## Decision

- **A job can carry the lowest version it expects to read** (`jobs.min_version`). Reconciliation
  sets it to the version it saw in its scan, and the Lists change feed sets it to the version the feed
  reported.
- **If the record read is older, the job fails with a retryable error** and tries again with the
  usual backoff. After the usual number of attempts it goes to the DLQ, where an operator sees it.
- **Jobs that absorb others keep the highest version** any of them expected.

## Consequences

- A repair or a change from the Lists feed can no longer be lost to a lagging read.
- A webhook from the CRM gives no version to expect. It has an `occurredAt`, but HubSpot doesn't say
  how that relates to the `updatedAt` we compare, so we don't use it. A change whose only job read a
  lagging copy is found by the next reconciliation instead.
- **Versions in Lists have whole seconds**, because Graph's `lastModifiedDateTime` has. A lagging read
  of an item that changed twice within one second has the same version as the newest, and no version
  check can tell them apart. The eTag changes with every save, but it is opaque, so we don't compare
  it. The convergence test therefore lets only the CRM simulator answer from a lagging copy.
- A record restored from a backup with an older version than a waiting job expects ends in the DLQ
  after its retries, rather than being applied silently.

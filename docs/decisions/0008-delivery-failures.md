# 8. Tell apart a bad request, a busy system and an outage

Status: accepted

## Context

Calls fail for different reasons, and each needs a different answer. Retrying an invalid request is
pointless. Giving up on a valid one because the target was down for ten minutes loses an update.

## Decision

| What happened | Reaction | Uses up an attempt |
|---|---|---|
| 4xx, except 408 and 429 | Straight to the dead-letter queue | Yes |
| 5xx, 408, timeout, no connection | Retry with exponential backoff | Yes |
| 429, or 503 with `Retry-After` | Nobody calls that system until the time is over | No |
| Breaker open, or rate limit used up | The call isn't made; the work waits | No |

**Backoff** is a random time between 0 and 1, 2, 4 … 300 seconds, so that failed calls don't all
return at once. After 8 attempts the work goes to the dead-letter queue. All three numbers are
configurable.

**The rate limiter** is a token bucket per system, set below the documented limit. HubSpot's 429
[doesn't promise a `Retry-After`][hubspot], so without one we pause for 10 seconds, the length of its
window.

**The circuit breaker** opens after 5 failures in a row, for 10 seconds. One request then tests the
system. If it fails, the wait doubles, up to 5 minutes. Work that waits for an open breaker keeps its
attempts. Otherwise a ten-minute outage would move every pending write to the dead-letter queue, and
someone would have to replay them all by hand.

**Both are stored in Postgres.** The limits apply to Concord as a whole. Kept in memory, three workers
would send three times the allowed rate.

### The dead-letter queue

- An entry holds the event, the state we fetched, the planned write and every attempt.
- Each record has at most one open entry, which describes its latest failure. A record that stays
  broken fails with every event, and repeats would hide the other problems.
- **Replaying writes the deal's current values**, never the ones that failed. An old entry can't undo
  a newer change.
- After a write has been given up, later events for that record don't send it again. A person
  decides, or [reconciliation](0009-reconciliation.md) tries it once a night.
- **An entry closes itself when the same work succeeds later**, as `superseded`. A job always reads the
  current state and a write always carries all fields, so nothing is left to decide. What stays open
  is still broken.

## Consequences

- Each call costs two or three short database transactions. At the rates these APIs allow, that is
  negligible.
- During an outage, work can wait for as long as the outage lasts. The age of the oldest waiting
  write is what to alert on, not the size of the dead-letter queue.
- The breaker can't tell an outage from 5 unrelated server errors in a row. The cost of a wrong guess
  is a 10-second pause.
- Reads for a paused system wait as well, so changes made there arrive late but aren't lost.

[hubspot]: https://developers.hubspot.com/docs/developer-tooling/platform/usage-guidelines

# 1. Use Postgres as the job queue

Status: accepted

## Context

A webhook must be stored and its work queued before we answer 2xx, because after that the sender
considers it delivered and won't send it again. With a separate broker these are two writes to two
systems. A crash between them either loses the event or queues work for an event we never stored.

## Decision

The queue is the `jobs` table. Ingress inserts the `inbox` row and the `jobs` row in one
transaction, then answers. Workers claim jobs with `SELECT ... FOR UPDATE SKIP LOCKED`, so they never
wait for each other's rows.

A claim is a lease. It sets `claimed_until` and commits before any work starts, so no transaction
stays open during a network call. If the worker dies, the lease runs out and another worker takes
the job. A CHECK constraint makes a running job without a lease impossible.

## Consequences

- Storing an event and queueing its work either both happen or neither does.
- There is one stateful service to run, back up and reason about.
- A slow worker can outlive its lease and a second worker can start the same job. Delivery is
  therefore at least once, and every step has to be safe to repeat.
- Finished rows need pruning, and frequent updates create work for vacuum.
- Workers poll, which adds a little latency. `LISTEN/NOTIFY` can shorten it if measurements call
  for it.

## Alternatives

- **RabbitMQ, or Redis with a queue library:** higher throughput, but it brings back the two-system
  write. The usual fix is an outbox table in Postgres, which is most of this design plus a broker.
- **Holding a row lock for the whole job instead of a lease:** recovery after a crash is instant, but
  it keeps a transaction and a connection open through every slow API call.

We would move to a broker if the measured job rate came close to what Postgres can sustain, or if
other teams needed to consume the events.

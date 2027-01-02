# 17. The load test measures end-to-end lag in Postgres, and drives load with Locust

Status: accepted

## Context

CLAUDE.md asks for sustained throughput and end-to-end sync lag (p50, p95 and p99, from the webhook
being received to the last target confirming its write), with and without 10% injected faults, on
Rohan's machine, with k6 or Locust.

Neither tool sees the number that matters. A load tool measures its own requests: here, a person's
edit in the CRM simulator, which returns long before Lists and WordPress have the change. The lag
happens afterwards, inside Concord, and only Concord's database knows when each write was
confirmed.

## Decision

- **Locust drives the load; Postgres gives the lag.** Locust users change asking prices in the CRM
  simulator, each once a second, at 2 to 10 users. Afterwards `tests/load/run.py` reads, for every
  webhook received in the window, when Lists and WordPress confirmed a write carrying the change. A
  write carries it if it comes from the webhook's own job, from the job that absorbed it, or from a
  job created after the webhook arrived: Concord reads the record before writing (fetch-then-apply,
  [ADR 2](0002-fetch-then-apply.md)), so a later job's write includes the change. The lag is from
  receiving the webhook to the later of the two confirmations.
- **Locust over k6** because it is Python: the users reuse the CRM simulator's webhook signing and
  run from the repo's own environment, with nothing else to install. k6 would need its own binary
  and the signing rewritten in JavaScript.
- **The ingress is measured on its own**, with the worker stopped, by signed webhooks sent straight
  to it. Its answer time comes from its own histogram (`concord_webhook_seconds`), not from Locust:
  on a laptop where Locust shares the 4 CPUs with the stack, Locust's times include its own waiting.
- **Faults:** 10% of the CRM's and Lists' API calls fail (500 and 503), and Toxiproxy resets 10% of
  new connections to WordPress.
- **Each rate runs 60 seconds**, then the run waits until nothing is waiting, up to 15 minutes, and
  records how long that took. A rate whose backlog keeps growing shows up as a long drain.

## Consequences

- Throughput is bounded by the rate limits Concord keeps to, not by its own code: the CRM's
  documented 100 requests per 10 seconds, shared by every read the edits and their echoes cause.
  The numbers say where the lag starts to grow on this machine; a real HubSpot account with higher
  limits would move that point.
- The test runs against the running stack and leaves its 50 deals there; `make reset` removes them.
- The numbers are from one laptop, with the load generator on the same machine. They are a
  description of this setup, not a capacity promise.
- At 10 edits a second the result wasn't stable: in two of four runs without faults, a few writes
  to Lists arrived 12 to 14 minutes after the rest, while the other runs drained in under two
  minutes. The cause hasn't been found. The shape fits writes backing off after repeated failures;
  `run.py` records what is still waiting when a drain runs out of time, to tell that apart from work
  stuck in Concord.

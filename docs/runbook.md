# Runbook

What to do when Concord misbehaves. The first part starts from what you see; the second from what
is wrong. Each cause has an id, such as `target-auth-failing`, which the ops agent uses to name it
(`concord ask`).

Commands that change anything (`concord dlq replay`, `concord dlq discard`) are always run by a
person. The ops agent only proposes them.

## Alerts

Prometheus raises these (`ops/prometheus/alerts.yml`); the dashboard at http://localhost:3000 shows
the same metrics (`make obs`). Each alert leads to the section that says what to do.

| Alert | What it means | Go to |
|---|---|---|
| `ConcordWorkerDown` | The worker hasn't answered for 2 minutes: webhooks are still stored, but nothing is processed or delivered. | `docker compose ps` and the worker's logs; work resumes where it stopped once it runs |
| `ConcordDlqGrowing` | Open DLQ entries for one system rose in the last 15 minutes. | [The DLQ is growing](#the-dlq-is-growing) |
| `ConcordWritesWaiting` | A write has waited more than 5 minutes for its target. | [Writes are waiting](#writes-are-waiting-and-sync-lag-is-rising) |
| `ConcordSyncLagHigh` | p95 time from webhook to confirmed write above 60 s for 10 minutes. | [Writes are waiting](#writes-are-waiting-and-sync-lag-is-rising) |
| `ConcordBreakerStuckOpen` | A target's circuit breaker hasn't closed for 10 minutes. | [A circuit breaker stays open](#a-circuit-breaker-stays-open) |
| `ConcordReconcileDrift` | The nightly reconciliation found more than 10 differences of one kind in one system. | [Reconciliation finds drift](#reconciliation-finds-drift) |
| `ConcordReconcileIncomplete` | A reconciliation couldn't read every system, so it repaired only what it saw. | [Reconciliation finds drift](#reconciliation-finds-drift) |
| `ConcordListsSubscriptionNotRenewed` | Less than 13 of the subscription's 28 days are left: renewal, which starts at 14, has failed for a day. | [subscription-renewal-failing](#subscription-renewal-failing) |

The drift alerts count the nightly run in the worker. A run started with `make reconcile` is its
own short process, so its counts appear in its report, not in Prometheus.

## Symptoms

### The DLQ is growing

`concord dlq list` shows the open entries, oldest first, one per record. Look at the error of
several entries before acting on any of them: entries with the same status code from the same
system almost always share one cause.

- Find the cause in the second part of this runbook, by status code and system.
- Replaying before the cause is fixed only fails again. Fix first, then replay.
- Never discard an entry to make the queue shorter: a discarded entry is a change that one system
  will never get. Discard only when the change no longer matters, and say why.

### Writes are waiting, and sync lag is rising

Writes wait in the outbox when a target refuses to take them now. Check the target's circuit
breaker and the status codes of the latest attempts: 429 means `target-throttling`, connection
errors and timeouts mean `target-unreachable`. Neither puts anything in the DLQ, and both clear by
themselves when the target recovers. Waiting writes are delivered in order afterwards.

### A circuit breaker stays open

A breaker opens after several failures in a row and lets one probe through after a pause. If it
stays open, the probes keep failing: see `target-unreachable`. Restarting Concord doesn't help;
the breaker's state is in Postgres and describes the target, not Concord.

### A deal's value keeps changing back

Each field has one owner system (the ownership table in the README). A change made in another system
is reverted to the owner's value, and recorded in the audit log as a `conflict`. See
`ownership-conflict`.

### Reconciliation finds drift

The nightly reconciliation compares all three systems and repairs differences. A few repairs a
night are expected: they are changes whose webhooks were lost. Many repairs of one kind from one
system point to a cause: no webhooks at all from Microsoft Lists means `subscription-renewal-failing`.

## Causes

Each cause's **What to do** starts with its usual action, as the ops agent proposes it:
`needs_fix`, `replay`, `wait` or `none`.

### target-auth-failing

**Seen as:** 401 or 403 from one system, on every write to it or every read from it, starting at
one moment. The DLQ fills with entries from that system only.

**Usually because** a secret or token was changed on one side only: Concord's `.env` and the
system's settings disagree. `recent_changes` shows when Concord's own settings changed.

**What to do** (`needs_fix`): make the secret the same on both sides (`make secrets` writes Concord's; the
WordPress plugin's is on its settings page), restart Concord, then replay the entries. A replayed
entry writes what is true now, so replaying is safe.

### target-rejects-writes

**Seen as:** 400 or 422 from a target for some writes, with a validation message. Other writes to
the same target succeed.

**Usually because** the target refuses a value: a field too long, a format it doesn't accept, or a
plugin or list setting that changed.

**What to do** (`needs_fix`): read the error and the planned write in `concord dlq show`. Fix the cause in the
target (or in Concord, if Concord sends something wrong), then replay. Replaying first only fails
again.

### source-record-invalid

**Seen as:** jobs from the CRM in the DLQ with an error saying the record is invalid, such as a
missing or negative price, and the fetched state showing the bad value.

**Usually because** someone saved an incomplete deal in the CRM. Concord refuses to copy it.

**What to do** (`needs_fix`): fix the deal in the CRM. Saving it sends a new webhook, and the deal syncs. Then
replay the entry, or let a later change to the deal close it.

### target-throttling

**Seen as:** 429 answers with `Retry-After` from one target, writes waiting in the outbox, nothing
new in the DLQ.

**Usually because** of a burst of changes, or another client using the same quota.

**What to do** (`wait`): nothing. Concord sends nothing to the target until `Retry-After` has passed, then
catches up. If it happens every day, lower the rate limit for that target in Concord's settings.

### target-unreachable

**Seen as:** connection errors or timeouts to one target, its circuit breaker open, writes waiting
in the outbox, nothing new in the DLQ.

**Usually because** the target is down, restarting, or cut off by the network.

**What to do** (`wait`): check that the target is running (`docker compose ps`, or the system's status
page). Concord retries by itself, and the backlog drains in order once the breaker closes.

### retries-exhausted

**Seen as:** DLQ entries from one target whose attempts all failed with 5xx answers, timeouts or
connection errors, eight in a row, while that target works again now: its breaker is closed and
recent writes to it are delivered.

**Usually because** the target failed often for a while without being down long enough to open
its breaker, and these writes were unlucky on every attempt.

**What to do** (`replay`): check that the target works now (`attempts_last_hour`, `breakers`), then replay
the entries. A replay writes the deal's current values, so it can't put back an old one.

### transient-errors

**Seen as:** some 5xx answers or timeouts in the attempt logs, every write delivered in the end,
nothing in the DLQ.

**What to do** (`none`): nothing. This is what retries are for. If the share of failed attempts keeps
growing, the target is degrading: watch for `target-unreachable`.

### ownership-conflict

**Seen as:** `conflict` records in the audit log for one field of one deal, and the value in a
non-owner system changing back.

**Usually because** someone edits a field where Concord doesn't take it from, such as the asking
price in WordPress. This is Concord working as designed, not a failure.

**What to do** (`none`): nothing in Concord. Tell the person where the field is owned (the CRM, for the
price) and ask them to edit it there.

### subscription-renewal-failing

**Seen as:** `lists_subscription_failed` in the audit log, and no webhooks from Microsoft Lists for
a long time while people keep editing items.

**Usually because** Concord can't reach Graph's subscription endpoint, or its Lists token is no
longer accepted, so the subscription runs out and Graph stops sending notifications.

**What to do** (`needs_fix`): fix what the failure's error names, then run `concord subscriptions renew`. A new
subscription reads the change feed, and the next reconciliation repairs anything still missing.

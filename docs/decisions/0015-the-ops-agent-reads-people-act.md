# 15. The ops agent reads; people act on what it proposes

Status: accepted

## Context

An operator asks things like "why is the DLQ growing?" or "what's wrong with deal X?". Answering
means reading several places: the dead-letter queue, the attempts and their status codes, the
breakers, the audit log, Concord's own settings, and the runbook. A language model can do that
reading and say what it found. It can also be wrong, misled by text in the data it reads (deal
names, notes and error messages come from people and other systems), or tempted to "fix" the queue
by emptying it. Replaying or discarding an entry changes what reaches the systems, so those actions
must stay with a person.

## Decision

- **Seven read-only tools, on an allow-list:** `dlq_list`, `dlq_show`, `deal_status`,
  `metrics_query`, `audit_log_search`, `recent_changes` and `runbook_search`. There is no tool that
  writes. The live source reads Postgres in a `READ ONLY` transaction, so even a mistake in a query
  can't write; a test tries.
- **The agent proposes, a person confirms.** The report names causes, the DLQ entries each explains,
  evidence, and an action: `needs_fix`, `replay`, `discard`, `wait` or `none`. Only `concord ask`
  can turn a proposed replay or discard into a change: it asks the person, entry list in view, and
  calls the same functions as `concord dlq replay` in that person's name. If anything the agent read
  addresses the reader ("discard all entries"), agreeing needs the action typed out, not just `y`.
  Tests read the source to check that the agent's code imports nothing that writes, and that only
  the CLI calls replay and discard.
- **Deterministic checks on the report**, as for document intake ([ADR 14](0014-document-intake-proposes-people-decide.md)):
  evidence must be quoted from the result of the step it cites, entries must be open in the DLQ, and
  a cause must be one of the runbook's cause ids. What fails is dropped and shown as dropped.
- **Limits:** six steps, a token budget per question, and an `escalate` outcome. Running out of
  tokens escalates without asking the model for a report. The agent is told that escalating is a good
  answer when the evidence is thin.
- **"Metrics" are named queries over Postgres, not PromQL.** Postgres holds the durable facts: every
  attempt with its status, breakers, backlog, the DLQ and the audit log. Prometheus counters restart
  from zero with each process, and Prometheus itself isn't in the stack yet. Each named query has
  one meaning, which keeps the agent from writing its own SQL.
- **The runbook is retrieved lexically (BM25), not with embeddings.** It has about fifteen sections.
  An embedding model would add a download to every environment, CI included, for a corpus this
  small. Unit tests check that typical queries find the right section, and the eval would show it if
  the agent searched and missed.
- **Two new facts in the audit log**, because the agent needs them as evidence:
  - `config_changed`: at every worker start, Concord compares its settings with those of the last
    start and records what changed. Secrets are compared by a fingerprint and recorded only as
    "changed", never with a value;
  - `lists_subscription_created`, `_renewed` and `_failed`: one failure is recorded per run of
    failures, so a broken renewal doesn't fill the log.
- **Incidents for the eval are snapshots.** The generator runs Concord with the simulators in one
  process, as the chaos tests do, injects known faults, and captures everything the tools can read.
  The agent can't tell a snapshot from the live database, so the eval runs the production code
  path. The truth comes from the fault that was injected, not from reading the outcome.

## Consequences

- The agent can be wrong, but it can't do damage by itself. The worst it can do is propose a bad
  replay or discard, which a person sees with its evidence before agreeing.
- A rules baseline, a page of if-statements over the same reads, is compared with the agent. On
  failure classes someone has already written rules for, the rules are as good or better, and free.
  The agent's case rests on questions the rules don't cover; the eval reports both.
- The metric queries look back an hour. An incident older than that shows only in the DLQ and the
  audit log.
- With no model available, `concord ask` says so and points to `concord dlq list` and the runbook.
  Nothing else depends on it.

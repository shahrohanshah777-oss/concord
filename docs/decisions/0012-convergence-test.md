# 12. Prove convergence against an oracle that shares no code with Concord

Status: accepted

## Context

The chaos scenarios each check one failure. Real trouble comes from several at once: a lost webhook,
a retry and somebody's edit to the same deal. We want evidence that whatever happens, every system
ends up holding the right values.

## Decision

- **Hypothesis makes up histories** of people creating, editing and deleting deals in all three
  systems, including edits to fields their system doesn't own and deletions of records Concord
  created ([tests/property/test_convergence.py](../../tests/property/test_convergence.py)).
- **Each history runs with faults switched on everywhere at once.** Webhooks are duplicated, delayed,
  reordered and lost. API calls fail, lose their responses, meet stale eTags and, in the CRM, read
  from a lagging copy ([ADR 11](0011-reads-from-a-lagging-copy.md)). Zero to two workers run while
  people edit.
- **Then the test waits until nothing is left to do, reconciles once, waits again**, and compares
  every system with an oracle.
- **The oracle shares no code with Concord**
  ([tests/property/oracle.py](../../tests/property/oracle.py)). It has its own copy of the ownership
  table, applies it to what people did in the order they did it, and knows each system only by that
  system's own field names. A mistake in `ownership.py` or an adapter can't hide in it as well. Its
  rules have their own unit tests.
- **Afterwards there must be** one record per deal in every system, no record without a deal, the
  same value for every field in every system that holds it, that value allowed by the oracle, nothing
  private in WordPress, an empty DLQ, and no drift when reconciling again.
- **Two profiles.** Every push runs 15 histories. The nightly workflow runs 300, and the chaos
  scenarios at their full durations.

## Consequences

- A deleted record can't always come back with its last values: if its last edit was never
  reported, nobody knows it. After a deletion, the oracle accepts any value the field had before,
  as long as every system agrees on it.
- The test checks that DLQ entries are permanent errors by injecting no permanent errors at all, so
  the DLQ must stay empty. Chaos scenario 5 covers permanent errors.
- The histories run against the WordPress stand-in, not the real plugin, because hundreds of them
  have to fit in a CI job. The contract tests show that the two behave alike.
- The timing of workers and webhooks isn't under Hypothesis's control, so the same history doesn't
  always fail the same way. Hypothesis then shrinks less, and says so. The failing history and the
  faults' seed are still printed, and the history is saved in `.hypothesis/` to be tried first next
  time.
- To show the test can fail, we broke Concord on purpose in five ways. It caught four. It misses
  the fifth, applying a read that is older than one already applied, even now that the CRM
  simulator serves outdated reads: the final reconciliation reads the owner again and repairs
  whatever the outdated read reverted. So this test proves where the systems end up, not that
  they are right between reconciliations. For that check,
  `test_a_state_older_than_the_last_one_is_ignored` in `tests/integration/test_engine.py` fails
  when it is removed. Adding outdated reads to find out is what found
  [bug 1](../bugs-found.md) and led to [ADR 11](0011-reads-from-a-lagging-copy.md).

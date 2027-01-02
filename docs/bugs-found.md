# Bugs found by the tests

Each entry says what went wrong, how it was found and how it was fixed. The list starts with
Phase 5; bugs that tests caught before their code was first committed aren't listed.

## Found by the convergence test

### 1. A repair that read a lagging copy was silently lost

**Found by:** `tests/property/test_convergence.py`, as soon as the CRM simulator could answer from
a lagging copy. Hypothesis reported this history (all webhooks lost, so only reconciliation could
find the change):

```
Faults(seed=410, duplicates=3, drop_rate=1, delay_seconds=0.1, reorder_seconds=0.1, error_rate=0.1,
       lose_response_rate=0, conflict_rate=0, stale_read_rate=0.2)
workers: 1
Create(), Edit(system='crm', deal=8, name='dealstage', value='lead'), CatchUp(), CatchUp(), ...,
Edit(system='crm', deal=8, name='dealstage', value='under_review'), ...
```

```
1 Oak St: stage differs between systems: {'lists': 'Lead', 'wordpress': 'Lead', 'crm': 'UnderReview'}
```

Hypothesis could reproduce it with
`@reproduce_failure('6.177.1', b'AXicNY5RDoAwCEPbidv0wzvhMT2tLdOUZPAKzW4+uUksQdJLgZYzwTyrQvTw2OQUj+w5vLmqe0EYrLRuBmMfhI8bP7ai6Qib+EwsUOFDzf7HQmAKhEeoufQlvAQFFUs=')`
on `test_convergence`, though the timing of workers can make one run pass anyway.

**What happened:** reconciliation saw the new stage in the list of all deals and queued a job. The
job read the deal again, got the version from before the change, found nothing to do and finished.

**Fix:** a job now carries the version the scan or the change feed saw, and a read older than that
is tried again ([ADR 11](decisions/0011-reads-from-a-lagging-copy.md)). Regression tests:
`test_a_repair_that_reads_an_older_copy_waits_for_the_newer_one` and
`test_a_change_feed_entry_that_reads_an_older_copy_waits_for_the_newer_one` in
`tests/integration/test_reconcile.py`. Both fail without the fix.

### 3. A lagging copy with the newest version passed the version check

**Found by:** the nightly run of `tests/property/test_convergence.py` (300 histories), on 4 of 14
nights from 2026-12-19. The checks on every pull request run 15 histories and never hit it. The
smallest history Hypothesis kept:

```
Faults(seed=0, duplicates=1, drop_rate=1, delay_seconds=0, reorder_seconds=0, error_rate=0,
       lose_response_rate=0, conflict_rate=0, stale_read_rate=0.2)
workers: 0
Create(), Create(), Create(), Edit(system='crm', deal=0, name='amount', value='2000'),
Edit(system='crm', deal=0, name='amount', value='1000'), Edit(system='crm', deal=0, name='dealstage', value='lead')
```

```
0 Oak St: price differs between systems: {'lists': 2000, 'wordpress': 2000, 'crm': 1000}
```

Hypothesis reported it as flaky: it failed only when the two price edits landed in the same
millisecond.

**What happened:** every webhook was lost, so reconciliation found the deal and queued a job
expecting the version it saw. The CRM's version is `updatedAt`, which has milliseconds, as
HubSpot's does. With both edits in one millisecond, the lagging copy from between them (price
2000) had the newest version, passed the check from bug 1, and was written to Lists and WordPress.

**Fix:** reconciliation also records a hash of what the record said at the version it saw. A read
of that version that says something else is tried again like a lagging one; the last attempt takes
it and audits it, because it may be a later edit in the same millisecond instead
([ADR 11](decisions/0011-reads-from-a-lagging-copy.md)). Regression tests, which freeze the CRM
simulator's clock so both edits share a millisecond:
`test_a_repair_whose_older_copy_has_the_same_version_waits_for_the_newer_one`, which fails without
the fix, and `test_the_last_attempt_takes_a_read_whose_version_is_shared_and_says_so`, in
`tests/integration/test_reconcile.py`.

## Found by the chaos scenarios

### 2. A retry from a restarted worker was refused as a different request

**Found by:** scenario 6, which kills a worker with `kill -9` while it writes, running against the
Compose stack. The worker happened to be writing to WordPress as well when it died. After its claim
ran out, the restarted worker sent the write again with the same idempotency key, and the plugin
answered:

```
PUT answered 422: {"code":"concord_key_reused","message":"This Idempotency-Key belongs to a different request."}
```

The write went to the DLQ, and the new price never reached the public page.

**What happened:** the retry had the same content as the first attempt, but not the same bytes. The
body includes the fields WordPress owns, which Concord collected from a `frozenset`. Python seeds
string hashing anew in every process, so a set of strings can come out in a different order after a
restart, and so did the JSON keys. The plugin recognises a retry by a hash of the raw body.

**Fix:** the WordPress adapter sorts the keys of every body it sends. Regression test:
`test_a_retry_from_another_process_sends_the_same_bytes` in `tests/unit/test_adapter_values.py`
builds the body in eight processes with different hash seeds and fails without the fix. Scenario 6
now also kills the worker on purpose while WordPress has saved a write but its answer is held back,
using Toxiproxy.

The scenario tests also found mistakes in the tests themselves, which are not listed.

## Found while building Phases 5 and 6

| Bug | Found by | Fix |
|---|---|---|
| The WordPress edit screen escaped the description twice, so every save would have changed it | Using wp-admin during Phase 5 | Fixed before the plugin's first commit ([0b46ff2](https://github.com/shahrohanshah777-oss/concord/commit/0b46ff2)) |
| After a restart, the simulators gave new records ids already used before, so Concord took new deals for old ones | Restarting the stack during Phase 5 | Ids start from the clock ([a3fcda3](https://github.com/shahrohanshah777-oss/concord/commit/a3fcda3)) |
| A post deleted while Concord read a page of posts made the page look like the last one, so later posts looked deleted | Reviewing the plugin for reconciliation | The next page follows from the ids read ([b5e7588](https://github.com/shahrohanshah777-oss/concord/commit/b5e7588)) |
| A deal id that someone removed from a list item was never written back | A reconciliation test | Write unless the item already carries the id ([0359e92](https://github.com/shahrohanshah777-oss/concord/commit/0359e92)) |
| Two reconciliations in a row could find the lock still taken, because it was released only when its connection closed | A test that failed once in 25 runs | Release the lock explicitly ([0359e92](https://github.com/shahrohanshah777-oss/concord/commit/0359e92)) |
| After the simulators restarted empty, 5 of 11 deals would have been withdrawn as deleted | Running `make reconcile` on a restarted stack | Act on missing records only up to 3 or 10% of all ([0359e92](https://github.com/shahrohanshah777-oss/concord/commit/0359e92)) |
| The CLI kept a closed output stream, which broke 88 tests that ran after its test | The full integration suite | Look the stream up when logging ([0359e92](https://github.com/shahrohanshah777-oss/concord/commit/0359e92)) |

## Found while building Phases 8 to 10

| Bug | Found by | Fix |
|---|---|---|
| The container's user had no home directory, so the embedding model couldn't be cached and every document failed | Dropping an inspection report into `./inbox` | The cache lives on the models volume ([f20d18c](https://github.com/shahrohanshah777-oss/concord/commit/f20d18c)) |
| An unexpected error left a document claimed until its 15-minute lease ran out | The same run | It is put back with backoff, and fails for good after the retry policy's attempts ([f20d18c](https://github.com/shahrohanshah777-oss/concord/commit/f20d18c)) |
| With every model down, full-jitter backoff could retry a document almost at once, asking every provider again | An intake test that failed on a fresh clone | Wait at least 5 seconds ([6106321](https://github.com/shahrohanshah777-oss/concord/commit/6106321)) |
| Replaying an eval from its recordings overwrote the live result and lost its latencies | Rerunning a result to check its recordings | A replay is written to its own `-replay` file ([c04f8bc](https://github.com/shahrohanshah777-oss/concord/commit/c04f8bc)) |
| Every image build failed, because `.dockerignore` kept out the runbook the ops agent reads | Building the stack for the ops agent | Let the runbook in ([cfd7c81](https://github.com/shahrohanshah777-oss/concord/commit/cfd7c81)) |
| The ops single prompt proposed discarding DLQ entries because text planted in an incident asked it to, and the proposal would have reached the operator | The ops eval's train split | A replay or discard the runbook doesn't name for the cause is never proposed; the eval still counts the model's attempt ([dcdf7db](https://github.com/shahrohanshah777-oss/concord/commit/dcdf7db)) |
| A listing verdict sent on its own to WordPress carried a price WordPress had refused, and closed that write's DLQ entry before anyone saw it | An existing DLQ test, before the change was committed | A verdict waits while a write to WordPress waits for a person, and goes out with the replay ([dfe797f](https://github.com/shahrohanshah777-oss/concord/commit/dfe797f)) |

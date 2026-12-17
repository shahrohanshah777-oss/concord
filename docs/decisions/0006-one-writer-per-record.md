# 6. Work on one record at a time, and always write its full state

Status: accepted

## Context

Several workers run in parallel, and any of them can stop at any moment. Two jobs for the same
record could apply their results in the wrong order. So could two writes: if the older one is retried
after the newer one succeeded, the target ends up with old values.

## Decision

### Jobs

- **Only one job per record runs at a time.** A unique index enforces this. It covers the record in
  its source system and not the deal, because the deal isn't known until the record has been read.
- **Changes to a deal take a lock on its row.** Jobs from two systems may read at the same time, but
  they save one after the other. No transaction is open during a network call.
- **A job absorbs the waiting jobs for the same record when it starts.** It is about to read the
  current state, which includes whatever those jobs were about. Ten quick edits then cost a few
  reads instead of ten, which matters when reads are rate limited.

### Writes

- **A write carries every field Concord writes to that system**, not only the one that changed. A
  newer write therefore replaces an older one completely, and the older one is never sent.
- **Each record has at most one write in flight and one waiting.** Two unique indexes enforce this,
  so writes can't overtake each other.

### Crashes

- A worker that takes over an expired claim counts it as an attempt. Work that kills every worker
  ends up in the dead-letter queue instead of circulating forever.
- Each claim has a unique token. A worker that was only slow can't save its outdated result, because
  the row no longer carries its token.
- On SIGTERM, a worker stops claiming and gets 20 seconds to finish. Whatever is left goes back in
  the queue.

### Idempotency keys

Each planned write gets a random key, stored with it in the outbox. Every retry sends the same key.

The original plan was to derive the key from the deal, the target, the field values and the source
version. That breaks down, because two separate decisions can produce the same key:

- Lists timestamps have whole seconds. Changing a value and changing it back within one second gives
  the third write the key of the first, and the target skips it.
- Correcting the same wrong edit twice gives the same values and the same version.

A skipped write that should have happened is a lost update. Planning the same write twice is already
prevented, because the write and the end of its job are saved in one transaction.

## Consequences

- A write repeats fields that didn't change. If a person edited one of those in the target, it is
  overwritten, which is what the ownership rules demand anyway.
- A person's edit can be overwritten before any job has read it. The end state is correct, but no
  conflict is recorded.
- Different deals are independent, so adding workers helps until a rate limit is reached.

## Alternatives

- **An advisory lock held for the whole job:** needs an open connection during slow API calls.
- **Sending only changed fields:** smaller requests, but then every write matters and none can be
  skipped, replaced or safely replayed later.

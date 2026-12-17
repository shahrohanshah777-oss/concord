# 4. Recognise our own writes by comparing state

Status: accepted

## Context

When Concord writes to WordPress, WordPress sends a webhook about that write. If we treated it as a
user's edit we would write again, get another webhook, and never stop.

## Decision

Decide from the fetched state, not from who appears to have made the change. Concord keeps its own
copy of each deal in `deals`, and `mappings.last_written_hash` holds a hash of the fields it writes
to a system, as of the last confirmed write there.

For the fields the system **owns**:

| Fetched value | Meaning | Action |
|---|---|---|
| Same as our copy | Nothing new | None |
| Different | A real edit | Accept it and sync it onwards |

For the fields Concord **writes** there:

| Fetched values | Meaning | Action |
|---|---|---|
| Same as our copy | Echo of our own write | None |
| Different, but match `last_written_hash` | Our next write hasn't arrived yet | None, the outbox will deliver it |
| Different from both | Someone edited a field this system doesn't own | Correct it and record a conflict |

An event where neither group needs action is dropped and counted as an echo.

## Consequences

- Loops can't form: a write only happens when state differs, and the write removes the difference.
- The webhook may arrive before the response to our own write does. That is safe, because the
  fetched state already equals our copy.
- An echo that also contains a user's edit isn't dropped, because owned fields are checked
  separately.
- The second row of the lower table matters. Without it, every edit made while a write is in flight
  would be reported as a conflict.
- Systems may reformat what we send, such as trimmed text or re-encoded HTML. Adapters must
  normalise values before comparing, or each write would look like a conflict.

## Alternatives

- **Ignoring events caused by our API user:** simple, but not every webhook names its author, and it
  would drop a user's edit that was made between our write and our fetch.
- **Ignoring events for a few seconds after a write:** loses real edits made in that window.

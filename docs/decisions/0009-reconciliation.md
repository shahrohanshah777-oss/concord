# 9. Reconciliation finds differences, and the normal pipeline repairs them

Status: accepted

## Context

Webhooks get lost. A sender gives up, a subscription expires, or a process dies between saving a
record and reporting it. Nothing else in Concord notices, because everything else starts with a
webhook. So once a night, something has to look at every record in every system.

That job has a lot of power. If it's wrong, it's wrong about every deal at once.

## Decision

### Finding

Concord reads all records of one system page by page, and compares each with its own copy of the
deal. The comparison calls the planner that also handles webhooks
([ADR 4](0004-echo-suppression.md)), so there is only one set of rules.

| Kind | Meaning | Repair |
|---|---|---|
| `new_deal` | The CRM has a deal that Concord never heard of | Create it in the other systems |
| `missing` | A deal has no record in this system | Create it again; if it's gone from the CRM, withdraw the deal |
| `mismatch` | A change or one of our writes never arrived | Copy the owner's value, or write again |
| `conflict` | Someone changed a field that this system doesn't own | Restore the owner's value and record a conflict |
| `orphan` | A record that belongs to no deal, or a copy of one | None. It's reported, and left alone |

Every system is compared with Concord's copy, not with the other two. If all three match the copy,
they match each other, and one system being down doesn't stop the check of the others.

### Repairing

**The reconciler never writes to a system, and never changes a deal.** It queues an ordinary job for
each difference. That job reads the record again before it decides, so an edit that someone made after
we looked is treated like any other edit and not undone.

Records that a job or a write is busy with get no verdict, because a difference is normal there. They
are queued to be looked at again.

A write that was given up earlier is sent once more, with the deal's current values.

### Not believing everything

- **Missing is only concluded from a complete scan.** If a page can't be read, the report says so,
  and nothing in that system counts as missing.
- **Many missing records at once are reported, but not acted on.** The limit is 3 records or 10% of
  the system, whichever is more. An empty account, a wrong list id or a lost permission all look like
  a mass deletion, and believing it would take every property off the website. A person can confirm
  it with `--accept-missing`.

### When it runs

Every day at 03:00 UTC (`RECONCILE_AT`), or as soon as a worker is running again if none was then.
Every worker asks whether a run is due, and a Postgres lock lets one of them do it. A run that
couldn't read everything is repeated after an hour. `concord reconcile --dry-run` only reports.

The report is stored with the run in Postgres, because containers don't keep their files. `make
reconcile` also saves it in `reports/`. All repairs of a run share its correlation id, so the audit log
shows what became of each.

## Consequences

- A lost webhook is repaired after a day at the latest.
- A change made seconds before the scan can be reported as drift, because its webhook is still on
  its way. The repair is then the same job the webhook would have caused.
- When a post comes back from a backup, its version is older than the last one we saw, and jobs would
  ignore it as outdated. The reconciler tells Concord to forget the newer version.
- Deleting 4 of 20 deals at once needs a person to confirm it. That is annoying, but the opposite
  mistake is public.
- Each run reads everything, which costs one request per 100 to 200 records. That fits these rate limits
  for tens of thousands of deals. Beyond that, a search by modification date would be cheaper.
- If a value is invalid in the system that owns it, the report repeats it every night until someone
  corrects it there.

## Alternatives

- **Comparing the three systems with each other:** needs all three to be up, and a stale page from one
  of them looks like a difference.
- **Letting the reconciler write directly:** faster, but it would need its own retries, rate limits and
  protection against overwriting an edit. The pipeline has all of those.
- **Making everything equal to the CRM:** loses what the other two systems own.

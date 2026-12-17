# 3. Give every field exactly one owner

Status: accepted

## Context

The same deal can be edited in three systems at once. Concord needs a rule for which edit wins that
gives the same answer however the events are ordered or repeated.

## Decision

Each field has one owning system. Only an edit made there counts. If the field is changed anywhere
else, Concord restores the owner's value and records a conflict in the audit log.

The rules are data in `src/concord/ownership.py`. The planner, the reconciler and the table in the
README all read them from there.

### Why these owners

- **CRM** owns address, asking price, stage and owner email, because sales runs the deal there and
  those values change as part of the negotiation.
- **Microsoft Lists** owns due-diligence status, inspection date and internal notes, because the
  acquisitions team does that work there. Only the status leaves Lists, since sales needs to see it.
- **WordPress** owns the public description and photos, because marketing writes them where they can
  preview the page.

`published` has no owner. It is computed from the stage, so failed due diligence doesn't unpublish a
listing by itself. Someone changes the stage in the CRM, and that one change drives everything else.

### When a record exists

- **Every deal has a record in all three systems from the start.** The WordPress post stays a draft
  until the stage is Listed. Webhooks can be skipped or merged, so a rule like "create the post when
  the deal reaches Listed" could give two deals in the same state different records.
- **Deleting the CRM record counts as Withdrawn.** The post is unpublished, and the List item stays
  as history.
- **Deleting a record in Lists or WordPress is a conflict.** Concord recreates it from its own copy,
  including the fields that system owned.
- **A record with no deal behind it is reported and left alone.** Concord never deletes something it
  didn't create.

## Consequences

- Two systems can never disagree about who is right, so no merge logic is needed.
- A correct value typed into the wrong system is reverted. Staff need to see why, which is why the
  WordPress plugin will make synced fields read-only, and why every conflict is recorded.
- Every lead gets a draft post, so wp-admin lists properties that may never be published.
- Moving a field to another owner is a data migration as well as a code change.

## Alternatives

- **Last write wins:** depends on comparing clocks across three vendors, and silently discards the
  losing edit.
- **Merging edits field by field:** nothing to merge for single values such as a price.
- **CRM owns everything:** simplest, but marketing and acquisitions would have to work in the CRM,
  which is the situation this service exists to avoid.

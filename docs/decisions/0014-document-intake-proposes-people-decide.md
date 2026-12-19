# 14. Documents propose changes; people approve them; owners receive them

Status: accepted

## Context

Offering memorandums, inspection reports and broker emails contain values that belong in a deal:
a revised price, an inspection date, a due-diligence result. A language model can find them, but it
can also misread, invent, or obey instructions hidden in the document. The documents come from
outside, so they are untrusted. And each field has one owner ([ADR 3](0003-single-writer-ownership.md)),
which a shortcut from a document to the database would bypass.

## Decision

- **The model only proposes.** What it reports is checked in code before anyone sees it:
  - every value cites a page and a quote; the quote must be on that page, and the value must be in
    the quote, compared as amounts, dates, status words, or text copied exactly. Notes may not be
    paraphrased. Anything else is dropped and counted by reason;
  - the value must keep the deal valid, and prices and dates must be in a plausible range.
- **A document goes to a deal only when the address leaves no doubt**: the same normalised street (and
  city or zip code, if given), or else an embedding match that is clearly ahead of the next candidate
  and has the same house number. Two deals on the same street in different cities, or no address,
  mean abstaining: no proposals at all. An address like no deal's becomes a suggestion of a new deal.
- **Ownership decides where a proposal goes:**
  - a field the list owns (due diligence, inspection date, notes) may be written to the list once a
    person approves it;
  - a field the CRM owns (price, address, or a new deal) is only a suggestion for the CRM's owners.
    Concord can't approve it. The CRM is where prices are decided, and writing it from here would make
    Concord a second writer;
  - WordPress fields are never extracted.
- **An approved value is written to its owner, through the normal outbox**, and from there flows on
  like a person's edit in that system would: the list's webhook brings it back, and the CRM gets its
  copy. Concord's own record changes only through the usual sync.
- **Approving is the only way in.** `approve` is the only function in the AI layer that adds to the
  outbox, and only the CLI calls it, with the approver's name. A test reads the source to check both.
  There is no automatic approval.
- **Documents that seem to give orders are flagged**, by phrases in the text and by the model itself.
  Every proposal from them carries the flag, and approving one needs `--accept-flags`.
- **A finding is added to the notes, never put in their place.**

Two parts of the sync core changed to carry an approved value:

- a newer write to the same system replaces a waiting one ([ADR 6](0006-one-writer-per-record.md)).
  The replacement now keeps the fields that system owns from the write it replaces, so an approved
  value isn't lost to a price change that happens before it is sent;
- echo detection compares only the copies Concord writes ([ADR 4](0004-echo-suppression.md)). The
  hash stored after a write now covers those copies, not the approved field as well.

## Consequences

- A wrong value needs two mistakes to reach a system: verification passing it, and a person
  approving it. The eval counts the first as an "unsafe write" (a wrong proposal that approval would
  write) and reports it separately from the count of writes without approval, which is zero by
  construction.
- A model that obeys an injection can still propose a value that the document really states, with a
  real quote. Verification can't catch that; the flag and the reviewer have to.
- Suggestions for the CRM wait in `concord proposals list --suggestions` until someone acts on them in
  the CRM and rejects them here. Nothing closes them automatically yet.
- Matching is deliberately cautious. A document with only a street name may be about a deal, and will
  still abstain if another deal has the same street.

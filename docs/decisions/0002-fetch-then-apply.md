# 2. Treat webhooks as hints and fetch the current record

Status: accepted

## Context

Webhooks arrive late, twice, out of order or never. Their contents also differ per system:

- HubSpot [doesn't guarantee order][hubspot] and may send the same notification more than once. It
  also says that `eventId` "is not guaranteed to be unique".
- Microsoft Graph lets us [subscribe to a whole SharePoint list][graph-overview], not to one item.
  The docs don't say that a notification names the item that changed, and the notification's `id` is
  [optional][graph-notification].

## Decision

A webhook only tells us that something changed. The worker fetches the current record from the source
and applies that. For Graph, a `pull_changes` job first asks the list for its changes and queues one
`sync_record` job per changed item.

**Deduplication is an optimisation, and must never drop a real change.** Each adapter builds a
`dedup_key` from everything that identifies an event. For HubSpot that is more than `eventId`. If a
source gives us nothing reliable, the key is random and the event is processed. A needless fetch is
cheap, but a wrongly dropped event is a lost update.

**A fetched record is stale only if its version is strictly older** than `last_applied_version`.
Adapters turn each source's version into an ordered integer. If the versions are equal we compare
contents, because two edits can share one timestamp. ETags are only ever compared for equality:
Graph doesn't document any ordering for them.

## Consequences

- Order mostly stops mattering. Whichever event is processed last reads the newest state.
- Several quick edits can collapse into one update. We sync states, not history, so the audit log
  can't list every intermediate value a user typed.
- Because intermediate states can be skipped, rules may depend only on the current state of a deal,
  never on the path it took to get there.
- Each job costs at least one API read, which counts against the source's rate limit.
- A lost webhook still goes unnoticed until the next event for that record or the next
  [reconciliation](0009-reconciliation.md).

## Alternatives

- **Applying the payload directly:** saves the read, but then correctness depends on order and
  delivery guarantees that neither API offers.

[hubspot]: https://developers.hubspot.com/docs/api-reference/legacy/webhooks/guide
[graph-overview]: https://learn.microsoft.com/en-us/graph/api/resources/change-notifications-api-overview
[graph-notification]: https://learn.microsoft.com/en-us/graph/api/resources/changenotification

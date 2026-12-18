# 10. Ask Graph about our subscription instead of remembering it

Status: accepted

## Context

Microsoft Graph only sends change notifications for a subscription, and one for a SharePoint list
lasts [at most 42,300 minutes][resource], just under 30 days. After that it is deleted, and
[can't be renewed][renew] any more. Nothing fails when that happens. The notifications just stop.

## Decision

- **Every worker checks once a minute**, by asking Graph for our subscriptions. We don't store which
  one is ours, so Concord can't rely on one that is already gone.
- **We ask for 28 days and renew when 14 are left.** If renewing is broken, there are two weeks to
  notice. `concord_lists_subscription_expires_timestamp_seconds` is the metric to alert on.
- **If there is no subscription, we create one and then read the list's change feed** from where we
  stopped. The feed still knows what changed while nobody told us, including deletions. This way round,
  a change is either in the feed or causes a notification.
- **Several workers may try at the same time.** Graph refuses a second identical subscription with a
  409, and the worker that gets it takes the existing one.

## Consequences

- After a missed renewal, the gap closes within about a minute of the next successful check. If that
  keeps failing, the nightly reconciliation still finds the changes
  ([ADR 9](0009-reconciliation.md)).
- One extra request per worker and minute.
- A worker that dies right after subscribing doesn't read the change feed. The next notification or the
  next reconciliation does.
- Graph [doesn't return the `clientState`][list] of a subscription. If that secret changes, nobody
  notices until notifications are refused, so the old subscription has to be deleted by hand.
- Graph also offers lifecycle notifications, which warn about missed notifications and removed
  subscriptions. We don't use them. They would be worth adding for a list that changes constantly.

[resource]: https://learn.microsoft.com/en-us/graph/api/resources/subscription
[renew]: https://learn.microsoft.com/en-us/graph/api/subscription-update
[list]: https://learn.microsoft.com/en-us/graph/api/subscription-list

# Microsoft Lists simulator

Stands in for the Microsoft Graph list-items API, for one list on one site. It isn't Graph, and
nothing here has been checked against a real tenant yet. The fault controls are described in
[docs/simulators.md](../../docs/simulators.md).

## What it reproduces

| Behaviour | Source |
|---|---|
| Listing, reading, creating, updating and deleting items under `/sites/{id}/lists/{id}/items`; column values only with `expand=fields` | [List][list], [get][get], [create][create], [update][update], [delete][delete] |
| `If-Match` with an old `eTag` answers 412 and changes nothing | [Update][update], [delete][delete] |
| `$filter=fields/<column> eq '<value>'` | [List][list] |
| `$top` and `@odata.nextLink`, to be followed unchanged | [Paging][paging] |
| `delta`: each changed item once with its latest state, deleted items marked `deleted`, `token=latest`, and 410 with a `Location` header for an expired token | [Delta][delta] |
| Subscriptions cover the whole list and only support `updated` | [Overview][overview], [subscription][subscription] |
| The `validationToken` handshake: 200, `text/plain`, the decoded token, within 10 seconds | [Webhook delivery][delivery] |
| Lifetime of at most 42,300 minutes, and at least 45 | [Subscription][subscription] |
| An expired subscription is deleted, and renewing it answers 404 | [Update subscription][renew] |
| Listing the app's subscriptions, without their `clientState` | [List subscriptions][subscriptions] |
| A second identical subscription answers 409 | [Create subscription][subscribe] |
| A delivery fails on anything but 2xx within 3 seconds, or 10 seconds for a retry | [Webhook delivery][delivery] |
| Throttling with 429 and `Retry-After` in seconds | [Throttling][throttling] |
| 1,250 resource units per minute, the limit for a tenant of up to 1,000 users; reading one item costs 1, a list or a write costs 2 | [SharePoint throttling][sharepoint] |

## What we had to assume

The documentation doesn't settle these points. Concord shouldn't rely on them, and a test against a
real tenant would come first if it ever had to.

- **Notifications don't name the item that changed.** The documentation has no example for lists and
  never says they do, so we leave it out.
- Every change sends one notification. Graph might merge several into one.
- A page holds 200 items. No default or maximum is documented for list items.
- Saving an item without changing a value still creates a new `eTag` and a notification.
- The `code` values of 400, 404 and 412 errors. Only the overall error format is documented.
- `lastModifiedDateTime` has whole seconds, as in every documented example. Two edits can therefore
  share a timestamp.
- A date column returns midnight UTC.

## What is different on purpose

- Retries start after about a second and stop after 10. Graph backs off for up to 4 hours.
- `clientState` is optional. The documentation calls it optional on one page and required on another.
- Notification addresses may use `http`, so everything can run locally. Graph requires `https`.
- The access token is one fixed value instead of an OAuth token from Microsoft Entra.
- Not included: lifecycle notifications, slowing down or dropping notifications for slow receivers,
  `$select`, other filters, column management and permissions.

[list]: https://learn.microsoft.com/en-us/graph/api/listitem-list
[get]: https://learn.microsoft.com/en-us/graph/api/listitem-get
[create]: https://learn.microsoft.com/en-us/graph/api/listitem-create
[update]: https://learn.microsoft.com/en-us/graph/api/listitem-update
[delete]: https://learn.microsoft.com/en-us/graph/api/listitem-delete
[delta]: https://learn.microsoft.com/en-us/graph/api/listitem-delta
[paging]: https://learn.microsoft.com/en-us/graph/paging
[overview]: https://learn.microsoft.com/en-us/graph/api/resources/change-notifications-api-overview
[subscription]: https://learn.microsoft.com/en-us/graph/api/resources/subscription
[subscribe]: https://learn.microsoft.com/en-us/graph/api/subscription-post-subscriptions
[subscriptions]: https://learn.microsoft.com/en-us/graph/api/subscription-list
[renew]: https://learn.microsoft.com/en-us/graph/api/subscription-update
[delivery]: https://learn.microsoft.com/en-us/graph/change-notifications-delivery-webhooks
[throttling]: https://learn.microsoft.com/en-us/graph/throttling
[sharepoint]: https://learn.microsoft.com/en-us/sharepoint/dev/general-development/how-to-avoid-getting-throttled-or-blocked-in-sharepoint-online

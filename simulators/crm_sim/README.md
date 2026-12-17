# CRM simulator

Stands in for HubSpot's CRM objects API, for deals only. It isn't HubSpot, and nothing here has been
checked against a real account yet. The fault controls are described in
[docs/simulators.md](../../docs/simulators.md).

## What it reproduces

| Behaviour | Source |
|---|---|
| `GET`, `POST`, `PATCH` and `DELETE` on `/crm/v3/objects/deals` | [Deals guide][deals] |
| Looking up a record by a unique property with `idProperty` | [Properties guide][properties] |
| Paging with `limit`, `after` and `paging.next` | [Object APIs][objects] |
| Error bodies, including one entry per invalid property | [Object APIs][objects], [error handling][errors] |
| 100 requests per 10 seconds, the limit for a private app on a free account, then 429 without a `Retry-After` header, because none is documented | [Usage guidelines][limits] |
| Webhooks for deal creation, property change and deletion, up to 100 events per request | [Webhooks guide][webhooks] |
| Events may arrive twice or out of order, and `eventId` "is not guaranteed to be unique" | [Webhooks guide][webhooks] |
| A delivery fails on any 4xx or 5xx, or after 5 seconds, and is retried up to 10 times | [Webhooks guide][webhooks] |
| `X-HubSpot-Signature-v3`: HMAC-SHA256 over method, URL, body and timestamp | [Request validation][signature] |

## What we had to assume

The documentation doesn't settle these points. Concord shouldn't rely on them, and a test against a
real account would come first if it ever had to.

- An unknown or deleted deal answers 404, and a successful `DELETE` answers 204.
- A duplicate value for a unique property answers 400.
- The codes inside `errors`, apart from `PROPERTY_DOESNT_EXIST`.
- Property values are always returned as text, and unset ones as `null`.
- Without a `properties` parameter, only a few default properties are returned.
- Setting a property to the value it already has sends no webhook and leaves
  `hs_lastmodifieddate` alone.
- Changes made through the API have the `changeSource` `INTEGRATION`.
- **Each retry is signed with a new timestamp.** This one matters: retries can go on for 24 hours,
  while a receiver should refuse timestamps older than 5 minutes.
- The documentation's example calls the event type `eventType`, but its field table says
  `subscriptionType`. We send `subscriptionType`.

## What is different on purpose

- Retries start after about a second and back off from there, instead of being spread over 24 hours.
- The webhook address comes from `CRM_WEBHOOK_URL`. HubSpot keeps it in the app's settings.
- The access token is one fixed value.
- Deal stages have readable ids such as `under_review`.
- Not included: search, batch endpoints, associations, owners, pipelines and the daily limit.

[deals]: https://developers.hubspot.com/docs/api-reference/legacy/crm/objects/deals/guide
[properties]: https://developers.hubspot.com/docs/api-reference/legacy/crm/properties/guide
[objects]: https://developers.hubspot.com/docs/guides/api/crm/using-object-apis
[errors]: https://developers.hubspot.com/docs/api-reference/error-handling
[limits]: https://developers.hubspot.com/docs/developer-tooling/platform/usage-guidelines
[webhooks]: https://developers.hubspot.com/docs/api-reference/legacy/webhooks/guide
[signature]: https://developers.hubspot.com/docs/apps/developer-platform/build-apps/authentication/request-validation

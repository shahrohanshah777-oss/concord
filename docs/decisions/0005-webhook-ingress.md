# 5. Verify, store, then answer

Status: accepted

## Context

Once we answer 2xx, the sender forgets the event. Anyone can send requests to a public webhook
address, and Graph gives us 3 seconds to answer.

## Decision

Ingress does three things and no others: it checks the sender, stores the event with its job in one
transaction, and answers 202. Fetching, planning and writing happen later, in workers.

### Checking the sender

| Source | Proof | Protection against replays |
|---|---|---|
| CRM | HMAC-SHA256 over method, URL, body and timestamp ([HubSpot v3][hubspot]) | Timestamp within 5 minutes |
| WordPress | HMAC-SHA256 over timestamp and body, sent by our own plugin | Timestamp within 5 minutes |
| Microsoft Lists | `clientState`, a secret that [Graph repeats][graph] in each notification | None, see below |

- The signature is checked before the body is parsed, over the exact bytes received. Lists is the
  exception, because its secret is inside the body.
- The CRM signature covers the address that was called. We check it against the configured address
  and not the `Host` header, which proxies rewrite and callers choose.
- Secrets shorter than 16 characters stop the service from starting. With an empty secret, anyone
  could produce valid signatures.
- **Graph notifications have no signature or timestamp.** Someone who captures one can send it again.
  The worst result is one extra read, because a webhook only makes us fetch the current state
  ([ADR 2](0002-fetch-then-apply.md)). `clientState` is removed before the event is stored.

### WordPress webhook format

This format is ours, so the plugin has to follow it:

```
POST /webhooks/wordpress
X-Concord-Timestamp: 1800000000                 seconds since 1970
X-Concord-Signature: sha256=<hex HMAC-SHA256 of "<timestamp>.<body>">

{"event_id": "<uuid>", "event": "property.updated", "post_id": 12}
```

`event` is `property.updated` or `property.deleted`. A retry keeps its `event_id` and gets a new
timestamp and signature. The plugin's connection test sends `{"event": "ping"}`, which is checked and
answered like any other webhook but not stored.

### What the sender hears

| Answer | When | Sender should |
|---|---|---|
| 202 | Stored, or seen before | Forget it |
| 400, 413 | Not a webhook we understand, or over 1 MB | Fix it |
| 401 | Failed a check. The reason is only in our log | Fix it |
| 503 | Not stored, because the database was down or took over 2.5 seconds | Retry |

Events that we can't use, such as one about a contact, are counted and skipped. Refusing the whole
request would make the sender retry the good events next to them, and eventually give up on them.

## Consequences

- A 503 can follow a commit that did succeed. The retry is then a duplicate, which is harmless.
- Events are inserted in one fixed order. Otherwise two requests with the same events in a different
  order can deadlock in Postgres.
- If HubSpot signs a retry with the original timestamp, we refuse retries after 5 minutes, and only
  reconciliation recovers those changes. Its documentation doesn't say which it does.
- `/metrics` and `/readyz` share the port with the webhooks. In production, the proxy in front should
  expose `/webhooks/` only.

[hubspot]: https://developers.hubspot.com/docs/apps/developer-platform/build-apps/authentication/request-validation
[graph]: https://learn.microsoft.com/en-us/graph/change-notifications-delivery-webhooks

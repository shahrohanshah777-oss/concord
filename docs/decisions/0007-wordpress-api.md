# 7. The API between Concord and its WordPress plugin

Status: accepted. The plugin itself is not written yet; tests use a
[stand-in](../../tests/wordpress_stand_in.py) that follows this page.

## Context

WordPress is the only one of the three systems whose API we define ourselves. That lets us ask for
what makes synchronising easy: finding records by deal, ordered versions and idempotent writes.

## Decision

All paths start with `/wp-json/concord/v1`.

| Request | Does |
|---|---|
| `PUT /properties/{deal_id}` | Creates or updates the post of this deal, and returns its `post_id` |
| `GET /posts/{post_id}` | Returns the post, or 404 |

The body of a `PUT` has two parts:

```json
{
  "fields": {"address": {}, "asking_price": 45000000, "stage": "Listed", "published": true},
  "on_create": {"public_description": "", "photo_urls": []}
}
```

`fields` is always applied. `on_create` holds what WordPress owns, and is used only if the post has
to be created, such as after someone deleted it. An update never touches those fields, so it can't
overwrite what marketing is typing. The plugin refuses any field it doesn't know.

A `GET` returns `post_id`, `deal_id`, `fields` and `version`. The version is a whole number that grows
with every save.

**Authentication** is an HMAC-SHA256 signature in `X-Concord-Signature` over
`<timestamp>.<method>.<path>.<body>`, with the timestamp in `X-Concord-Timestamp`. Covering the method
and path stops a captured request from being sent to a different endpoint. The plugin refuses
timestamps that are more than 5 minutes off.

**`Idempotency-Key`** is required on `PUT`. The plugin keeps each key for 24 hours with the answer it
gave, and repeats that answer without doing anything.

## Consequences

- There is no separate call to unpublish. `published: false` turns the post into a draft.
- A repeated key changes nothing, even if a person edited the post in between. The worker notices
  when it next reads the post, and corrects it with a new key.
- Reconciliation will need a list of all posts. That endpoint is added together with it.

# 7. The WordPress plugin and its API

Status: accepted

## Context

WordPress is the only one of the three systems whose API we define ourselves. That lets us ask for
what makes synchronising easy: finding records by deal, ordered versions and idempotent writes. The
other half of the work is inside WordPress, where people and other plugins can change anything.

## Decision

### The API

All paths start with `/wp-json/concord/v1`.

| Request | Does |
|---|---|
| `PUT /properties/{deal_id}` | Creates or updates the post of this deal, and returns its `post_id` |
| `GET /properties/{deal_id}` | Returns the post of this deal, or 404 |
| `GET /posts/{post_id}` | Returns the post, or 404 |
| `GET /properties?after={post_id}&limit={1-100}` | One page of posts by id, and in `next` where to continue |

The body of a `PUT` has two parts:

```json
{
  "fields": {"address": {}, "asking_price": 45000000, "stage": "Listed", "published": true},
  "on_create": {"public_description": "", "photo_urls": []}
}
```

`fields` is always applied. `on_create` holds what WordPress owns, and is used only if the post has
to be created, such as after someone deleted it. The plugin refuses any field it doesn't know, so an
internal note can't end up in WordPress even if Concord sent it by mistake.

Since Phase 10 a `PUT` may also carry `listing_check`: the listing guardrail's verdict on the
description, which decides what visitors see of it ([ADR 16](0016-the-listing-guardrail-holds-copy-back.md)).
Its schema is as strict as the rest.

A `GET` returns `post_id`, `deal_id`, `fields` and `version`. The version is a whole number that grows
with every save.

**Authentication** is an HMAC-SHA256 signature in `X-Concord-Signature` over these parts, joined by
line breaks: timestamp, method, path with query string, idempotency key, body. Nothing in a captured
request can then be exchanged. The plugin refuses timestamps that are more than 5 minutes off.

**`Idempotency-Key`** is required on `PUT`. The plugin keeps each key for 24 hours with the answer it
gave, and repeats that answer without doing anything. The same key with different content is a 422.

**A 404 from the plugin has the code `concord_not_found`.** WordPress also answers 404 while the plugin
is switched off. If Concord took that for deleted posts, it would set out to recreate all of them.
Without the code, it waits and tries again, without using up the write's attempts.

### Inside WordPress

- **The deal id is the post's `guid`**, a column that WordPress fills on insert and never changes. A
  post and its deal id are therefore stored in one step. As post meta, a crash between the two would
  leave a post nobody recognises, and the retry would create a second one. A MySQL lock per deal
  covers requests that arrive at the same moment.
- **Concord's update never writes the description.** `wp_update_post()` reads the whole post and writes
  it all back, which can undo an edit saved in between. We update the title and status columns only,
  and then fire the same hooks as core's `wp_publish_post()`.
- **A post in the trash counts as deleted.** The next write restores it, with its description.
- **Descriptions are plain text.** The list shows the same text, and its readers shouldn't see HTML.

### What the plugin reports

It sends the [webhook of ADR 5](0005-webhook-ingress.md#wordpress-webhook-format) for every
change that Concord didn't make. That includes the fields that belong to the CRM. They are read-only
in wp-admin, but other plugins and WP-CLI can still change them, and Concord can only correct what it
hears about.

Events are stored in a table at the end of the request and sent by WP-Cron. Nobody waits for Concord
while saving, and nothing is lost while it's down. Failed events are retried after 30 seconds, then
at doubling intervals of up to an hour, and given up after 3 days.

## Consequences

- There is no separate call to unpublish. `published: false` turns the post into a draft.
- A repeated key changes nothing, even if a person edited the post in between. The worker notices
  when it next reads the post, and corrects it with a new key.
- WP-Cron only runs when someone visits the site. Production sites need a system cron job that calls
  `wp-cron.php`. Here the `wordpress-cron` container does that every 2 seconds.
- A process that is killed between saving a post and storing the event loses that event. Only
  reconciliation finds such a change.
- Moving the site with a tool that rewrites `guid` values would cut the link between posts and deals.

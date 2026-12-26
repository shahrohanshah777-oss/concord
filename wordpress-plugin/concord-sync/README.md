# Concord Sync

The WordPress side of [Concord](../../README.md). It publishes property deals that come from the CRM,
and tells Concord when marketing changes a description or a photo. Needs WordPress 6.9 and PHP 8.3.

## What it does

- Adds a `property` post type with a public page per deal and an archive at `/properties/`.
- Shows price, address and stage read-only in wp-admin, marked "Managed by Concord — edit in CRM".
  Description and photos can be edited.
- Offers Concord a signed [REST API](../../docs/decisions/0007-wordpress-api.md).
- Stores a webhook for every change that Concord didn't make, and sends it in the background until
  Concord accepts it.
- Shows visitors only a description that Concord's listing guardrail has let through
  ([ADR 16](../../docs/decisions/0016-the-listing-guardrail-holds-copy-back.md)). The edit screen
  shows the verdict on the text as saved: passed, published with a warning, or blocked, with what
  was found. Until a new text's verdict arrives, visitors see the text that was last let through.
- Adds **Settings → Concord** with the webhook address, the shared secret, a connection test, the
  blocked descriptions with their reasons, and the last 20 webhooks.

## Installing it

`make up` in the repository installs WordPress with the plugin already active and configured. For any
other site:

1. Copy this folder to `wp-content/plugins/` and activate the plugin.
2. Turn on any permalink structure except "Plain", because the API uses `/wp-json/`.
3. Set the webhook address and the shared secret under **Settings → Concord**, or with WP-CLI, which
   reads the secret from standard input so that it stays out of your shell history:

   ```sh
   wp option update concord_sync_endpoint https://concord.example/webhooks/wordpress
   wp option update concord_sync_secret < secret.txt
   ```

4. Have a system cron job request `wp-cron.php` every minute. Otherwise webhooks only go out when
   someone visits the site.

After upgrading from a version without the listing guardrail, run `concord listings recheck` once:
until a post's first verdict arrives, visitors see no description on it.

Deactivating the plugin keeps all data. Deleting it removes its settings and its two tables, but
keeps the properties.

## Tests

Both need only Docker, and run on the same PHP and WordPress versions as the stack:

```sh
make test-php   # PHPUnit with WordPress's own test suite
make lint-php   # WordPress Coding Standards
```

The contract tests in `tests/contract` also run against this plugin, in the real WordPress of the
stack.

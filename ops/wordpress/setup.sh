#!/bin/sh
# Installs WordPress and switches the plugin on. Runs at every start and only does what is missing.
# Passwords go in through standard input, because arguments show up in process lists.
set -eu

if ! wp core is-installed; then
    printf '%s\n' "$LOGIN_PASSWORD" | wp core install --url="$SITE_URL" --title='Available properties' \
        --admin_user=admin --admin_email=admin@example.com --skip-email --prompt=admin_password > /dev/null
    wp site empty --yes
    wp rewrite structure '/%postname%/'
    echo 'Installed WordPress.'
fi

if ! wp user get marketing > /dev/null 2>&1; then
    printf '%s\n' "$LOGIN_PASSWORD" | wp user create marketing marketing@example.com \
        --role=editor --prompt=user_pass > /dev/null
    echo "Created the user 'marketing'."
fi

wp plugin is-active concord-sync || wp plugin activate concord-sync
wp option update concord_sync_endpoint "$CONCORD_ENDPOINT" > /dev/null
printf '%s' "$WORDPRESS_SHARED_SECRET" | wp option update concord_sync_secret > /dev/null
echo 'The plugin is active and configured.'

# The plugin's tests, on the same PHP and WordPress that the stack runs.
FROM composer:2.11.4 AS composer

FROM wordpress:7.2.0-php8.3-apache
COPY --from=composer /usr/bin/composer /usr/local/bin/composer
RUN apt-get update && apt-get install --yes --no-install-recommends unzip && rm -rf /var/lib/apt/lists/*
WORKDIR /plugin
ENV COMPOSER_ALLOW_SUPERUSER=1

COPY wordpress-plugin/concord-sync/composer.json wordpress-plugin/concord-sync/composer.lock ./
RUN composer install --no-interaction --no-progress

COPY wordpress-plugin/concord-sync/ ./
ENTRYPOINT []
CMD ["vendor/bin/phpunit"]

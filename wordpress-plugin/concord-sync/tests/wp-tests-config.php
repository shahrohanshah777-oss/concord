<?php
/**
 * Points the test suite at an empty database. It drops every table in there.
 *
 * @package Concord_Sync
 */

define( 'ABSPATH', '/usr/src/wordpress/' );
define( 'DB_NAME', getenv( 'TEST_DB_NAME' ) );
define( 'DB_USER', getenv( 'TEST_DB_USER' ) );
define( 'DB_PASSWORD', getenv( 'TEST_DB_PASSWORD' ) );
define( 'DB_HOST', getenv( 'TEST_DB_HOST' ) );
define( 'DB_CHARSET', 'utf8mb4' );
define( 'DB_COLLATE', '' );
define( 'WP_DEBUG', true );
define( 'WP_TESTS_DOMAIN', 'example.org' );
define( 'WP_TESTS_EMAIL', 'admin@example.org' );
define( 'WP_TESTS_TITLE', 'Concord tests' );
define( 'WP_PHP_BINARY', 'php' );

$table_prefix = 'wptests_'; // phpcs:ignore WordPress.WP.GlobalVariablesOverride.Prohibited -- The test suite expects it.

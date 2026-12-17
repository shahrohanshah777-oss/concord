<?php
/**
 * Loads WordPress's own test suite with this plugin active.
 *
 * @package Concord_Sync
 */

require_once dirname( __DIR__ ) . '/vendor/autoload.php';

define( 'WP_TESTS_CONFIG_FILE_PATH', __DIR__ . '/wp-tests-config.php' );

$concord_sync_test_library = dirname( __DIR__ ) . '/vendor/wp-phpunit/wp-phpunit';
require_once $concord_sync_test_library . '/includes/functions.php';
tests_add_filter(
	'muplugins_loaded',
	static function (): void {
		require dirname( __DIR__ ) . '/concord-sync.php';
	}
);
require $concord_sync_test_library . '/includes/bootstrap.php';
require_once __DIR__ . '/class-concord-test-case.php';

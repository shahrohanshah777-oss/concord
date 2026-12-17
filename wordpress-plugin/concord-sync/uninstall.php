<?php
/**
 * Runs when the plugin is deleted. Properties are kept, because they hold marketing's own work.
 *
 * @package Concord_Sync
 */

defined( 'WP_UNINSTALL_PLUGIN' ) || exit;

global $wpdb;
foreach ( array( 'concord_deliveries', 'concord_requests' ) as $concord_sync_table ) {
	$wpdb->query( $wpdb->prepare( 'DROP TABLE IF EXISTS %i', $wpdb->prefix . $concord_sync_table ) );
}
foreach ( array( 'concord_sync_db_version', 'concord_sync_endpoint', 'concord_sync_secret' ) as $concord_sync_option ) {
	delete_option( $concord_sync_option );
}

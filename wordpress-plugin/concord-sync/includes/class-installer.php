<?php
/**
 * Creates and upgrades the plugin's tables.
 *
 * @package Concord_Sync
 */

namespace Concord_Sync;

defined( 'ABSPATH' ) || exit;

/**
 * Creates and upgrades the plugin's tables.
 */
final class Installer {

	private const DB_VERSION        = '1';
	private const DB_VERSION_OPTION = 'concord_sync_db_version';

	/**
	 * Hook into WordPress.
	 */
	public static function register(): void {
		add_action( 'plugins_loaded', array( self::class, 'create_tables' ) );
	}

	/**
	 * Runs when the plugin is activated.
	 */
	public static function activate(): void {
		self::create_tables();
		Property::register_post_type();
		flush_rewrite_rules();
		Deliveries::schedule_hourly();
	}

	/**
	 * Runs when the plugin is deactivated. Waiting deliveries stay, and go out once it is back.
	 */
	public static function deactivate(): void {
		wp_clear_scheduled_hook( Deliveries::HOOK );
		wp_clear_scheduled_hook( Deliveries::HOURLY_HOOK );
		flush_rewrite_rules();
	}

	/**
	 * Create the tables, or upgrade them after a plugin update, which doesn't run activation hooks.
	 */
	public static function create_tables(): void {
		if ( self::DB_VERSION === get_option( self::DB_VERSION_OPTION ) ) {
			return;
		}
		global $wpdb;
		require_once ABSPATH . 'wp-admin/includes/upgrade.php';

		$charset = $wpdb->get_charset_collate();

		// Webhooks to Concord. Times are seconds since 1970.
		$deliveries = Deliveries::table();
		dbDelta(
			"CREATE TABLE $deliveries (
				id bigint(20) unsigned NOT NULL AUTO_INCREMENT,
				event_id char(36) NOT NULL,
				event varchar(32) NOT NULL,
				post_id bigint(20) unsigned NOT NULL,
				state varchar(16) NOT NULL,
				attempts int(10) unsigned NOT NULL DEFAULT 0,
				result varchar(255) NOT NULL DEFAULT '',
				created_at bigint(20) unsigned NOT NULL,
				next_attempt_at bigint(20) unsigned NOT NULL,
				PRIMARY KEY  (id),
				KEY state_next_attempt_at (state,next_attempt_at)
			) $charset;"
		);

		// Writes from Concord that we have already carried out.
		$requests = Rest_Api::table();
		dbDelta(
			"CREATE TABLE $requests (
				key_hash char(64) NOT NULL,
				request_hash char(64) NOT NULL,
				post_id bigint(20) unsigned NOT NULL,
				created_at bigint(20) unsigned NOT NULL,
				PRIMARY KEY  (key_hash),
				KEY created_at (created_at)
			) $charset;"
		);

		update_option( self::DB_VERSION_OPTION, self::DB_VERSION );
	}
}

<?php
/**
 * Where Concord is, and the secret we share with it.
 *
 * @package Concord_Sync
 */

namespace Concord_Sync;

defined( 'ABSPATH' ) || exit;

/**
 * Where Concord is, and the secret we share with it.
 *
 * Both are ordinary options, so they can be set on the settings page or with
 * `wp option update concord_sync_endpoint https://...`.
 */
final class Settings {

	public const GROUP    = 'concord_sync';
	public const ENDPOINT = 'concord_sync_endpoint';
	public const SECRET   = 'concord_sync_secret';

	private const SHORTEST_SECRET = 16;

	/**
	 * Hook into WordPress.
	 */
	public static function register(): void {
		// On init and not admin_init, so that values set with WP-CLI are checked as well.
		add_action( 'init', array( self::class, 'register_settings' ) );
	}

	/**
	 * Declare both options, with the function that checks new values.
	 */
	public static function register_settings(): void {
		register_setting(
			self::GROUP,
			self::ENDPOINT,
			array(
				'type'              => 'string',
				'default'           => '',
				'sanitize_callback' => array( self::class, 'clean_endpoint' ),
			)
		);
		register_setting(
			self::GROUP,
			self::SECRET,
			array(
				'type'              => 'string',
				'default'           => '',
				'sanitize_callback' => array( self::class, 'clean_secret' ),
			)
		);
	}

	/**
	 * The address that receives our webhooks, or an empty string.
	 */
	public static function endpoint(): string {
		return (string) get_option( self::ENDPOINT, '' );
	}

	/**
	 * The shared secret, or an empty string.
	 */
	public static function secret(): string {
		return (string) get_option( self::SECRET, '' );
	}

	/**
	 * Keep only web addresses.
	 *
	 * @param mixed $value The new value.
	 */
	public static function clean_endpoint( mixed $value ): string {
		return esc_url_raw( trim( (string) $value ), array( 'http', 'https' ) );
	}

	/**
	 * Keep the old secret if the new one is empty or too short to be safe.
	 *
	 * The settings page never shows the secret, so saving it unchanged sends an empty value.
	 *
	 * @param mixed $value The new value.
	 */
	public static function clean_secret( mixed $value ): string {
		$value = trim( (string) $value );
		if ( strlen( $value ) >= self::SHORTEST_SECRET ) {
			return $value;
		}
		if ( '' !== $value && function_exists( 'add_settings_error' ) ) {
			add_settings_error(
				self::SECRET,
				'too_short',
				/* translators: %d: number of characters */
				sprintf( __( 'The secret needs at least %d characters. The old one was kept.', 'concord-sync' ), self::SHORTEST_SECRET )
			);
		}
		return self::secret();
	}
}

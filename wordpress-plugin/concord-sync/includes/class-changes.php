<?php
/**
 * Notices when someone other than Concord changes a property.
 *
 * @package Concord_Sync
 */

namespace Concord_Sync;

defined( 'ABSPATH' ) || exit;

/**
 * Notices when someone other than Concord changes a property.
 *
 * Synced fields count too. Nobody can edit them in wp-admin, but other code and WP-CLI can, and
 * Concord can only correct what it hears about.
 */
final class Changes {

	/**
	 * What happened to each post during this request: post id => event.
	 *
	 * @var array<int, string>
	 */
	private static array $events = array();

	/**
	 * Hook into WordPress.
	 */
	public static function register(): void {
		add_action( 'save_post_' . Property::POST_TYPE, array( self::class, 'post_saved' ) );
		add_action( 'added_post_meta', array( self::class, 'meta_changed' ), 10, 3 );
		add_action( 'updated_post_meta', array( self::class, 'meta_changed' ), 10, 3 );
		add_action( 'deleted_post_meta', array( self::class, 'meta_changed' ), 10, 3 );
		add_action( 'trashed_post', array( self::class, 'post_deleted' ) );
		add_action( 'deleted_post', array( self::class, 'post_deleted' ), 10, 2 );
		// One save fires many of these hooks. Waiting for the end sends one event, and only after
		// every part of the change is stored.
		add_action( 'shutdown', array( self::class, 'queue_events' ) );
	}

	/**
	 * A property was saved.
	 *
	 * @param int $post_id The post.
	 */
	public static function post_saved( int $post_id ): void {
		self::record( $post_id, Deliveries::UPDATED );
	}

	/**
	 * A meta value of some post changed.
	 *
	 * @param int|int[] $meta_id  Not used.
	 * @param int       $post_id  The post.
	 * @param string    $meta_key The changed key.
	 */
	public static function meta_changed( mixed $meta_id, int $post_id, string $meta_key ): void {
		if ( in_array( $meta_key, Property::meta_keys(), true ) && Property::POST_TYPE === get_post_type( $post_id ) ) {
			self::record( $post_id, Deliveries::UPDATED );
		}
	}

	/**
	 * A post was deleted or put in the trash.
	 *
	 * @param int   $post_id The post.
	 * @param mixed $post    The post as it was, if it is gone for good.
	 */
	public static function post_deleted( int $post_id, mixed $post = null ): void {
		$post = $post instanceof \WP_Post ? $post : get_post( $post_id );
		if ( Property::POST_TYPE === $post?->post_type ) {
			self::record( $post_id, Deliveries::DELETED );
		}
	}

	/**
	 * Store this request's events, to be sent in the background.
	 */
	public static function queue_events(): void {
		$events       = self::$events;
		self::$events = array();
		foreach ( $events as $post_id => $event ) {
			if ( Deliveries::UPDATED === $event ) {
				Property::increase_version( $post_id );
			}
			Deliveries::add( $event, $post_id );
		}
		if ( $events ) {
			Deliveries::send_soon();
		}
	}

	/**
	 * Remember the last thing that happened to a post.
	 *
	 * @param int    $post_id The post.
	 * @param string $event   One of the events in Deliveries.
	 */
	private static function record( int $post_id, string $event ): void {
		if ( ! Property::is_concord_writing() ) {
			self::$events[ $post_id ] = $event;
		}
	}
}

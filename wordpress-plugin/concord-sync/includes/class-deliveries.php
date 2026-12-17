<?php
/**
 * Sends webhooks to Concord.
 *
 * @package Concord_Sync
 */

namespace Concord_Sync;

defined( 'ABSPATH' ) || exit;

/**
 * Sends webhooks to Concord.
 *
 * Events are stored first and sent by WP-Cron, so nobody waits for Concord while saving a post, and
 * nothing is lost while Concord is down.
 */
final class Deliveries {

	public const UPDATED = 'property.updated';
	public const DELETED = 'property.deleted';

	public const HOOK        = 'concord_sync_deliver';
	public const HOURLY_HOOK = 'concord_sync_hourly';

	public const PENDING   = 'pending';
	public const DELIVERED = 'delivered';
	public const FAILED    = 'failed';

	// Seconds.
	private const TIMEOUT       = 5;
	private const LONGEST_RUN   = 45;
	private const CLAIM         = 2 * MINUTE_IN_SECONDS;
	private const FIRST_RETRY   = 30;
	private const LONGEST_RETRY = HOUR_IN_SECONDS;
	private const GIVE_UP_AFTER = 3 * DAY_IN_SECONDS;
	private const KEEP_FOR      = 10 * DAY_IN_SECONDS;

	// Characters.
	private const LONGEST_RESULT = 255;

	/**
	 * Hook into WordPress.
	 */
	public static function register(): void {
		add_action( self::HOOK, array( self::class, 'run' ) );
		add_action( self::HOURLY_HOOK, array( self::class, 'run' ) );
		add_action( self::HOURLY_HOOK, array( self::class, 'delete_old' ) );
		add_action( 'init', array( self::class, 'schedule_hourly' ) );
	}

	/**
	 * The name of our table.
	 */
	public static function table(): string {
		global $wpdb;
		return $wpdb->prefix . 'concord_deliveries';
	}

	/**
	 * Once an hour we look for work even if the cron event for it got lost.
	 */
	public static function schedule_hourly(): void {
		if ( ! wp_next_scheduled( self::HOURLY_HOOK ) ) {
			wp_schedule_event( time(), 'hourly', self::HOURLY_HOOK );
		}
	}

	/**
	 * Store an event.
	 *
	 * @param string $event   What happened.
	 * @param int    $post_id To which post.
	 */
	public static function add( string $event, int $post_id ): void {
		global $wpdb;
		$wpdb->insert(
			self::table(),
			array(
				'event_id'        => wp_generate_uuid4(),
				'event'           => $event,
				'post_id'         => $post_id,
				'state'           => self::PENDING,
				'created_at'      => time(),
				'next_attempt_at' => time(),
			)
		);
	}

	/**
	 * Start sending in a separate process, without waiting for it.
	 */
	public static function send_soon(): void {
		self::schedule( time() );
		if ( ! wp_doing_cron() && ! ( defined( 'DISABLE_WP_CRON' ) && DISABLE_WP_CRON ) ) {
			spawn_cron();
		}
	}

	/**
	 * Send everything that is due, oldest first. Runs in WP-Cron.
	 */
	public static function run(): void {
		$stop_at  = time() + self::LONGEST_RUN;
		$answered = true;
		// Without an answer Concord can't be reached, and the others would only time out as well.
		while ( $answered && time() < $stop_at ) {
			$delivery = self::claim_next();
			if ( null === $delivery ) {
				break;
			}
			$answered = self::deliver( $delivery );
		}
		$next = self::next_due();
		if ( null !== $next ) {
			self::schedule( max( $next, time() + self::FIRST_RETRY ) );
		}
	}

	/**
	 * Send a signed webhook now and return the answer.
	 *
	 * @param array<string, mixed> $payload The body.
	 * @return array<string, mixed>|\WP_Error
	 */
	public static function post( array $payload ): array|\WP_Error {
		if ( '' === Settings::endpoint() || '' === Settings::secret() ) {
			return new \WP_Error( 'concord_not_configured', __( 'The address or the secret is not set.', 'concord-sync' ) );
		}
		$body = (string) wp_json_encode( $payload );
		return wp_remote_post(
			Settings::endpoint(),
			array(
				'body'        => $body,
				'headers'     => array( 'Content-Type' => 'application/json' ) + Signature::webhook_headers( $body ),
				'timeout'     => self::TIMEOUT,
				'redirection' => 0,
			)
		);
	}

	/**
	 * Whether the answer means that Concord has stored the event.
	 *
	 * @param array<string, mixed>|\WP_Error $response The answer.
	 */
	public static function is_accepted( array|\WP_Error $response ): bool {
		return 202 === wp_remote_retrieve_response_code( $response );
	}

	/**
	 * An answer in a few words, for people.
	 *
	 * @param array<string, mixed>|\WP_Error $response The answer.
	 */
	public static function describe( array|\WP_Error $response ): string {
		$text = is_wp_error( $response )
			? $response->get_error_message()
			: wp_remote_retrieve_response_code( $response ) . ' ' . wp_remote_retrieve_response_message( $response );
		return mb_substr( trim( $text ), 0, self::LONGEST_RESULT );
	}

	/**
	 * The latest deliveries, newest first.
	 *
	 * @param int $count How many.
	 * @return object[]
	 */
	public static function latest( int $count ): array {
		global $wpdb;
		return $wpdb->get_results( $wpdb->prepare( 'SELECT * FROM %i ORDER BY id DESC LIMIT %d', self::table(), $count ) );
	}

	/**
	 * Forget deliveries that were finished long ago.
	 */
	public static function delete_old(): void {
		global $wpdb;
		$wpdb->query(
			$wpdb->prepare(
				'DELETE FROM %i WHERE state <> %s AND created_at < %d',
				self::table(),
				self::PENDING,
				time() - self::KEEP_FOR
			)
		);
	}

	/**
	 * Send one event and store the result.
	 *
	 * @param object $delivery A row of our table, as it was before we claimed it.
	 * @return bool False if there was no answer at all.
	 */
	private static function deliver( object $delivery ): bool {
		global $wpdb;
		$response = self::post(
			array(
				'event_id' => $delivery->event_id,
				'event'    => $delivery->event,
				'post_id'  => (int) $delivery->post_id,
			)
		);
		$changes  = array( 'result' => self::describe( $response ) );
		if ( self::is_accepted( $response ) ) {
			$changes['state'] = self::DELIVERED;
		} elseif ( time() - $delivery->created_at > self::GIVE_UP_AFTER ) {
			$changes['state'] = self::FAILED;
		} else {
			// Every other answer is retried, even a 401: someone may be about to correct the secret.
			$doublings = min( (int) $delivery->attempts, 10 );
			$wait      = min( self::LONGEST_RETRY, self::FIRST_RETRY * 2 ** $doublings );

			$changes['next_attempt_at'] = time() + $wait;
		}
		$wpdb->update( self::table(), $changes, array( 'id' => $delivery->id ) );
		return ! is_wp_error( $response );
	}

	/**
	 * Take the oldest event that is due, so that no other process sends it at the same time. If we
	 * die, it is due again after a while. The event id stays the same, so Concord spots a repeat.
	 */
	private static function claim_next(): ?object {
		global $wpdb;
		do {
			$delivery = $wpdb->get_row(
				$wpdb->prepare(
					'SELECT * FROM %i WHERE state = %s AND next_attempt_at <= %d ORDER BY id LIMIT 1',
					self::table(),
					self::PENDING,
					time()
				)
			);
			if ( null === $delivery ) {
				return null;
			}
			$is_ours = $wpdb->update(
				self::table(),
				array(
					'next_attempt_at' => time() + self::CLAIM,
					'attempts'        => $delivery->attempts + 1,
				),
				array(
					'id'              => $delivery->id,
					'next_attempt_at' => $delivery->next_attempt_at,
				)
			);
		} while ( ! $is_ours );
		return $delivery;
	}

	/**
	 * When the next event is due, or null if none is waiting.
	 */
	private static function next_due(): ?int {
		global $wpdb;
		$next = $wpdb->get_var(
			$wpdb->prepare( 'SELECT MIN(next_attempt_at) FROM %i WHERE state = %s', self::table(), self::PENDING )
		);
		return null === $next ? null : (int) $next;
	}

	/**
	 * Make sure we run at this time or earlier.
	 *
	 * WordPress ignores an event that is within 10 minutes of the same event, so a retry planned for
	 * later would block this one. That is why it's removed first.
	 *
	 * @param int $at When to run.
	 */
	private static function schedule( int $at ): void {
		$planned = wp_next_scheduled( self::HOOK );
		if ( $planned && $planned <= $at ) {
			return;
		}
		wp_clear_scheduled_hook( self::HOOK );
		wp_schedule_single_event( $at, self::HOOK );
	}
}

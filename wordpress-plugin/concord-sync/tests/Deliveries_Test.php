<?php
/**
 * How events reach Concord.
 *
 * @package Concord_Sync
 */

use Concord_Sync\Deliveries;
use Concord_Sync\Settings;

/**
 * How events reach Concord.
 */
final class Deliveries_Test extends Concord_Test_Case {

	/**
	 * The latest event.
	 */
	private function latest(): object {
		return Deliveries::latest( 1 )[0];
	}

	/**
	 * Pretend that time has passed.
	 *
	 * @param int $seconds How much.
	 */
	private function wait( int $seconds ): void {
		global $wpdb;
		$wpdb->query(
			$wpdb->prepare(
				'UPDATE %i SET next_attempt_at = next_attempt_at - %d, created_at = created_at - %d',
				Deliveries::table(),
				$seconds,
				$seconds
			)
		);
	}

	public function test_an_event_is_sent_once_and_signed(): void {
		Deliveries::add( Deliveries::UPDATED, 12 );

		Deliveries::run();
		Deliveries::run();

		$this->assertCount( 1, $this->sent );
		$this->assertSame( self::ENDPOINT, $this->sent[0]['url'] );
		$body    = $this->sent[0]['args']['body'];
		$headers = $this->sent[0]['args']['headers'];
		$payload = json_decode( $body, true );
		$this->assertSame( array( 'property.updated', 12 ), array( $payload['event'], $payload['post_id'] ) );
		$this->assertSame(
			'sha256=' . hash_hmac( 'sha256', $headers['X-Concord-Timestamp'] . '.' . $body, self::SECRET ),
			$headers['X-Concord-Signature']
		);
		$this->assertSame( 'delivered', $this->latest()->state );
		$this->assertSame( '202 Accepted', $this->latest()->result );
	}

	public function test_saving_a_post_does_not_contact_concord_but_schedules_it_for_now(): void {
		$post = $this->put_post();
		wp_update_post(
			array(
				'ID'           => $post->ID,
				'post_content' => 'Sunny',
			)
		);

		$this->assertCount( 1, $this->events() );

		$this->assertSame( array(), $this->sent );
		$this->assertSame( 'pending', $this->latest()->state );
		$this->assertLessThanOrEqual( time(), wp_next_scheduled( Deliveries::HOOK ) );
	}

	public function test_a_failed_event_is_retried_with_the_same_id_and_growing_delays(): void {
		$this->answer = 503;
		Deliveries::add( Deliveries::UPDATED, 12 );

		foreach ( array( 30, 60, 120, 240, 480, 960, 1920, 3600, 3600 ) as $earlier_attempts => $delay ) {
			Deliveries::run();
			$this->assertCount( $earlier_attempts + 1, $this->sent );
			$this->assertEqualsWithDelta( $delay, $this->latest()->next_attempt_at - time(), 2 );
			Deliveries::run(); // Too early, so nothing is sent.
			$this->wait( HOUR_IN_SECONDS + 1 );
		}
		$this->answer = 202;
		Deliveries::run();

		$this->assertSame( 'delivered', $this->latest()->state );
		$this->assertCount( 10, $this->sent );
		$event_ids = array_map(
			static fn( array $request ): string => json_decode( $request['args']['body'] )->event_id,
			$this->sent
		);
		$this->assertCount( 1, array_unique( $event_ids ) );
	}

	public function test_while_concord_is_unreachable_only_one_event_is_tried(): void {
		$this->answer = new WP_Error( 'http_request_failed', 'Connection refused' );
		Deliveries::add( Deliveries::UPDATED, 1 );
		Deliveries::add( Deliveries::UPDATED, 2 );

		Deliveries::run();

		$this->assertCount( 1, $this->sent );
		$this->assertSame( 'Connection refused', Deliveries::latest( 2 )[1]->result );
		$this->assertGreaterThan( time(), wp_next_scheduled( Deliveries::HOOK ) );

		$this->answer = 202;
		$this->wait( MINUTE_IN_SECONDS );
		Deliveries::run();
		$this->assertSame( array( 'delivered', 'delivered' ), array_column( Deliveries::latest( 2 ), 'state' ) );
	}

	public function test_a_new_event_does_not_wait_for_a_retry_planned_for_later(): void {
		$this->answer = 503;
		Deliveries::add( Deliveries::UPDATED, 1 );
		Deliveries::run();
		$this->assertGreaterThan( time(), wp_next_scheduled( Deliveries::HOOK ) );

		Deliveries::add( Deliveries::UPDATED, 2 );
		Deliveries::send_soon();

		$this->assertLessThanOrEqual( time(), wp_next_scheduled( Deliveries::HOOK ) );
	}

	public function test_an_event_is_given_up_after_three_days(): void {
		$this->answer = 401;
		Deliveries::add( Deliveries::UPDATED, 12 );

		$this->wait( 3 * DAY_IN_SECONDS - MINUTE_IN_SECONDS );
		Deliveries::run();
		$this->assertSame( 'pending', $this->latest()->state );

		$this->wait( HOUR_IN_SECONDS );
		Deliveries::run();
		$this->assertSame( 'failed', $this->latest()->state );
		$this->assertSame( '401 Unauthorized', $this->latest()->result );
	}

	public function test_events_wait_until_the_plugin_is_configured(): void {
		delete_option( Settings::ENDPOINT );
		Deliveries::add( Deliveries::UPDATED, 12 );

		Deliveries::run();

		$this->assertSame( array(), $this->sent );
		$this->assertSame( 'pending', $this->latest()->state );
	}

	public function test_only_old_finished_events_are_deleted(): void {
		Deliveries::add( Deliveries::UPDATED, 1 );
		Deliveries::run();
		Deliveries::add( Deliveries::UPDATED, 2 );
		$this->wait( 11 * DAY_IN_SECONDS );
		Deliveries::add( Deliveries::UPDATED, 3 );
		Deliveries::delete_old();

		$this->assertSame( array( '3', '2' ), array_column( Deliveries::latest( 10 ), 'post_id' ) );
	}
}

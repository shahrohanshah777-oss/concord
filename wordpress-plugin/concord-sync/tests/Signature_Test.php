<?php
/**
 * Who may call the REST API.
 *
 * @package Concord_Sync
 */

use Concord_Sync\Property;
use Concord_Sync\Settings;
use PHPUnit\Framework\Attributes\DataProvider;

/**
 * Who may call the REST API.
 */
final class Signature_Test extends Concord_Test_Case {

	public function test_a_signed_request_is_accepted(): void {
		$this->assertSame( 200, $this->request( 'GET', '/properties?limit=1' )->get_status() );
	}

	/**
	 * What an attacker might change.
	 *
	 * @return array<string, array{array<string, mixed>}>
	 */
	public static function forgeries(): array {
		$other_body = '{"fields":{},"on_create":{}}';
		$path       = '/wp-json/concord/v1/properties/';
		return array(
			'signed with another secret' => array( array( 'secret' => 'some-other-secret-entirely' ) ),
			'another body'               => array( array( 'body' => $other_body ) ),
			'another deal'               => array( array( 'target' => $path . '00000000-0000-0000-0000-000000000000' ) ),
			'an added query string'      => array( array( 'target' => $path . self::DEAL_ID . '?x=1' ) ),
			'another idempotency key'    => array( array( 'key' => 'another-key' ) ),
			'another method'             => array( array( 'method' => 'GET' ) ),
			'another timestamp'          => array( array( 'timestamp' => (string) ( time() + MINUTE_IN_SECONDS ) ) ),
			'no timestamp'               => array( array( 'timestamp' => '' ) ),
			'signed six minutes ago'     => array( array( 'sign_at' => time() - 6 * MINUTE_IN_SECONDS ) ),
			'signed in the future'       => array( array( 'sign_at' => time() + HOUR_IN_SECONDS ) ),
		);
	}

	/**
	 * A forged request must not get through.
	 *
	 * @param array<string, mixed> $forge What was changed.
	 */
	#[DataProvider( 'forgeries' )]
	public function test_a_forged_request_is_refused_and_changes_nothing( array $forge ): void {
		$body = array(
			'fields'    => $this->fields(),
			'on_create' => (object) array(),
		);

		$response = $this->request( 'PUT', '/properties/' . self::DEAL_ID, $body, 'key', $forge );

		$this->assertSame( 401, $response->get_status() );
		$this->assertSame( array(), Property::page( 0, 10 ) );
	}

	public function test_without_a_secret_nobody_gets_in_and_concord_is_told_to_wait(): void {
		delete_option( Settings::SECRET );

		$response = $this->request( 'GET', '/properties', null, '', array( 'secret' => '' ) );

		$this->assertSame( 503, $response->get_status() );
	}
}

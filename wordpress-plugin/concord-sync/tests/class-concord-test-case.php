<?php
/**
 * Shared helpers.
 *
 * @package Concord_Sync
 */

use Concord_Sync\Changes;
use Concord_Sync\Deliveries;
use Concord_Sync\Property;
use Concord_Sync\Settings;

/**
 * A configured plugin, and requests signed the way Concord signs them.
 */
abstract class Concord_Test_Case extends WP_UnitTestCase {

	protected const SECRET   = 'a-secret-for-the-plugin-tests';
	protected const ENDPOINT = 'https://concord.example/webhooks/wordpress';
	protected const DEAL_ID  = '7d0f6a52-4f43-4be5-9f0c-0c8c1b0f2c11';

	/**
	 * Every HTTP request the plugin made.
	 *
	 * @var array<int, array{url: string, args: array<string, mixed>}>
	 */
	protected array $sent = array();

	/**
	 * How those requests are answered: a status code, or an error.
	 *
	 * @var int|WP_Error
	 */
	protected int|WP_Error $answer = 202;

	public function set_up(): void {
		parent::set_up();
		add_filter( 'pre_http_request', array( $this, 'record_http' ), 10, 3 );
		update_option( Settings::SECRET, self::SECRET );
		update_option( Settings::ENDPOINT, self::ENDPOINT );
	}

	public function tear_down(): void {
		Changes::queue_events(); // They are remembered in PHP, so rolling back the database isn't enough.
		parent::tear_down();
	}

	/**
	 * Stands in for the network.
	 *
	 * @param mixed                $response Not used.
	 * @param array<string, mixed> $args     Arguments of the request.
	 * @param string               $url      Its address.
	 */
	public function record_http( mixed $response, array $args, string $url ): array|WP_Error {
		$this->sent[] = array(
			'url'  => $url,
			'args' => $args,
		);
		if ( is_wp_error( $this->answer ) ) {
			return $this->answer;
		}
		return array(
			'response' => array(
				'code'    => $this->answer,
				'message' => get_status_header_desc( $this->answer ),
			),
			'headers'  => array(),
			'body'     => '',
			'cookies'  => array(),
		);
	}

	/**
	 * The synced fields of a typical listed deal.
	 *
	 * @param array<string, mixed> $changes What should be different.
	 * @return array<string, mixed>
	 */
	protected function fields( array $changes = array() ): array {
		return $changes + array(
			'address'      => array(
				'street' => '12 Elm St',
				'city'   => 'Austin',
				'state'  => 'TX',
				'zip'    => '78701',
			),
			'asking_price' => 45000000,
			'stage'        => 'Listed',
			'published'    => true,
		);
	}

	/**
	 * Send a signed request to the REST API.
	 *
	 * @param string                    $method HTTP method.
	 * @param string                    $path   Path below /concord/v1, with the query string.
	 * @param array<string, mixed>|null $body   The body.
	 * @param string                    $key    Idempotency key.
	 * @param array<string, mixed>      $forge  `sign_at` and `secret` to sign with. All others are
	 *                                          changed after signing.
	 */
	protected function request( string $method, string $path, ?array $body = null, string $key = '', array $forge = array() ): WP_REST_Response {
		$sent      = array(
			'timestamp' => (string) ( $forge['sign_at'] ?? time() ),
			'method'    => $method,
			'target'    => "/wp-json/concord/v1$path",
			'key'       => $key,
			'body'      => null === $body ? '' : wp_json_encode( $body ),
		);
		$signature = 'sha256=' . hash_hmac( 'sha256', implode( "\n", $sent ), $forge['secret'] ?? self::SECRET );
		$sent      = array_intersect_key( $forge, $sent ) + $sent;

		$_SERVER['REQUEST_URI'] = wp_slash( $sent['target'] );

		$url     = wp_parse_url( $sent['target'] );
		$request = new WP_REST_Request( $sent['method'], substr( $url['path'], strlen( '/wp-json' ) ) );
		wp_parse_str( $url['query'] ?? '', $query );
		$request->set_query_params( $query );
		$request->set_body( $sent['body'] );
		$request->set_header( 'Content-Type', 'application/json' );
		$request->set_header( 'X-Concord-Timestamp', $sent['timestamp'] );
		$request->set_header( 'X-Concord-Signature', $signature );
		if ( '' !== $sent['key'] ) {
			$request->set_header( 'Idempotency-Key', $sent['key'] );
		}
		return rest_do_request( $request );
	}

	/**
	 * Write a deal the way Concord does.
	 *
	 * @param array<string, mixed> $changes   Differences from a typical listed deal.
	 * @param array<string, mixed> $on_create Description and photos for a new post.
	 * @param string               $key       Idempotency key; a new one by default.
	 * @param string               $deal_id   Which deal.
	 */
	protected function put( array $changes = array(), array $on_create = array(), string $key = '', string $deal_id = self::DEAL_ID ): WP_REST_Response {
		$body = array(
			'fields'    => $this->fields( $changes ),
			'on_create' => (object) $on_create,
		);
		return $this->request( 'PUT', "/properties/$deal_id", $body, '' === $key ? wp_generate_uuid4() : $key );
	}

	/**
	 * Write a deal and return its post.
	 *
	 * @param array<string, mixed> $changes   Differences from a typical listed deal.
	 * @param array<string, mixed> $on_create Description and photos for a new post.
	 * @param string               $deal_id   Which deal.
	 */
	protected function put_post( array $changes = array(), array $on_create = array(), string $deal_id = self::DEAL_ID ): WP_Post {
		$response = $this->put( $changes, $on_create, '', $deal_id );
		$this->assertSame( 200, $response->get_status(), (string) wp_json_encode( $response->get_data() ) );
		return get_post( $response->get_data()['post_id'] );
	}

	/**
	 * The fields Concord would read now.
	 *
	 * @param int $post_id The post.
	 * @return array<string, mixed>
	 */
	protected function read( int $post_id ): array {
		return Property::read( get_post( $post_id ) )['fields'];
	}

	/**
	 * The events stored so far in this test, oldest first. Pretends that the request ends now.
	 *
	 * @return array<int, array{string, int}>
	 */
	protected function events(): array {
		Changes::queue_events();
		return array_map(
			static fn( object $delivery ): array => array( $delivery->event, (int) $delivery->post_id ),
			array_reverse( Deliveries::latest( 100 ) )
		);
	}
}

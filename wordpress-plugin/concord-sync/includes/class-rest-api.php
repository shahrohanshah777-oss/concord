<?php
/**
 * The REST API that Concord uses.
 *
 * @package Concord_Sync
 */

namespace Concord_Sync;

defined( 'ABSPATH' ) || exit;

/**
 * The REST API that Concord uses. docs/decisions/0007 describes it.
 */
final class Rest_Api {

	private const ROUTES  = 'concord/v1';
	private const DEAL_ID = '(?P<deal_id>[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})';

	// Seconds.
	private const REMEMBER_KEYS_FOR = DAY_IN_SECONDS;
	private const LOCK_TIMEOUT      = 5;

	private const LARGEST_PAGE = 100;

	private const STAGES = array( 'Lead', 'UnderReview', 'Listed', 'UnderContract', 'Sold', 'Withdrawn' );

	/**
	 * Hook into WordPress.
	 */
	public static function register(): void {
		add_action( 'rest_api_init', array( self::class, 'register_routes' ) );
		add_action( Deliveries::HOURLY_HOOK, array( self::class, 'delete_old_keys' ) );
	}

	/**
	 * The name of the table with the idempotency keys we have seen.
	 */
	public static function table(): string {
		global $wpdb;
		return $wpdb->prefix . 'concord_requests';
	}

	/**
	 * Declare the routes. All of them need a signature.
	 */
	public static function register_routes(): void {
		$routes = array(
			array( 'GET', '/posts/(?P<post_id>\d+)', 'get_post' ),
			array( 'GET', '/properties', 'list_properties' ),
			array( 'GET', '/properties/' . self::DEAL_ID, 'get_property' ),
			array( 'PUT', '/properties/' . self::DEAL_ID, 'put_property' ),
		);
		foreach ( $routes as [ $method, $path, $callback ] ) {
			register_rest_route(
				self::ROUTES,
				$path,
				array(
					'methods'             => $method,
					'callback'            => array( self::class, $callback ),
					'permission_callback' => array( Signature::class, 'check' ),
				)
			);
		}
	}

	/**
	 * GET /posts/{post_id}
	 *
	 * @param \WP_REST_Request $request The request.
	 * @return array<string, mixed>|\WP_Error
	 */
	public static function get_post( \WP_REST_Request $request ): array|\WP_Error {
		return self::render( get_post( (int) $request['post_id'] ) );
	}

	/**
	 * GET /properties/{deal_id}
	 *
	 * @param \WP_REST_Request $request The request.
	 * @return array<string, mixed>|\WP_Error
	 */
	public static function get_property( \WP_REST_Request $request ): array|\WP_Error {
		return self::render( Property::find( $request['deal_id'] ) );
	}

	/**
	 * GET /properties?after={post_id}&limit={count}
	 *
	 * Pages continue after a post id and not at an offset, so posts that are created or deleted
	 * meanwhile can't make the reader skip any.
	 *
	 * @param \WP_REST_Request $request The request.
	 * @return array<string, mixed>
	 */
	public static function list_properties( \WP_REST_Request $request ): array {
		$limit = min( self::LARGEST_PAGE, max( 1, (int) ( $request['limit'] ?? self::LARGEST_PAGE ) ) );
		$ids   = Property::page( (int) $request['after'], $limit );
		// A post deleted just now is left out, but must not make the page look like the last one.
		$posts = array_filter( array_map( 'get_post', $ids ) );
		return array(
			'properties' => array_values( array_map( array( Property::class, 'read' ), $posts ) ),
			'next'       => count( $ids ) === $limit ? end( $ids ) : null,
		);
	}

	/**
	 * PUT /properties/{deal_id}
	 *
	 * @param \WP_REST_Request $request The request.
	 * @return array<string, mixed>|\WP_Error
	 */
	public static function put_property( \WP_REST_Request $request ): array|\WP_Error {
		$key = (string) $request->get_header( 'idempotency_key' );
		if ( '' === $key ) {
			return self::error( 400, 'concord_invalid', 'The Idempotency-Key header is required.' );
		}
		$schema = self::body_schema();
		$body   = $request->get_json_params();
		$valid  = rest_validate_value_from_schema( $body, $schema, 'body' );
		if ( is_wp_error( $valid ) ) {
			return self::error( 400, 'concord_invalid', $valid->get_error_message() );
		}
		// Validation also lets "false" pass as a boolean. This turns it into a real one.
		$body = rest_sanitize_value_from_schema( $body, $schema, 'body' );

		$deal_id = $request['deal_id'];
		// Two requests for a new deal would otherwise both find no post, and both create one.
		if ( ! self::lock( $deal_id ) ) {
			return self::error( 503, 'concord_busy', 'Another request for this deal is still running.' );
		}
		try {
			$request_hash = hash( 'sha256', $deal_id . $request->get_body() );
			$known        = self::find_key( $key );
			if ( null === $known ) {
				$post_id = Property::write( $deal_id, $body['fields'], $body['on_create'], $body['listing_check'] ?? null );
				self::remember_key( $key, $request_hash, $post_id );
				return array( 'post_id' => $post_id );
			}
			if ( $known->request_hash !== $request_hash ) {
				return self::error( 422, 'concord_key_reused', 'This Idempotency-Key belongs to a different request.' );
			}
			return array( 'post_id' => (int) $known->post_id );
		} catch ( \RuntimeException $error ) {
			return self::error( 500, 'concord_not_saved', $error->getMessage() );
		} finally {
			self::unlock( $deal_id );
		}
	}

	/**
	 * Forget keys after a day.
	 */
	public static function delete_old_keys(): void {
		global $wpdb;
		$wpdb->query(
			$wpdb->prepare( 'DELETE FROM %i WHERE created_at < %d', self::table(), time() - self::REMEMBER_KEYS_FOR )
		);
	}

	/**
	 * A property as a response, or the 404 that means: this post doesn't exist.
	 *
	 * WordPress answers 404 as well while this plugin is switched off. Concord tells the two apart by
	 * the code, because it recreates posts that were deleted.
	 *
	 * @param \WP_Post|null $post The post.
	 * @return array<string, mixed>|\WP_Error
	 */
	private static function render( ?\WP_Post $post ): array|\WP_Error {
		if ( Property::POST_TYPE !== $post?->post_type || 'trash' === $post->post_status ) {
			return self::error( 404, 'concord_not_found', 'There is no such property.' );
		}
		return Property::read( $post );
	}

	/**
	 * What a PUT must look like. Anything we don't know is refused, so a field that was never meant
	 * for a public website can't be stored here by mistake.
	 *
	 * @return array<string, mixed>
	 */
	private static function body_schema(): array {
		$text   = array( 'type' => 'string' );
		$strict = static fn( array $properties, array $required ): array => array(
			'type'                 => 'object',
			'properties'           => $properties,
			'required'             => $required,
			'additionalProperties' => false,
		);

		$address = array_fill_keys( array( 'street', 'city', 'state', 'zip' ), $text );
		$fields  = array(
			'address'      => $strict( $address, array_keys( $address ) ),
			'asking_price' => array(
				'type'    => array( 'integer', 'null' ),
				'minimum' => 1,
			),
			'stage'        => array(
				'type' => 'string',
				'enum' => self::STAGES,
			),
			'published'    => array( 'type' => 'boolean' ),
		);
		$owned   = array(
			'public_description' => $text,
			'photo_urls'         => array(
				'type'  => 'array',
				'items' => $text,
			),
		);
		return $strict(
			array(
				'fields'        => $strict( $fields, array_keys( $fields ) ),
				'on_create'     => $strict( $owned, array() ),
				'listing_check' => Listing_Check::schema(),
			),
			array( 'fields', 'on_create' )
		);
	}

	/**
	 * What we did for this key, if we have seen it in the last day.
	 *
	 * @param string $key The Idempotency-Key header.
	 */
	private static function find_key( string $key ): ?object {
		global $wpdb;
		return $wpdb->get_row(
			$wpdb->prepare(
				'SELECT * FROM %i WHERE key_hash = %s AND created_at >= %d',
				self::table(),
				hash( 'sha256', $key ),
				time() - self::REMEMBER_KEYS_FOR
			)
		);
	}

	/**
	 * Remember that we did this. If we die before it is stored, the retry does the same write again,
	 * which changes nothing.
	 *
	 * @param string $key          The Idempotency-Key header.
	 * @param string $request_hash Hash of the request it came with.
	 * @param int    $post_id      Our answer.
	 */
	private static function remember_key( string $key, string $request_hash, int $post_id ): void {
		global $wpdb;
		$wpdb->replace(
			self::table(),
			array(
				'key_hash'     => hash( 'sha256', $key ),
				'request_hash' => $request_hash,
				'post_id'      => $post_id,
				'created_at'   => time(),
			)
		);
	}

	/**
	 * Wait for our turn to change a deal's post. MySQL frees the lock itself if we die.
	 *
	 * @param string $deal_id The deal.
	 */
	private static function lock( string $deal_id ): bool {
		global $wpdb;
		return '1' === $wpdb->get_var(
			$wpdb->prepare( 'SELECT GET_LOCK(%s, %d)', self::lock_name( $deal_id ), self::LOCK_TIMEOUT )
		);
	}

	/**
	 * Let the next request change the deal's post.
	 *
	 * @param string $deal_id The deal.
	 */
	private static function unlock( string $deal_id ): void {
		global $wpdb;
		$wpdb->get_var( $wpdb->prepare( 'SELECT RELEASE_LOCK(%s)', self::lock_name( $deal_id ) ) );
	}

	/**
	 * Every site on a MySQL server shares the same locks, and a name can have 64 characters at most.
	 *
	 * @param string $deal_id The deal.
	 */
	private static function lock_name( string $deal_id ): string {
		return 'concord_' . md5( DB_NAME . self::table() . $deal_id );
	}

	/**
	 * An error response.
	 *
	 * @param int    $status  HTTP status.
	 * @param string $code    For programs.
	 * @param string $message For people.
	 */
	private static function error( int $status, string $code, string $message ): \WP_Error {
		return new \WP_Error( $code, $message, array( 'status' => $status ) );
	}
}

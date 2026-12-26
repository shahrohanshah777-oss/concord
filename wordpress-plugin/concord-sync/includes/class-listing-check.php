<?php
/**
 * The listing guardrail's verdict on a property's description, and the copy visitors see.
 *
 * @package Concord_Sync
 */

namespace Concord_Sync;

defined( 'ABSPATH' ) || exit;

/**
 * Visitors see only a description that Concord's guardrail has checked and doesn't block.
 *
 * Concord sends a verdict with every write. It names the description it is about by a hash, so a
 * verdict on older text can't let newer text through. Until the verdict on the current text
 * arrives, visitors keep seeing the copy that was last let through. docs/decisions/0016 explains it.
 */
final class Listing_Check {

	// The verdict, as Concord sent it.
	public const VERDICT = '_concord_listing_check';
	// What visitors see, as plain text.
	public const SHOWN = '_concord_shown_description';
	// The verdict's outcome, on its own, so that blocked listings can be found.
	public const OUTCOME = '_concord_listing_outcome';

	public const OUTCOMES = array( 'pass', 'flag', 'block' );

	/**
	 * What a verdict must look like.
	 *
	 * @return array<string, mixed>
	 */
	public static function schema(): array {
		$text     = array( 'type' => 'string' );
		$nullable = array( 'type' => array( 'string', 'null' ) );
		$finding  = array(
			'type'                 => 'object',
			'properties'           => array(
				'kind'           => array(
					'type' => 'string',
					'enum' => array( 'leak', 'fair_housing', 'contact', 'instructions' ),
				),
				'severity'       => array(
					'type' => 'string',
					'enum' => array( 'block', 'flag' ),
				),
				'quote'          => $text,
				'source'         => array(
					'type' => 'string',
					'enum' => array( 'rules', 'model' ),
				),
				'explanation'    => $text,
				'rule'           => $nullable,
				'field'          => $nullable,
				'characteristic' => $nullable,
			),
			'required'             => array( 'kind', 'severity', 'quote', 'source', 'explanation' ),
			'additionalProperties' => false,
		);
		return array(
			'type'                 => 'object',
			'properties'           => array(
				'state'              => array(
					'type' => 'string',
					'enum' => array( 'checking', 'done' ),
				),
				'outcome'            => array(
					'type' => 'string',
					'enum' => self::OUTCOMES,
				),
				'verified'           => array( 'type' => 'boolean' ),
				'findings'           => array(
					'type'  => 'array',
					'items' => $finding,
				),
				'description_sha256' => array(
					'type'    => 'string',
					'pattern' => '^[0-9a-f]{64}$',
				),
				'checked_by'         => $text,
				'checked_at'         => $text,
			),
			'required'             => array( 'state', 'outcome', 'verified', 'findings', 'description_sha256' ),
			'additionalProperties' => false,
		);
	}

	/**
	 * Keep a verdict, and let its text through if it is about the current text and doesn't block it.
	 *
	 * @param int                  $post_id The post.
	 * @param array<string, mixed> $verdict As Concord sent it.
	 */
	public static function store( int $post_id, array $verdict ): void {
		update_post_meta( $post_id, self::VERDICT, wp_slash( $verdict ) );
		update_post_meta( $post_id, self::OUTCOME, 'done' === $verdict['state'] ? $verdict['outcome'] : 'checking' );
		self::apply( $post_id );
	}

	/**
	 * Show the current text to visitors if its verdict lets it through, or nothing if it blocks it.
	 *
	 * @param int $post_id The post.
	 */
	public static function apply( int $post_id ): void {
		$verdict = self::verdict( $post_id );
		$text    = self::current_text( $post_id );
		if ( null === $verdict || ! self::is_about( $verdict, $text ) || 'done' !== $verdict['state'] ) {
			return;
		}
		update_post_meta( $post_id, self::SHOWN, wp_slash( 'block' === $verdict['outcome'] ? '' : $text ) );
	}

	/**
	 * The verdict Concord sent last, if any.
	 *
	 * @param int $post_id The post.
	 * @return array<string, mixed>|null
	 */
	public static function verdict( int $post_id ): ?array {
		$verdict = get_post_meta( $post_id, self::VERDICT, true );
		return is_array( $verdict ) ? $verdict : null;
	}

	/**
	 * Whether a verdict is about this text, and not an older or newer one.
	 *
	 * @param array<string, mixed> $verdict The verdict.
	 * @param string               $text    The description.
	 */
	public static function is_about( array $verdict, string $text ): bool {
		return hash_equals( (string) $verdict['description_sha256'], hash( 'sha256', $text ) );
	}

	/**
	 * What visitors may see of the description, as plain text.
	 *
	 * @param int $post_id The post.
	 */
	public static function shown_text( int $post_id ): string {
		return (string) get_post_meta( $post_id, self::SHOWN, true );
	}

	/**
	 * The description as marketing last saved it, as plain text.
	 *
	 * @param int $post_id The post.
	 */
	public static function current_text( int $post_id ): string {
		return Property::to_text( (string) get_post_field( 'post_content', $post_id, 'raw' ) );
	}

	/**
	 * The posts whose current verdict blocks their copy, newest first.
	 *
	 * @param int $limit How many at most.
	 * @return \WP_Post[]
	 */
	public static function blocked( int $limit ): array {
		return get_posts(
			array(
				'post_type'      => Property::POST_TYPE,
				'post_status'    => array( 'publish', 'draft' ),
				'posts_per_page' => $limit,
				'orderby'        => 'modified',
				'meta_key'       => self::OUTCOME, // phpcs:ignore WordPress.DB.SlowDBQuery.slow_db_query_meta_key -- Few posts, and only on an admin page.
				'meta_value'     => 'block', // phpcs:ignore WordPress.DB.SlowDBQuery.slow_db_query_meta_value -- As above.
			)
		);
	}
}

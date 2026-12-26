<?php
/**
 * The `property` post type: one post per deal.
 *
 * @package Concord_Sync
 */

namespace Concord_Sync;

defined( 'ABSPATH' ) || exit;

/**
 * The `property` post type: one post per deal.
 *
 * WordPress owns the description (the post content) and the photos. Everything else belongs to the
 * CRM and is only written here, by Concord.
 */
final class Property {

	public const POST_TYPE = 'property';

	public const PHOTO_URLS = '_concord_photo_urls';

	private const ADDRESS_KEYS = array(
		'street' => '_concord_street',
		'city'   => '_concord_city',
		'state'  => '_concord_state',
		'zip'    => '_concord_zip',
	);

	// In cents.
	private const ASKING_PRICE = '_concord_asking_price';
	private const STAGE        = '_concord_stage';
	private const PUBLISHED    = '_concord_published';

	// Grows with every save. A post without it was never completely created.
	private const VERSION = '_concord_version';

	private const GUID_PREFIX = 'urn:uuid:';

	/**
	 * Whether Concord is the one making changes right now.
	 *
	 * @var bool
	 */
	private static bool $concord_is_writing = false;

	/**
	 * Hook into WordPress.
	 */
	public static function register(): void {
		add_action( 'init', array( self::class, 'register_post_type' ) );
		add_filter( 'wp_insert_post_data', array( self::class, 'keep_synced_columns' ), 10, 2 );
	}

	/**
	 * Declare the post type.
	 */
	public static function register_post_type(): void {
		register_post_type(
			self::POST_TYPE,
			array(
				'labels'       => array(
					'name'          => __( 'Properties', 'concord-sync' ),
					'singular_name' => __( 'Property', 'concord-sync' ),
					'edit_item'     => __( 'Edit property', 'concord-sync' ),
				),
				'public'       => true,
				'has_archive'  => 'properties',
				'rewrite'      => array( 'slug' => 'properties' ),
				'menu_icon'    => 'dashicons-admin-home',
				// No editor or title field: Edit_Screen adds a plain text box for the description.
				'supports'     => false,
				'map_meta_cap' => true,
				// Deals are created, published and withdrawn in the CRM.
				'capabilities' => array_fill_keys(
					array(
						'create_posts',
						'publish_posts',
						'delete_posts',
						'delete_others_posts',
						'delete_private_posts',
						'delete_published_posts',
					),
					'do_not_allow'
				),
			)
		);
	}

	/**
	 * Every meta key whose value is part of what Concord reads.
	 *
	 * @return string[]
	 */
	public static function meta_keys(): array {
		return array( ...array_values( self::ADDRESS_KEYS ), self::ASKING_PRICE, self::STAGE, self::PHOTO_URLS );
	}

	/**
	 * Whether a change happening now is Concord's own.
	 */
	public static function is_concord_writing(): bool {
		return self::$concord_is_writing;
	}

	/**
	 * The post of a deal, even if it is in the trash.
	 *
	 * @param string $deal_id Concord's id for the deal.
	 */
	public static function find( string $deal_id ): ?\WP_Post {
		global $wpdb;
		$post_id = $wpdb->get_var(
			$wpdb->prepare(
				"SELECT ID FROM $wpdb->posts WHERE post_type = %s AND guid = %s ORDER BY ID LIMIT 1",
				self::POST_TYPE,
				self::GUID_PREFIX . $deal_id
			)
		);
		return $post_id ? get_post( (int) $post_id ) : null;
	}

	/**
	 * The ids of a page of properties, in order.
	 *
	 * @param int $after Only posts with a higher id.
	 * @param int $limit How many at most.
	 * @return int[]
	 */
	public static function page( int $after, int $limit ): array {
		global $wpdb;
		$ids = $wpdb->get_col(
			$wpdb->prepare(
				"SELECT ID FROM $wpdb->posts WHERE post_type = %s AND ID > %d
				AND post_status NOT IN ('trash', 'auto-draft') ORDER BY ID LIMIT %d",
				self::POST_TYPE,
				$after,
				$limit
			)
		);
		return array_map( 'intval', $ids );
	}

	/**
	 * The deal a post belongs to, or an empty string if Concord didn't create it.
	 *
	 * @param \WP_Post $post The post.
	 */
	public static function deal_id( \WP_Post $post ): string {
		return str_starts_with( $post->guid, self::GUID_PREFIX ) ? substr( $post->guid, strlen( self::GUID_PREFIX ) ) : '';
	}

	/**
	 * The current state of a property, as Concord reads it.
	 *
	 * @param \WP_Post $post The post.
	 * @return array<string, mixed>
	 */
	public static function read( \WP_Post $post ): array {
		$price  = get_post_meta( $post->ID, self::ASKING_PRICE, true );
		$photos = get_post_meta( $post->ID, self::PHOTO_URLS, true );
		// Not $post->post_content: wp-admin passes posts whose content is already escaped for a form.
		$content = get_post_field( 'post_content', $post->ID, 'raw' );
		return array(
			'post_id' => $post->ID,
			'deal_id' => self::deal_id( $post ),
			'version' => (int) get_post_meta( $post->ID, self::VERSION, true ),
			'fields'  => array(
				'address'            => array_map(
					static fn( string $key ): string => (string) get_post_meta( $post->ID, $key, true ),
					self::ADDRESS_KEYS
				),
				// Anything that isn't a number is passed on, so that Concord sees it and corrects it.
				'asking_price'       => '' === $price ? null : ( ctype_digit( (string) $price ) ? (int) $price : $price ),
				'stage'              => (string) get_post_meta( $post->ID, self::STAGE, true ),
				'published'          => 'publish' === $post->post_status,
				'public_description' => self::to_text( $content ),
				'photo_urls'         => is_array( $photos ) ? array_values( $photos ) : array(),
			),
		);
	}

	/**
	 * Create or update the post of a deal. Safe to repeat, also after stopping halfway.
	 *
	 * @param string               $deal_id   Concord's id for the deal.
	 * @param array<string, mixed> $fields    The synced fields, all of them.
	 * @param array<string, mixed> $on_create The fields WordPress owns, for a post that is new.
	 * @param array<string, mixed> $verdict   The listing guardrail's verdict, if Concord sent one.
	 * @return int The post's id.
	 * @throws \RuntimeException If the post can't be saved.
	 */
	public static function write( string $deal_id, array $fields, array $on_create, ?array $verdict = null ): int {
		self::$concord_is_writing = true;
		try {
			$title = self::title( $fields['address'] );
			$post  = self::find( $deal_id ) ?? self::insert( $deal_id, $title, $on_create['public_description'] ?? '' );
			if ( 'trash' === $post->post_status ) {
				wp_untrash_post( $post->ID );
				$post = get_post( $post->ID );
			}
			if ( ! metadata_exists( 'post', $post->ID, self::VERSION ) ) {
				self::set_photo_urls( $post->ID, $on_create['photo_urls'] ?? array() );
			}
			self::set_synced_meta( $post->ID, $fields );
			if ( null !== $verdict ) {
				Listing_Check::store( $post->ID, $verdict );
			}
			self::set_synced_columns( $post, $title, $fields['published'] );
			self::increase_version( $post->ID );
			return $post->ID;
		} finally {
			self::$concord_is_writing = false;
		}
	}

	/**
	 * Replace the photos.
	 *
	 * @param int      $post_id The post.
	 * @param string[] $urls    Addresses of the photos, in order.
	 */
	public static function set_photo_urls( int $post_id, array $urls ): void {
		update_post_meta( $post_id, self::PHOTO_URLS, wp_slash( array_values( $urls ) ) );
	}

	/**
	 * Give a post a new version that is higher than its last one.
	 *
	 * @param int $post_id The post.
	 */
	public static function increase_version( int $post_id ): void {
		$last = (int) get_post_meta( $post_id, self::VERSION, true );
		update_post_meta( $post_id, self::VERSION, max( $last + 1, (int) ( microtime( true ) * 1000 ) ) );
	}

	/**
	 * Plain text to what WordPress stores as content, which is HTML.
	 *
	 * @param string $text The description.
	 */
	public static function to_html( string $text ): string {
		// Not esc_html(), which leaves "&amp;" alone, so that text couldn't be read back unchanged.
		return htmlspecialchars( str_replace( "\r\n", "\n", $text ), ENT_NOQUOTES | ENT_SUBSTITUTE, 'UTF-8' );
	}

	/**
	 * Stored content to plain text. Also copes with content that someone wrote as HTML.
	 *
	 * @param string $html The post's content.
	 */
	public static function to_text( string $html ): string {
		return html_entity_decode( wp_strip_all_tags( $html ), ENT_QUOTES | ENT_HTML5, 'UTF-8' );
	}

	/**
	 * Filter on every save: whoever saves the post, its title and status follow the synced fields.
	 *
	 * @param array<string, mixed> $data    The columns about to be saved, with slashes.
	 * @param array<string, mixed> $postarr What the caller passed in.
	 * @return array<string, mixed>
	 */
	public static function keep_synced_columns( array $data, array $postarr ): array {
		$post = empty( $postarr['ID'] ) ? null : get_post( (int) $postarr['ID'] );
		if ( self::$concord_is_writing || null === $post || self::POST_TYPE !== $post->post_type ) {
			return $data;
		}
		if ( '' === self::deal_id( $post ) || 'trash' === $data['post_status'] ) {
			return $data;
		}
		$data['post_title']  = wp_slash( $post->post_title );
		$data['post_status'] = get_post_meta( $post->ID, self::PUBLISHED, true ) ? 'publish' : 'draft';
		return $data;
	}

	/**
	 * Create a draft. The deal id is part of the row, so a post can't exist without it.
	 *
	 * @param string $deal_id     Concord's id for the deal.
	 * @param string $title       The post's title.
	 * @param string $description The description, as plain text.
	 * @throws \RuntimeException If the post can't be saved.
	 */
	private static function insert( string $deal_id, string $title, string $description ): \WP_Post {
		$post_id = wp_insert_post(
			wp_slash(
				array(
					'post_type'    => self::POST_TYPE,
					'post_status'  => 'draft',
					'post_title'   => $title,
					// Chosen now and kept, so links keep working. WordPress only makes the names of
					// published posts unique, and a house can be listed again years later.
					'post_name'    => wp_unique_post_slug( sanitize_title( $title ), 0, 'publish', self::POST_TYPE, 0 ),
					'post_content' => self::to_html( $description ),
					'guid'         => self::GUID_PREFIX . $deal_id,
				)
			),
			true
		);
		if ( is_wp_error( $post_id ) ) {
			throw new \RuntimeException( esc_html( $post_id->get_error_message() ) );
		}
		return get_post( $post_id );
	}

	/**
	 * Store the synced fields.
	 *
	 * @param int                  $post_id The post.
	 * @param array<string, mixed> $fields  The synced fields, all of them.
	 */
	private static function set_synced_meta( int $post_id, array $fields ): void {
		foreach ( self::ADDRESS_KEYS as $part => $key ) {
			update_post_meta( $post_id, $key, wp_slash( $fields['address'][ $part ] ) );
		}
		update_post_meta( $post_id, self::ASKING_PRICE, $fields['asking_price'] ?? '' );
		update_post_meta( $post_id, self::STAGE, $fields['stage'] );
		update_post_meta( $post_id, self::PUBLISHED, $fields['published'] ? '1' : '' );
	}

	/**
	 * Set the title and status, and nothing else.
	 *
	 * Not with wp_update_post(), which reads the whole post and writes all of it back. If someone saved
	 * a new description in between, that would undo it. Core's wp_publish_post() works the same way.
	 *
	 * @param \WP_Post $post      The post.
	 * @param string   $title     Its new title.
	 * @param bool     $published Whether visitors may see it.
	 * @throws \RuntimeException If the post can't be saved.
	 */
	private static function set_synced_columns( \WP_Post $post, string $title, bool $published ): void {
		global $wpdb;
		$old_status = $post->post_status;
		$new_status = $published ? 'publish' : 'draft';
		if ( $title === $post->post_title && $new_status === $old_status ) {
			return;
		}
		$columns = array(
			'post_title'        => $title,
			'post_status'       => $new_status,
			'post_modified'     => current_time( 'mysql' ),
			'post_modified_gmt' => current_time( 'mysql', true ),
		);
		if ( $published && '0000-00-00 00:00:00' === $post->post_date_gmt ) {
			$columns['post_date']     = $columns['post_modified'];
			$columns['post_date_gmt'] = $columns['post_modified_gmt'];
		}
		if ( false === $wpdb->update( $wpdb->posts, $columns, array( 'ID' => $post->ID ) ) ) {
			throw new \RuntimeException( 'The post could not be saved.' );
		}
		clean_post_cache( $post->ID );
		wp_transition_post_status( $new_status, $old_status, get_post( $post->ID ) );
	}

	/**
	 * The title visitors see. Themes print titles as HTML, so no tags may get through.
	 *
	 * @param array<string, string> $address The address.
	 */
	private static function title( array $address ): string {
		return wp_kses( "{$address['street']}, {$address['city']}", array() );
	}
}

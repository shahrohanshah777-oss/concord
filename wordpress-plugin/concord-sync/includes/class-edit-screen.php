<?php
/**
 * The screen where marketing edits a property.
 *
 * @package Concord_Sync
 */

namespace Concord_Sync;

defined( 'ABSPATH' ) || exit;

/**
 * The screen where marketing edits a property: description and photos, with the rest read-only.
 */
final class Edit_Screen {

	public const NONCE       = 'concord_sync_nonce';
	public const DESCRIPTION = 'concord_sync_description';
	public const PHOTOS      = 'concord_sync_photos';

	/**
	 * Hook into WordPress.
	 */
	public static function register(): void {
		add_action( 'add_meta_boxes_' . Property::POST_TYPE, array( self::class, 'add_boxes' ) );
		add_filter( 'wp_insert_post_data', array( self::class, 'save_description' ), 10, 2 );
		add_action( 'save_post_' . Property::POST_TYPE, array( self::class, 'save_photos' ) );
		add_filter( 'quick_edit_enabled_for_post_type', array( self::class, 'allow_quick_edit' ), 10, 2 );
	}

	/**
	 * Arrange the screen. Our save button replaces the box that offers to publish or delete.
	 */
	public static function add_boxes(): void {
		remove_meta_box( 'submitdiv', Property::POST_TYPE, 'side' );
		$boxes = array(
			array( 'synced', __( 'Deal', 'concord-sync' ), 'normal' ),
			array( 'owned', __( 'Public listing', 'concord-sync' ), 'normal' ),
			array( 'save', __( 'Save', 'concord-sync' ), 'side' ),
		);
		foreach ( $boxes as [ $name, $title, $place ] ) {
			add_meta_box( "concord-sync-$name", $title, array( self::class, "show_$name" ), Property::POST_TYPE, $place, 'high' );
		}
	}

	/**
	 * The fields that come from the CRM.
	 *
	 * @param \WP_Post $post The post.
	 */
	public static function show_synced( \WP_Post $post ): void {
		$fields = Property::read( $post )['fields'];
		$rows   = array(
			__( 'Address', 'concord-sync' )      => self::address( $fields['address'] ),
			__( 'Asking price', 'concord-sync' ) => self::price( $fields['asking_price'] ),
			__( 'Stage', 'concord-sync' )        => $fields['stage'],
			__( 'Visible', 'concord-sync' )      => $fields['published'] ? __( 'Yes', 'concord-sync' ) : __( 'No', 'concord-sync' ),
		);
		echo '<div class="notice notice-info inline"><p>' . esc_html__( 'Managed by Concord — edit in CRM.', 'concord-sync' ) . '</p></div>';
		echo '<table class="form-table">';
		foreach ( $rows as $label => $value ) {
			echo '<tr><th scope="row">' . esc_html( $label ) . '</th><td>' . esc_html( $value ) . '</td></tr>';
		}
		echo '</table>';
	}

	/**
	 * The fields that belong to WordPress.
	 *
	 * @param \WP_Post $post The post.
	 */
	public static function show_owned( \WP_Post $post ): void {
		$fields = Property::read( $post )['fields'];
		self::show_check( $post );
		wp_nonce_field( self::nonce_action( $post->ID ), self::NONCE );
		self::text_box( self::DESCRIPTION, __( 'Description', 'concord-sync' ), $fields['public_description'], 12 );
		self::text_box( self::PHOTOS, __( 'Photos, one web address per line', 'concord-sync' ), implode( "\n", $fields['photo_urls'] ), 5 );
	}

	/**
	 * The listing guardrail's verdict on the description as it is saved now.
	 *
	 * @param \WP_Post $post The post.
	 */
	public static function show_check( \WP_Post $post ): void {
		$verdict = Listing_Check::verdict( $post->ID );
		$current = null !== $verdict && Listing_Check::is_about( $verdict, Listing_Check::current_text( $post->ID ) );
		if ( ! $current || 'done' !== $verdict['state'] ) {
			$waiting = __( 'Concord is checking this description. Until it is done, visitors see the description that was last let through.', 'concord-sync' );
			echo '<div class="notice notice-info inline concord-check"><p>' . esc_html( $waiting ) . '</p></div>';
			return;
		}
		$outcomes = array(
			'pass'  => array( 'notice-success', __( 'Check passed: visitors see this description.', 'concord-sync' ) ),
			'flag'  => array( 'notice-warning', __( 'Published with a warning: please read what was found and change it if needed.', 'concord-sync' ) ),
			'block' => array( 'notice-error', __( 'Blocked: visitors don\'t see this description. Change what was found and save again.', 'concord-sync' ) ),
		);

		[ $class, $message ] = $outcomes[ $verdict['outcome'] ];
		if ( ! $verdict['verified'] ) {
			$message .= ' ' . __( 'Unverified: only the rules checked it, because no language model was available.', 'concord-sync' );
		}
		echo '<div class="notice ' . esc_attr( $class ) . ' inline concord-check"><p>' . esc_html( $message ) . '</p>';
		if ( $verdict['findings'] ) {
			echo '<ul>';
			foreach ( $verdict['findings'] as $finding ) {
				echo '<li><q>' . esc_html( $finding['quote'] ) . '</q> ' . esc_html( $finding['explanation'] ) . '</li>';
			}
			echo '</ul>';
		}
		echo '</div>';
	}

	/**
	 * The save button.
	 */
	public static function show_save(): void {
		submit_button( __( 'Save', 'concord-sync' ), 'primary', 'save', false );
	}

	/**
	 * Put the submitted description into the columns that are about to be saved.
	 *
	 * @param array<string, mixed> $data    The columns, with slashes.
	 * @param array<string, mixed> $postarr What the caller passed in.
	 * @return array<string, mixed>
	 */
	public static function save_description( array $data, array $postarr ): array {
		$text = self::submitted( self::DESCRIPTION, (int) ( $postarr['ID'] ?? 0 ) );
		if ( null !== $text && Property::POST_TYPE === $data['post_type'] ) {
			$data['post_content'] = wp_slash( Property::to_html( $text ) );
		}
		return $data;
	}

	/**
	 * Save the submitted photos. Lines that aren't web addresses are dropped.
	 *
	 * @param int $post_id The post.
	 */
	public static function save_photos( int $post_id ): void {
		$text = self::submitted( self::PHOTOS, $post_id );
		if ( null === $text ) {
			return;
		}
		$urls = array_map(
			static fn( string $line ): string => esc_url_raw( trim( $line ), array( 'http', 'https' ) ),
			explode( "\n", $text )
		);
		Property::set_photo_urls( $post_id, array_filter( $urls ) );
	}

	/**
	 * Quick edit only offers fields that belong to the CRM.
	 *
	 * @param bool   $enabled   Whether it is available.
	 * @param string $post_type The post type.
	 */
	public static function allow_quick_edit( bool $enabled, string $post_type ): bool {
		return $enabled && Property::POST_TYPE !== $post_type;
	}

	/**
	 * The action that our nonce is valid for.
	 *
	 * @param int $post_id The post being edited.
	 */
	public static function nonce_action( int $post_id ): string {
		return 'concord_sync_save_' . $post_id;
	}

	/**
	 * A price for people.
	 *
	 * @param mixed $cents The price in cents, or null.
	 */
	public static function price( mixed $cents ): string {
		if ( ! is_int( $cents ) ) {
			return (string) $cents;
		}
		return '$' . number_format_i18n( $cents / 100, 0 === $cents % 100 ? 0 : 2 );
	}

	/**
	 * An address on one line.
	 *
	 * @param array<string, string> $address The address.
	 */
	public static function address( array $address ): string {
		return "{$address['street']}, {$address['city']}, {$address['state']} {$address['zip']}";
	}

	/**
	 * A labelled text box.
	 *
	 * @param string $name  The field's name.
	 * @param string $label Its label.
	 * @param string $value Its value.
	 * @param int    $rows  Its height.
	 */
	private static function text_box( string $name, string $label, string $value, int $rows ): void {
		printf(
			'<p><label for="%1$s"><strong>%2$s</strong></label></p><textarea class="large-text" id="%1$s" name="%1$s" rows="%3$d">%4$s</textarea>',
			esc_attr( $name ),
			esc_html( $label ),
			(int) $rows,
			esc_textarea( $value )
		);
	}

	/**
	 * A value from our form, or null if this save doesn't come from it.
	 *
	 * @param string $name    The field's name.
	 * @param int    $post_id The post being saved.
	 */
	private static function submitted( string $name, int $post_id ): ?string {
		$nonce = isset( $_POST[ self::NONCE ] ) ? sanitize_text_field( wp_unslash( $_POST[ self::NONCE ] ) ) : '';
		if ( ! isset( $_POST[ $name ] ) || ! wp_verify_nonce( $nonce, self::nonce_action( $post_id ) ) ) {
			return null;
		}
		if ( ! current_user_can( 'edit_post', $post_id ) ) {
			return null;
		}
		// phpcs:ignore WordPress.Security.ValidatedSanitizedInput.InputNotSanitized -- Callers escape it. WordPress's own functions would delete text such as "<5 min to the park".
		return wp_check_invalid_utf8( wp_unslash( $_POST[ $name ] ), true );
	}
}

<?php
/**
 * What visitors see.
 *
 * @package Concord_Sync
 */

namespace Concord_Sync;

defined( 'ABSPATH' ) || exit;

/**
 * Adds the address, price and photos to the description, in whatever theme is active.
 */
final class Public_Page {

	/**
	 * Hook into WordPress.
	 */
	public static function register(): void {
		add_filter( 'the_content', array( self::class, 'add_details' ) );
	}

	/**
	 * Put the details above the description. The description is the copy that the listing
	 * guardrail let through last, which may be older than what marketing saved, or nothing.
	 *
	 * @param string $content The description as HTML.
	 */
	public static function add_details( string $content ): string {
		$post = get_post();
		if ( Property::POST_TYPE !== $post?->post_type || '' === Property::deal_id( $post ) ) {
			return $content;
		}
		$fields  = Property::read( $post )['fields'];
		$details = '<p class="concord-address">' . esc_html( Edit_Screen::address( $fields['address'] ) ) . '</p>'
			. '<p class="concord-price">' . esc_html( Edit_Screen::price( $fields['asking_price'] ) ) . '</p>';
		foreach ( $fields['photo_urls'] as $url ) {
			$details .= '<img class="concord-photo" src="' . esc_url( $url ) . '" alt="">';
		}
		return $details . wpautop( Property::to_html( Listing_Check::shown_text( $post->ID ) ) );
	}
}

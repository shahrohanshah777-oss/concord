<?php
/**
 * Signs what we send to Concord, and checks what we get from it.
 *
 * @package Concord_Sync
 */

namespace Concord_Sync;

defined( 'ABSPATH' ) || exit;

/**
 * Signs what we send to Concord, and checks what we get from it.
 *
 * The formats are described in docs/decisions/0005 (webhooks) and 0007 (requests).
 */
final class Signature {

	private const LONGEST_AGE = 5 * MINUTE_IN_SECONDS;

	/**
	 * The headers that prove a webhook comes from us.
	 *
	 * @param string $body The exact body being sent.
	 * @return array<string, string>
	 */
	public static function webhook_headers( string $body ): array {
		$timestamp = (string) time();
		return array(
			'X-Concord-Timestamp' => $timestamp,
			'X-Concord-Signature' => self::sign( "$timestamp.$body" ),
		);
	}

	/**
	 * Permission check for every REST route: the request must be signed by Concord, recently.
	 *
	 * @param \WP_REST_Request $request The request.
	 */
	public static function check( \WP_REST_Request $request ): true|\WP_Error {
		if ( '' === Settings::secret() ) {
			// Not the caller's fault, and 503 makes Concord wait instead of giving up.
			return new \WP_Error( 'concord_not_configured', 'The shared secret is not set.', array( 'status' => 503 ) );
		}
		$timestamp = (string) $request->get_header( 'x_concord_timestamp' );
		// The address exactly as it was requested. WordPress adds slashes to it.
		$target = isset( $_SERVER['REQUEST_URI'] ) ? wp_unslash( $_SERVER['REQUEST_URI'] ) : ''; // phpcs:ignore WordPress.Security.ValidatedSanitizedInput.InputNotSanitized -- Cleaning it would break the signature.
		// A line break can't be part of a header or an address, so every message has one meaning only.
		$message   = implode(
			"\n",
			array(
				$timestamp,
				// The method WordPress acts on, which a header can change.
				$request->get_method(),
				$target,
				(string) $request->get_header( 'idempotency_key' ),
				$request->get_body(),
			)
		);
		$is_signed = hash_equals( self::sign( $message ), (string) $request->get_header( 'x_concord_signature' ) );
		$is_recent = ctype_digit( $timestamp ) && abs( time() - (int) $timestamp ) <= self::LONGEST_AGE;
		if ( $is_signed && $is_recent ) {
			return true;
		}
		// Doesn't say which check failed.
		return new \WP_Error( 'concord_unauthorized', 'The signature is missing, wrong or too old.', array( 'status' => 401 ) );
	}

	/**
	 * HMAC-SHA256 with the shared secret.
	 *
	 * @param string $message What to sign.
	 */
	private static function sign( string $message ): string {
		return 'sha256=' . hash_hmac( 'sha256', $message, Settings::secret() );
	}
}

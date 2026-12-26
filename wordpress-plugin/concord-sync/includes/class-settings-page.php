<?php
/**
 * Settings → Concord.
 *
 * @package Concord_Sync
 */

namespace Concord_Sync;

defined( 'ABSPATH' ) || exit;

/**
 * Settings → Concord: address, secret, connection test and the latest webhooks.
 */
final class Settings_Page {

	private const PAGE = 'concord-sync';
	private const TEST = 'concord_sync_test';

	private const DELIVERIES_SHOWN = 20;

	/**
	 * Hook into WordPress.
	 */
	public static function register(): void {
		add_action( 'admin_menu', array( self::class, 'add_page' ) );
		add_action( 'admin_post_' . self::TEST, array( self::class, 'test_connection' ) );
	}

	/**
	 * Add the page to the menu.
	 */
	public static function add_page(): void {
		add_options_page( 'Concord', 'Concord', 'manage_options', self::PAGE, array( self::class, 'show' ) );
	}

	/**
	 * Show the page.
	 */
	public static function show(): void {
		echo '<div class="wrap"><h1>Concord</h1>';
		self::show_test_result();
		self::show_form();
		self::show_blocked();
		self::show_deliveries();
		echo '</div>';
	}

	/**
	 * Send a signed ping and show the answer. It proves that both the address and the secret are right.
	 */
	public static function test_connection(): void {
		check_admin_referer( self::TEST );
		if ( ! current_user_can( 'manage_options' ) ) {
			wp_die( esc_html__( 'You are not allowed to do this.', 'concord-sync' ), '', array( 'response' => 403 ) );
		}
		$response = Deliveries::post( array( 'event' => 'ping' ) );
		$result   = array(
			'works' => Deliveries::is_accepted( $response ),
			'text'  => Deliveries::describe( $response ),
		);
		set_transient( self::test_result(), $result, MINUTE_IN_SECONDS );
		wp_safe_redirect( admin_url( 'options-general.php?page=' . self::PAGE ) );
		exit;
	}

	/**
	 * Where the result of the current user's test is kept until the page has loaded again.
	 */
	private static function test_result(): string {
		return self::TEST . '_' . get_current_user_id();
	}

	/**
	 * Show the result of a connection test, once.
	 */
	private static function show_test_result(): void {
		$result = get_transient( self::test_result() );
		if ( ! is_array( $result ) ) {
			return;
		}
		delete_transient( self::test_result() );
		$message = $result['works']
			? __( 'The connection works.', 'concord-sync' )
			/* translators: %s: the error */
			: sprintf( __( 'The connection test failed: %s', 'concord-sync' ), $result['text'] );
		$class = $result['works'] ? 'notice-success' : 'notice-error';
		echo '<div class="notice ' . esc_attr( $class ) . '"><p>' . esc_html( $message ) . '</p></div>';
	}

	/**
	 * The settings, and below them the button for the connection test.
	 */
	private static function show_form(): void {
		$has_secret = '' !== Settings::secret();
		$hint       = $has_secret
			? __( 'A secret is set. Leave this empty to keep it.', 'concord-sync' )
			: __( 'No secret is set yet.', 'concord-sync' );
		?>
		<form method="post" action="options.php">
			<?php settings_fields( Settings::GROUP ); ?>
			<table class="form-table">
				<tr>
					<th scope="row"><label for="concord-endpoint"><?php esc_html_e( 'Webhook address', 'concord-sync' ); ?></label></th>
					<td>
						<input type="url" class="regular-text" id="concord-endpoint"
							name="<?php echo esc_attr( Settings::ENDPOINT ); ?>"
							value="<?php echo esc_attr( Settings::endpoint() ); ?>">
					</td>
				</tr>
				<tr>
					<th scope="row"><label for="concord-secret"><?php esc_html_e( 'Shared secret', 'concord-sync' ); ?></label></th>
					<td>
						<input type="password" class="regular-text" id="concord-secret"
							name="<?php echo esc_attr( Settings::SECRET ); ?>"
							value="" autocomplete="new-password"
							placeholder="<?php echo esc_attr( $has_secret ? '••••••••••••••••' : '' ); ?>">
						<p class="description"><?php echo esc_html( $hint ); ?></p>
					</td>
				</tr>
			</table>
			<?php submit_button(); ?>
		</form>
		<form method="post" action="<?php echo esc_url( admin_url( 'admin-post.php' ) ); ?>">
			<input type="hidden" name="action" value="<?php echo esc_attr( self::TEST ); ?>">
			<?php
			wp_nonce_field( self::TEST );
			submit_button( __( 'Test the connection', 'concord-sync' ), 'secondary' );
			?>
		</form>
		<?php
	}

	/**
	 * The listings whose description the guardrail blocks, and why.
	 */
	private static function show_blocked(): void {
		echo '<h2>' . esc_html__( 'Blocked descriptions', 'concord-sync' ) . '</h2>';
		$posts = Listing_Check::blocked( self::DELIVERIES_SHOWN );
		if ( ! $posts ) {
			echo '<p>' . esc_html__( 'None: every description that was checked may be shown.', 'concord-sync' ) . '</p>';
			return;
		}
		echo '<table class="widefat striped concord-blocked"><thead>';
		self::show_row( 'th', array( __( 'Property', 'concord-sync' ), __( 'Checked', 'concord-sync' ), __( 'Why', 'concord-sync' ) ) );
		echo '</thead><tbody>';
		foreach ( $posts as $post ) {
			$verdict = Listing_Check::verdict( $post->ID ) ?? array();
			$reasons = array_map(
				static fn( array $finding ): string => "\u{201C}{$finding['quote']}\u{201D} {$finding['explanation']}",
				array_filter( $verdict['findings'] ?? array(), static fn( array $finding ): bool => 'block' === $finding['severity'] )
			);
			self::show_row( 'td', array( $post->post_title, (string) ( $verdict['checked_at'] ?? '' ), implode( ' ', $reasons ) ) );
		}
		echo '</tbody></table>';
	}

	/**
	 * The latest webhooks.
	 */
	private static function show_deliveries(): void {
		$columns    = array(
			__( 'Time', 'concord-sync' ),
			__( 'Event', 'concord-sync' ),
			__( 'Post', 'concord-sync' ),
			__( 'Status', 'concord-sync' ),
			__( 'Attempts', 'concord-sync' ),
			__( 'Last answer', 'concord-sync' ),
		);
		$states     = array(
			Deliveries::PENDING   => __( 'Waiting', 'concord-sync' ),
			Deliveries::DELIVERED => __( 'Delivered', 'concord-sync' ),
			Deliveries::FAILED    => __( 'Given up', 'concord-sync' ),
		);
		$deliveries = Deliveries::latest( self::DELIVERIES_SHOWN );

		echo '<h2>' . esc_html__( 'Latest webhooks', 'concord-sync' ) . '</h2><table class="widefat striped"><thead>';
		self::show_row( 'th', $columns );
		echo '</thead><tbody>';
		foreach ( $deliveries as $delivery ) {
			self::show_row(
				'td',
				array(
					wp_date( 'Y-m-d H:i:s', (int) $delivery->created_at ),
					$delivery->event,
					$delivery->post_id,
					$states[ $delivery->state ],
					$delivery->attempts,
					$delivery->result,
				)
			);
		}
		echo '</tbody></table>';
	}

	/**
	 * One row of a table.
	 *
	 * @param string   $tag   The tag around each cell: th or td.
	 * @param string[] $cells The text of each cell.
	 */
	private static function show_row( string $tag, array $cells ): void {
		echo '<tr>';
		foreach ( $cells as $cell ) {
			printf( '<%1$s>%2$s</%1$s>', tag_escape( $tag ), esc_html( $cell ) ); // phpcs:ignore WordPress.Security.EscapeOutput.OutputNotEscaped -- tag_escape() escapes it.
		}
		echo '</tr>';
	}
}

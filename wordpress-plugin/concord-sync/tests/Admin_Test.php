<?php
/**
 * What people can see and do.
 *
 * @package Concord_Sync
 */

use Concord_Sync\Deliveries;
use Concord_Sync\Edit_Screen;
use Concord_Sync\Listing_Check;
use Concord_Sync\Settings;
use Concord_Sync\Settings_Page;

/**
 * What people can see and do.
 */
final class Admin_Test extends Concord_Test_Case {

	public static function set_up_before_class(): void {
		parent::set_up_before_class();
		require_once ABSPATH . 'wp-admin/includes/admin.php';
	}

	public function tear_down(): void {
		$_POST = array();
		unset( $_REQUEST['_wpnonce'] );
		parent::tear_down();
	}

	/**
	 * Become a new user.
	 *
	 * @param string $role The user's role.
	 */
	private function log_in( string $role ): void {
		wp_set_current_user( self::factory()->user->create( array( 'role' => $role ) ) );
	}

	/**
	 * Submit the edit screen, through the same function that wp-admin uses.
	 *
	 * @param int                  $post_id The post.
	 * @param array<string, mixed> $values  The submitted values.
	 */
	private function submit( int $post_id, array $values ): void {
		$_POST = wp_slash(
			$values + array(
				'post_ID'          => $post_id,
				'post_type'        => 'property',
				Edit_Screen::NONCE => wp_create_nonce( Edit_Screen::nonce_action( $post_id ) ),
			)
		);
		edit_post();
	}

	public function test_synced_fields_are_shown_but_can_not_be_edited(): void {
		$post = $this->put_post();

		$html = get_echo( array( Edit_Screen::class, 'show_synced' ), array( $post ) );

		$this->assertStringContainsString( 'Managed by Concord — edit in CRM', $html );
		$this->assertStringContainsString( '$450,000', $html );
		$this->assertDoesNotMatchRegularExpression( '/<(input|select|textarea)/', $html );
	}

	public function test_marketing_edits_description_and_photos_and_concord_hears_of_it(): void {
		$post = $this->put_post();
		$this->log_in( 'editor' );

		$this->submit(
			$post->ID,
			array(
				Edit_Screen::DESCRIPTION => "It's \"sunny\" & <5 min\r\nfrom the park",
				Edit_Screen::PHOTOS      => "https://example.com/1.jpg\r\n\r\njavascript:alert(1)\r\n https://example.com/2.jpg ",
			)
		);

		$fields = $this->read( $post->ID );
		$this->assertSame( "It's \"sunny\" & <5 min\nfrom the park", $fields['public_description'] );
		$this->assertSame( array( 'https://example.com/1.jpg', 'https://example.com/2.jpg' ), $fields['photo_urls'] );
		$this->assertTrue( $fields['published'] );
		$this->assertSame( array( array( 'property.updated', $post->ID ) ), $this->events() );
	}

	public function test_saving_the_screen_unchanged_changes_nothing(): void {
		$owned = array(
			'public_description' => 'Bright & <5 min, "R&amp;D"',
			'photo_urls'         => array( 'https://example.com/1.jpg?a=1&b=2' ),
		);
		$post  = $this->put_post( array(), $owned );
		$this->log_in( 'editor' );
		// wp-admin loads the post like this, which escapes its content.
		$html = get_echo( array( Edit_Screen::class, 'show_owned' ), array( get_post( $post->ID, OBJECT, 'edit' ) ) );
		preg_match_all( '/<textarea[^>]* name="([^"]*)"[^>]*>(.*?)<\/textarea>/s', $html, $boxes );

		$this->submit( $post->ID, array_combine( $boxes[1], array_map( 'html_entity_decode', $boxes[2] ) ) );

		$this->assertCount( 2, $boxes[1] );
		$this->assertSame( $owned, array_intersect_key( $this->read( $post->ID ), $owned ) );
	}

	public function test_a_form_with_a_wrong_nonce_changes_nothing(): void {
		$owned = array(
			'public_description' => 'Sunny',
			'photo_urls'         => array( 'https://example.com/1.jpg' ),
		);
		$post  = $this->put_post( array(), $owned );
		$this->log_in( 'editor' );

		$this->submit(
			$post->ID,
			array(
				Edit_Screen::DESCRIPTION => 'Forged',
				Edit_Screen::PHOTOS      => 'https://example.com/forged.jpg',
				Edit_Screen::NONCE       => 'wrong',
			)
		);

		$this->assertSame( $owned, array_intersect_key( $this->read( $post->ID ), $owned ) );
	}

	public function test_the_form_does_nothing_for_someone_who_may_not_edit(): void {
		$post = $this->put_post( array(), array( 'public_description' => 'Sunny' ) );
		$this->log_in( 'subscriber' );
		$_POST = array(
			Edit_Screen::DESCRIPTION => 'Changed',
			Edit_Screen::NONCE       => wp_create_nonce( Edit_Screen::nonce_action( $post->ID ) ),
		);

		wp_update_post( array( 'ID' => $post->ID ) ); // Other code can save posts on anyone's behalf.

		$this->assertSame( 'Sunny', $this->read( $post->ID )['public_description'] );
	}

	public function test_even_an_administrator_can_not_create_publish_or_delete(): void {
		$post = $this->put_post();
		$this->log_in( 'administrator' );

		$this->assertTrue( current_user_can( 'edit_post', $post->ID ) );
		$this->assertFalse( current_user_can( 'delete_post', $post->ID ) );
		$this->assertFalse( current_user_can( 'publish_post', $post->ID ) );
		$this->assertFalse( current_user_can( get_post_type_object( 'property' )->cap->create_posts ) );
	}

	public function test_the_settings_page_shows_the_address_but_never_the_secret(): void {
		$html = get_echo( array( Settings_Page::class, 'show' ) );

		$this->assertStringContainsString( self::ENDPOINT, $html );
		$this->assertStringContainsString( 'A secret is set', $html );
		$this->assertStringNotContainsString( self::SECRET, $html );
	}

	public function test_an_empty_or_short_secret_keeps_the_old_one(): void {
		update_option( Settings::SECRET, '' );
		$this->assertSame( self::SECRET, Settings::secret() );
		$this->assertCount( 0, get_settings_errors( Settings::SECRET ) );

		update_option( Settings::SECRET, 'short' );
		$this->assertSame( self::SECRET, Settings::secret() );
		$this->assertCount( 1, get_settings_errors( Settings::SECRET ) );
	}

	public function test_the_settings_page_shows_the_latest_twenty_webhooks(): void {
		for ( $post_id = 1001; $post_id <= 1025; $post_id++ ) {
			Deliveries::add( Deliveries::UPDATED, $post_id );
		}

		$html = get_echo( array( Settings_Page::class, 'show' ) );

		$this->assertSame( 20, substr_count( $html, 'property.updated' ) );
		$this->assertStringContainsString( '<td>1025</td>', $html );
		$this->assertStringNotContainsString( '<td>1005</td>', $html );
	}

	public function test_the_connection_test_sends_a_ping_and_shows_the_answer(): void {
		$this->log_in( 'administrator' );
		$_REQUEST['_wpnonce'] = wp_create_nonce( 'concord_sync_test' );
		$this->answer         = 401;
		add_filter(
			'wp_redirect',
			static function (): never {
				throw new RuntimeException( 'redirected' ); // The plugin calls exit after redirecting.
			}
		);
		try {
			Settings_Page::test_connection();
		} catch ( RuntimeException $error ) {
			$this->assertSame( 'redirected', $error->getMessage() );
		}

		$this->assertSame( '{"event":"ping"}', $this->sent[0]['args']['body'] );
		$html = get_echo( array( Settings_Page::class, 'show' ) );
		$this->assertStringContainsString( 'The connection test failed: 401 Unauthorized', $html );
	}

	public function test_an_editor_can_not_run_the_connection_test(): void {
		$this->log_in( 'editor' );
		$_REQUEST['_wpnonce'] = wp_create_nonce( 'concord_sync_test' );

		try {
			Settings_Page::test_connection();
			$this->fail( 'It was allowed.' );
		} catch ( WPDieException $refusal ) {
			$this->assertStringContainsString( 'not allowed', $refusal->getMessage() );
		}

		$this->assertSame( array(), $this->sent );
	}

	public function test_visitors_see_the_details_and_no_one_can_inject_html(): void {
		$post = $this->put_post(
			array(),
			array(
				'public_description' => 'Sunny <script>alert(1)</script>',
				'photo_urls'         => array( 'https://example.com/1.jpg', 'javascript:alert(2)' ),
			)
		);
		// Visitors see a description only once the listing guardrail has let it through.
		Listing_Check::store(
			$post->ID,
			array(
				'state'              => 'done',
				'outcome'            => 'pass',
				'verified'           => true,
				'findings'           => array(),
				'description_sha256' => hash( 'sha256', 'Sunny <script>alert(1)</script>' ),
			)
		);
		$this->go_to( get_permalink( $post ) );
		the_post();

		$html = get_echo( 'the_content' );

		$this->assertStringContainsString( '12 Elm St, Austin, TX 78701', $html );
		$this->assertStringContainsString( '$450,000', $html );
		$this->assertStringContainsString( 'src="https://example.com/1.jpg"', $html );
		$this->assertStringContainsString( 'Sunny &lt;script&gt;', $html );
		$this->assertStringNotContainsString( '<script>', $html );
		$this->assertStringNotContainsString( 'javascript:', $html );
	}
}

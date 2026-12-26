<?php
/**
 * Visitors see only copy that the listing guardrail let through.
 *
 * @package Concord_Sync
 */

use Concord_Sync\Edit_Screen;
use Concord_Sync\Listing_Check;
use Concord_Sync\Settings_Page;

/**
 * Visitors see only copy that the listing guardrail let through.
 */
final class Listing_Check_Test extends Concord_Test_Case {

	/**
	 * A verdict as Concord sends it.
	 *
	 * @param string                           $text     The description it is about.
	 * @param string                           $outcome  pass, flag or block.
	 * @param array<int, array<string, mixed>> $findings What was found.
	 * @param string                           $state    checking or done.
	 * @return array<string, mixed>
	 */
	private function verdict( string $text, string $outcome = 'pass', array $findings = array(), string $state = 'done' ): array {
		return array(
			'state'              => $state,
			'outcome'            => $outcome,
			'verified'           => true,
			'findings'           => $findings,
			'description_sha256' => hash( 'sha256', $text ),
			'checked_by'         => 'rules',
			'checked_at'         => '2027-01-02T03:04:05Z',
		);
	}

	/**
	 * Write the deal with a verdict.
	 *
	 * @param array<string, mixed>|null $verdict   The verdict, or null for none.
	 * @param array<string, mixed>      $on_create Description and photos for a new post.
	 */
	private function put_checked( ?array $verdict, array $on_create = array() ): WP_REST_Response {
		$body = array(
			'fields'    => $this->fields(),
			'on_create' => (object) $on_create,
		);
		if ( null !== $verdict ) {
			$body['listing_check'] = $verdict;
		}
		return $this->request( 'PUT', '/properties/' . self::DEAL_ID, $body, wp_generate_uuid4() );
	}

	/**
	 * What a visitor sees of the post.
	 *
	 * @param int $post_id The post.
	 */
	private function page( int $post_id ): string {
		$this->go_to( get_permalink( $post_id ) );
		the_post();
		return get_echo( 'the_content' );
	}

	/**
	 * A finding that blocks.
	 *
	 * @return array<string, mixed>
	 */
	private function leak(): array {
		return array(
			'kind'        => 'leak',
			'severity'    => 'block',
			'quote'       => 'the roof leaks',
			'source'      => 'rules',
			'explanation' => 'Repeats words from the deal\'s internal notes.',
			'rule'        => 'copied_notes',
			'field'       => 'internal_notes',
		);
	}

	public function test_copy_is_shown_once_a_verdict_on_it_lets_it_through(): void {
		$text = 'Sunny and quiet.';
		$post = $this->put_checked( null, array( 'public_description' => $text ) )->get_data()['post_id'];
		$this->assertStringNotContainsString( 'Sunny', $this->page( $post ) );

		$this->assertSame( 200, $this->put_checked( $this->verdict( $text, 'flag' ) )->get_status() );

		$this->assertStringContainsString( 'Sunny and quiet.', $this->page( $post ) );
	}

	public function test_blocked_copy_is_not_shown_and_the_reason_is_listed(): void {
		$text = 'Sunny, though the roof leaks.';
		$post = $this->put_checked( $this->verdict( $text, 'block', array( $this->leak() ) ), array( 'public_description' => $text ) )->get_data()['post_id'];

		$this->assertStringNotContainsString( 'roof', $this->page( $post ) );
		$this->assertSame( 'publish', get_post_status( $post ), 'the listing stays up, without its description' );
		$this->assertSame( array( $post ), wp_list_pluck( Listing_Check::blocked( 10 ), 'ID' ) );

		wp_set_current_user( self::factory()->user->create( array( 'role' => 'administrator' ) ) );
		$settings = get_echo( array( Settings_Page::class, 'show' ) );
		$this->assertStringContainsString( 'the roof leaks', $settings );
		$this->assertStringContainsString( 'internal notes', $settings );
	}

	public function test_a_verdict_on_other_text_or_still_checking_changes_nothing(): void {
		$text = 'Sunny and quiet.';
		$post = $this->put_checked( $this->verdict( $text ), array( 'public_description' => $text ) )->get_data()['post_id'];

		$this->put_checked( $this->verdict( 'Some other text.', 'block' ) );
		$this->assertStringContainsString( 'Sunny and quiet.', $this->page( $post ) );

		$this->put_checked( $this->verdict( $text, 'block', array(), 'checking' ) );
		$this->assertStringContainsString( 'Sunny and quiet.', $this->page( $post ) );
	}

	public function test_an_edit_shows_the_last_checked_copy_until_its_own_verdict_arrives(): void {
		$old  = 'Sunny and quiet.';
		$post = $this->put_checked( $this->verdict( $old ), array( 'public_description' => $old ) )->get_data()['post_id'];
		$new  = 'Sunny, though the roof leaks.';
		wp_update_post(
			array(
				'ID'           => $post,
				'post_content' => $new,
			)
		);
		$this->assertStringContainsString( $old, $this->page( $post ) );

		$this->put_checked( $this->verdict( $new, 'block', array( $this->leak() ) ) );

		$this->assertStringNotContainsString( 'Sunny', $this->page( $post ) );
	}

	public function test_a_verdict_with_anything_unexpected_is_refused(): void {
		$verdict                   = $this->verdict( 'Sunny.' );
		$verdict['internal_notes'] = 'Seller will take less.';

		$response = $this->put_checked( $verdict, array( 'public_description' => 'Sunny.' ) );

		$this->assertSame( 400, $response->get_status() );
	}

	public function test_the_edit_screen_shows_the_verdict_on_the_text_as_saved(): void {
		$text = 'Sunny, though the roof leaks.';
		$post = get_post( $this->put_checked( $this->verdict( $text, 'block', array( $this->leak() ) ), array( 'public_description' => $text ) )->get_data()['post_id'] );

		$screen = get_echo( array( Edit_Screen::class, 'show_check' ), array( $post ) );
		$this->assertStringContainsString( 'Blocked', $screen );
		$this->assertStringContainsString( 'the roof leaks', $screen );

		wp_update_post(
			array(
				'ID'           => $post->ID,
				'post_content' => 'Sunny.',
			)
		);
		$screen = get_echo( array( Edit_Screen::class, 'show_check' ), array( get_post( $post->ID ) ) );
		$this->assertStringContainsString( 'is checking', $screen );
	}
}

<?php
/**
 * Which changes Concord hears about.
 *
 * @package Concord_Sync
 */

/**
 * Which changes Concord hears about.
 */
final class Changes_Test extends Concord_Test_Case {

	public function test_concords_own_writes_send_nothing(): void {
		$post = $this->put_post();
		$this->put( array( 'published' => false ) );
		$this->put( array( 'stage' => 'Sold' ) );

		$this->assertSame( 'Sold', $this->read( $post->ID )['stage'] );
		$this->assertSame( array(), $this->events() );
	}

	public function test_a_persons_save_sends_one_event_and_raises_the_version(): void {
		$post    = $this->put_post();
		$version = (int) get_post_meta( $post->ID, '_concord_version', true );

		wp_update_post(
			array(
				'ID'           => $post->ID,
				'post_content' => 'Sunny',
			)
		);
		update_post_meta( $post->ID, '_concord_photo_urls', array( 'https://example.com/1.jpg' ) );

		$this->assertSame( array( array( 'property.updated', $post->ID ) ), $this->events() );
		$this->assertGreaterThan( $version, (int) get_post_meta( $post->ID, '_concord_version', true ) );
	}

	public function test_a_synced_field_changed_by_other_code_is_reported(): void {
		$post = $this->put_post();

		update_post_meta( $post->ID, '_concord_asking_price', '1' );

		$this->assertSame( array( array( 'property.updated', $post->ID ) ), $this->events() );
	}

	public function test_other_posts_and_other_meta_are_ignored(): void {
		$post = $this->put_post();
		$page = self::factory()->post->create();

		update_post_meta( $page, '_concord_stage', 'Sold' );
		update_post_meta( $post->ID, '_edit_lock', '1' );
		wp_delete_post( $page, true );

		$this->assertSame( array(), $this->events() );
	}

	public function test_putting_a_property_in_the_trash_is_reported_as_deleted(): void {
		$post = $this->put_post();

		wp_trash_post( $post->ID );

		$this->assertSame( array( array( 'property.deleted', $post->ID ) ), $this->events() );
	}

	public function test_deleting_a_property_for_good_is_reported(): void {
		$post = $this->put_post();

		wp_delete_post( $post->ID, true );

		$this->assertSame( array( array( 'property.deleted', $post->ID ) ), $this->events() );
	}

	public function test_a_save_can_not_change_title_or_status(): void {
		$post = $this->put_post( array( 'published' => false ) );

		wp_update_post(
			array(
				'ID'          => $post->ID,
				'post_title'  => 'Half price!',
				'post_status' => 'publish',
			)
		);

		$this->assertSame( 'draft', get_post_status( $post->ID ) );
		$this->assertSame( '12 Elm St, Austin', get_post( $post->ID )->post_title );
	}
}

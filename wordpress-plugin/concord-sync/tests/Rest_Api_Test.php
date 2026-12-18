<?php
/**
 * What Concord can do through the REST API.
 *
 * @package Concord_Sync
 */

use Concord_Sync\Property;
use Concord_Sync\Rest_Api;
use PHPUnit\Framework\Attributes\DataProvider;

/**
 * What Concord can do through the REST API.
 */
final class Rest_Api_Test extends Concord_Test_Case {

	public function test_every_value_reads_back_exactly_as_written(): void {
		$synced = $this->fields(
			array(
				'address' => array(
					'street' => "1 O'Hare \\ \"Quoted\" Ave",
					'city'   => 'São Paulo',
					'state'  => 'TX',
					'zip'    => '01234',
				),
			)
		);
		$owned  = array(
			'public_description' => "Sunny & <quiet>, 5 &amp; 6\n\n<5 min \\ 'walk' 🏡",
			'photo_urls'         => array( 'https://example.com/1.jpg?a=1&b=2', 'https://example.com/2.jpg' ),
		);
		$post   = $this->put_post( $synced, $owned );

		$read = $this->request( 'GET', "/posts/{$post->ID}" )->get_data();

		$this->assertSame( self::DEAL_ID, $read['deal_id'] );
		$this->assertSame( 45000000, $read['fields']['asking_price'] );
		$this->assertEquals( $synced + $owned, $read['fields'] );
	}

	public function test_a_cleared_price_reads_back_as_null(): void {
		$post = $this->put_post();

		$this->put( array( 'asking_price' => null ) );

		$this->assertNull( $this->read( $post->ID )['asking_price'] );
	}

	public function test_the_post_is_public_exactly_while_published(): void {
		$post = $this->put_post( array( 'published' => false ) );
		$this->assertSame( 'draft', $post->post_status );

		$this->put();
		$this->assertSame( 'publish', get_post_status( $post->ID ) );
		$this->assertNotSame( '0000-00-00 00:00:00', get_post( $post->ID )->post_date_gmt );

		$this->put( array( 'published' => false ) );
		$this->assertSame( 'draft', get_post_status( $post->ID ) );
	}

	public function test_publishing_tells_other_plugins_once(): void {
		$this->put( array( 'published' => false ) );
		$before = did_action( 'publish_property' );

		$this->put();
		$this->put( array( 'asking_price' => 1 ) );

		$this->assertSame( $before + 1, did_action( 'publish_property' ) );
	}

	public function test_an_update_leaves_description_and_photos_alone(): void {
		$owned = array(
			'public_description' => 'Sunny',
			'photo_urls'         => array( 'https://example.com/1.jpg' ),
		);
		$post  = $this->put_post( array(), $owned );

		$this->put( array( 'asking_price' => 1 ), array( 'public_description' => 'Old text' ) );

		$fields = $this->read( $post->ID );
		$this->assertSame( 1, $fields['asking_price'] );
		$this->assertSame( 'Sunny', $fields['public_description'] );
		$this->assertSame( $owned['photo_urls'], $fields['photo_urls'] );
	}

	public function test_a_description_saved_while_concord_writes_is_not_lost(): void {
		global $wpdb;
		$post = $this->put_post( array(), array( 'public_description' => 'Old' ) );
		add_action(
			'update_post_meta',
			static fn() => $wpdb->update( $wpdb->posts, array( 'post_content' => 'New' ), array( 'ID' => $post->ID ) )
		);

		$this->put( array( 'published' => false ) );

		$this->assertSame( 'draft', get_post_status( $post->ID ) );
		$this->assertSame( 'New', $this->read( $post->ID )['public_description'] );
	}

	public function test_repeating_a_request_does_nothing_and_gives_the_same_answer(): void {
		$first   = $this->put( array(), array(), 'key' )->get_data();
		$post_id = $first['post_id'];
		$this->put( array( 'stage' => 'UnderContract' ) );

		$second = $this->put( array(), array(), 'key' )->get_data();

		$this->assertSame( $first, $second );
		$this->assertSame( 'UnderContract', $this->read( $post_id )['stage'] );
		$this->assertCount( 1, Property::page( 0, 10 ) );
	}

	public function test_a_key_can_not_be_used_for_a_different_request(): void {
		$this->put( array(), array(), 'key' );

		$this->assertSame( 422, $this->put( array( 'asking_price' => 1 ), array(), 'key' )->get_status() );
	}

	public function test_keys_are_remembered_for_a_day(): void {
		global $wpdb;
		$make_keys_old = static fn( int $seconds ) => $wpdb->query(
			$wpdb->prepare( 'UPDATE %i SET created_at = %d', Rest_Api::table(), time() - $seconds )
		);
		$count_keys    = static fn() => (int) $wpdb->get_var( $wpdb->prepare( 'SELECT COUNT(*) FROM %i', Rest_Api::table() ) );
		$this->put( array(), array(), 'key' );

		$make_keys_old( DAY_IN_SECONDS - MINUTE_IN_SECONDS );
		Rest_Api::delete_old_keys();
		$this->assertSame( 1, $count_keys() );
		$this->assertSame( 422, $this->put( array( 'asking_price' => 1 ), array(), 'key' )->get_status() );

		$make_keys_old( DAY_IN_SECONDS + MINUTE_IN_SECONDS );
		$this->assertSame( 200, $this->put( array( 'asking_price' => 1 ), array(), 'key' )->get_status() );

		$make_keys_old( DAY_IN_SECONDS + MINUTE_IN_SECONDS );
		Rest_Api::delete_old_keys();
		$this->assertSame( 0, $count_keys() );
	}

	public function test_a_creation_that_was_interrupted_is_completed_by_the_retry(): void {
		$photos = array( 'https://example.com/1.jpg' );
		$fail   = static function (): void {
			throw new RuntimeException( 'stopped' );
		};
		// Before the first meta value is stored, so only the post itself exists.
		add_action( 'add_post_meta', $fail );
		$this->assertSame( 500, $this->put( array(), array( 'photo_urls' => $photos ), 'key' )->get_status() );
		remove_action( 'add_post_meta', $fail );

		$post_id = $this->put( array(), array( 'photo_urls' => $photos ), 'key' )->get_data()['post_id'];

		$this->assertCount( 1, Property::page( 0, 10 ) );
		$this->assertSame( $photos, $this->read( $post_id )['photo_urls'] );
		$this->assertSame( 'Listed', $this->read( $post_id )['stage'] );
	}

	public function test_a_post_in_the_trash_counts_as_deleted_and_comes_back_unchanged(): void {
		$post = $this->put_post( array(), array( 'public_description' => 'Sunny' ) );
		wp_trash_post( $post->ID );
		$this->assertSame( 404, $this->request( 'GET', "/posts/{$post->ID}" )->get_status() );
		$this->assertSame( array(), $this->request( 'GET', '/properties' )->get_data()['properties'] );

		$restored = $this->put_post();

		$this->assertSame( $post->ID, $restored->ID );
		$this->assertSame( 'publish', $restored->post_status );
		$this->assertSame( $post->post_name, $restored->post_name );
		$this->assertSame( 'Sunny', $this->read( $post->ID )['public_description'] );
	}

	/**
	 * Bodies that must be refused.
	 *
	 * @return array<string, array{array<string, mixed>}>
	 */
	public static function invalid_fields(): array {
		return array(
			'a private field'    => array( array( 'internal_notes' => 'Seller is in a hurry' ) ),
			'no stage'           => array( array( 'stage' => null ) ),
			'an unknown stage'   => array( array( 'stage' => 'Banana' ) ),
			'a price of zero'    => array( array( 'asking_price' => 0 ) ),
			'a price in words'   => array( array( 'asking_price' => 'lots' ) ),
			'half of an address' => array( array( 'address' => array( 'street' => '12 Elm St' ) ) ),
		);
	}

	/**
	 * An invalid write must be refused completely.
	 *
	 * @param array<string, mixed> $changes What is wrong.
	 */
	#[DataProvider( 'invalid_fields' )]
	public function test_an_invalid_write_is_refused( array $changes ): void {
		$this->assertSame( 400, $this->put( $changes )->get_status() );
		$this->assertSame( array(), Property::page( 0, 10 ) );
	}

	public function test_a_write_needs_an_idempotency_key(): void {
		$body = array(
			'fields'    => $this->fields(),
			'on_create' => (object) array(),
		);

		$this->assertSame( 400, $this->request( 'PUT', '/properties/' . self::DEAL_ID, $body )->get_status() );
	}

	public function test_a_missing_property_has_its_own_error_code(): void {
		$page = self::factory()->post->create();

		foreach ( array( '/posts/999999', "/posts/$page", '/properties/' . self::DEAL_ID ) as $path ) {
			$response = $this->request( 'GET', $path );
			$this->assertSame( 404, $response->get_status() );
			$this->assertSame( 'concord_not_found', $response->get_data()['code'] );
		}
	}

	public function test_a_property_can_be_found_by_its_deal(): void {
		$post = $this->put_post();

		$found = $this->request( 'GET', '/properties/' . self::DEAL_ID )->get_data();

		$this->assertSame( $post->ID, $found['post_id'] );
	}

	public function test_paging_visits_every_property_once(): void {
		$expected = array();
		for ( $number = 0; $number < 5; $number++ ) {
			$expected[] = $this->put_post( array(), array(), wp_generate_uuid4() )->ID;
		}
		self::factory()->post->create();

		$seen  = array();
		$after = 0;
		do {
			$page  = $this->request( 'GET', "/properties?limit=2&after=$after" )->get_data();
			$seen  = array_merge( $seen, array_column( $page['properties'], 'post_id' ) );
			$after = $page['next'];
		} while ( null !== $after );

		$this->assertSame( $expected, $seen );
	}

	public function test_a_post_deleted_while_paging_does_not_hide_the_rest(): void {
		$ids = array();
		for ( $i = 0; $i < 3; $i++ ) {
			$ids[] = $this->put_post( deal_id: wp_generate_uuid4() )->ID;
		}
		wp_cache_flush();
		$delete = static function ( string $query ) use ( $ids ): string {
			global $wpdb;
			return str_contains( $query, "WHERE ID = $ids[1] " ) ? "SELECT * FROM $wpdb->posts WHERE 1 = 0" : $query;
		};
		add_filter( 'query', $delete );
		$page = $this->request( 'GET', '/properties?limit=2&after=0' )->get_data();
		remove_filter( 'query', $delete );

		$this->assertSame( array( $ids[0] ), array_column( $page['properties'], 'post_id' ) );
		$this->assertSame( $ids[1], $page['next'] );
	}

	public function test_two_deals_for_the_same_address_get_different_web_addresses(): void {
		$first  = $this->put_post();
		$second = $this->put_post( array(), array(), wp_generate_uuid4() );

		$this->assertNotSame( $first->ID, $second->ID );
		$this->assertNotSame( get_permalink( $first ), get_permalink( $second ) );
		$this->assertNotSame( $first->post_name, $second->post_name );
	}

	public function test_every_write_raises_the_version(): void {
		$versions = array();
		for ( $number = 0; $number < 3; $number++ ) {
			$versions[] = Property::read( $this->put_post() )['version'];
		}

		$this->assertGreaterThan( $versions[0], $versions[1] );
		$this->assertGreaterThan( $versions[1], $versions[2] );
	}

	public function test_an_address_can_not_put_html_into_the_title(): void {
		$address           = $this->fields()['address'];
		$address['street'] = '<script>alert(1)</script>12 Elm St';

		$this->put();
		$post = $this->put_post( array( 'address' => $address ) );

		$this->assertStringNotContainsString( '<', $post->post_title );
		$this->assertStringContainsString( '12 Elm St, Austin', $post->post_title );
	}
}

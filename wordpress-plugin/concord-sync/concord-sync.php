<?php
/**
 * Plugin Name:       Concord Sync
 * Description:       Publishes property deals that Concord keeps in sync with the CRM and Microsoft Lists.
 * Version:           0.1.0
 * Requires at least: 6.9
 * Requires PHP:      8.3
 * Author:            Rohan Shah
 * License:           MIT
 * Text Domain:       concord-sync
 *
 * @package Concord_Sync
 */

namespace Concord_Sync;

defined( 'ABSPATH' ) || exit;

const VERSION = '0.1.0';

require_once __DIR__ . '/includes/class-installer.php';
require_once __DIR__ . '/includes/class-settings.php';
require_once __DIR__ . '/includes/class-signature.php';
require_once __DIR__ . '/includes/class-property.php';
require_once __DIR__ . '/includes/class-listing-check.php';
require_once __DIR__ . '/includes/class-deliveries.php';
require_once __DIR__ . '/includes/class-changes.php';
require_once __DIR__ . '/includes/class-rest-api.php';
require_once __DIR__ . '/includes/class-edit-screen.php';
require_once __DIR__ . '/includes/class-settings-page.php';
require_once __DIR__ . '/includes/class-public-page.php';

register_activation_hook( __FILE__, array( Installer::class, 'activate' ) );
register_deactivation_hook( __FILE__, array( Installer::class, 'deactivate' ) );

Installer::register();
Settings::register();
Property::register();
Deliveries::register();
Changes::register();
Rest_Api::register();
Edit_Screen::register();
Settings_Page::register();
Public_Page::register();

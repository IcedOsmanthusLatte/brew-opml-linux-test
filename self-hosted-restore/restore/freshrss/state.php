<?php
declare(strict_types=1);

// Read and set state through the same version's native FreshRSS models.
require '/var/www/FreshRSS/cli/_cli.php';
$username = cliInitUser('restorelab');
$entryDao = FreshRSS_Factory::createEntryDao($username);
$feeds = [];
$items = [];

foreach (FreshRSS_Factory::createFeedDao($username)->listFeeds() as $feed) {
    $feeds[] = [
        'url' => $feed->url(false),
        'title' => $feed->name(),
        'folder' => $feed->category()?->name(),
        'id' => $feed->id(),
    ];
}

foreach ($entryDao->listWhere(type: 'a', limit: 20) as $listed) {
    $entry = $entryDao->searchById($listed->id());
    if (!$entry instanceof FreshRSS_Entry) {
        throw new RuntimeException('Listed entry could not be reopened');
    }
    if (in_array('--set-fixture-state', $argv, true)) {
        $selected = in_array($entry->title(), ['A retired', 'B current'], true);
        if ($entryDao->markRead($entry->id(), $selected) === false ||
            $entryDao->markFavorite($entry->id(), $selected) === false) {
            throw new RuntimeException('Could not write fixture state');
        }
        $entry = $entryDao->searchById($listed->id());
    }
    $items[] = [
        'title' => $entry->title(),
        'guid' => $entry->guid(),
        'url' => $entry->link(),
        'body' => trim(strip_tags($entry->content(false))),
        'read' => $entry->isRead(),
        'starred' => $entry->isFavorite(),
    ];
}

echo json_encode([
    'version' => FRESHRSS_VERSION,
    'feeds' => $feeds,
    'items' => $items,
], JSON_PRETTY_PRINT | JSON_UNESCAPED_SLASHES | JSON_THROW_ON_ERROR), PHP_EOL;

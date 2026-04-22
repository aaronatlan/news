<?php
/* ============================================================================
   translate.php — Proxy DeepL pour Le Fil
   ----------------------------------------------------------------------------
   Reçoit un POST JSON { uid, title, summary, content, source_lang }
   Appelle l'API DeepL Free (endpoint api-free.deepl.com) avec la clé
   stockée dans config.php (non versionné, déployé par GitHub Actions).
   Cache le résultat dans ./cache/translations/<sha1>.json pour ne jamais
   re-traduire deux fois le même article.
   ========================================================================== */

declare(strict_types=1);

header('Content-Type: application/json; charset=utf-8');
header('Cache-Control: public, max-age=86400');

// --- Chargement de la clé API -----------------------------------------------
$configFile = __DIR__ . '/config.php';
if (!is_file($configFile)) {
    http_response_code(500);
    echo json_encode(['error' => 'config_missing']);
    exit;
}
/** @var array{deepl_api_key:string} $CONFIG */
$CONFIG = require $configFile;
$apiKey = $CONFIG['deepl_api_key'] ?? '';
if ($apiKey === '') {
    http_response_code(500);
    echo json_encode(['error' => 'api_key_empty']);
    exit;
}

// --- Méthode ----------------------------------------------------------------
if ($_SERVER['REQUEST_METHOD'] !== 'POST') {
    http_response_code(405);
    echo json_encode(['error' => 'method_not_allowed']);
    exit;
}

// --- Parsing du body --------------------------------------------------------
$raw = file_get_contents('php://input');
if ($raw === false || $raw === '') {
    http_response_code(400);
    echo json_encode(['error' => 'empty_body']);
    exit;
}
$input = json_decode($raw, true);
if (!is_array($input)) {
    http_response_code(400);
    echo json_encode(['error' => 'invalid_json']);
    exit;
}

$uid        = trim((string)($input['uid']        ?? ''));
$title      = (string)($input['title']      ?? '');
$summary    = (string)($input['summary']    ?? '');
$content    = (string)($input['content']    ?? '');
$sourceLang = strtoupper(trim((string)($input['source_lang'] ?? 'EN')));

if ($uid === '' || $title === '') {
    http_response_code(400);
    echo json_encode(['error' => 'missing_fields']);
    exit;
}

// DeepL attend des codes langue ISO. On force EN vers EN, tout le reste → refusé
// pour éviter de gaspiller du quota sur du français déjà français.
$ALLOWED_SOURCES = ['EN', 'DE', 'ES', 'IT', 'PT', 'NL', 'PL', 'RU', 'JA', 'ZH'];
if (!in_array($sourceLang, $ALLOWED_SOURCES, true)) {
    $sourceLang = 'EN';
}

// Garde-fou de taille (évite un article énorme qui exploserait le quota)
$MAX_CONTENT_CHARS = 30000;
if (mb_strlen($content) > $MAX_CONTENT_CHARS) {
    $content = mb_substr($content, 0, $MAX_CONTENT_CHARS);
}

// --- Cache ------------------------------------------------------------------
$cacheDir = __DIR__ . '/cache/translations';
if (!is_dir($cacheDir)) {
    @mkdir($cacheDir, 0755, true);
    // .htaccess de protection (au cas où l'upload SFTP n'aurait pas copié
    // celui livré avec le code — ceinture + bretelles).
    @file_put_contents($cacheDir . '/.htaccess', "Require all denied\n");
}
// Clé cache : uid + hash du contenu (un article ré-scrapé avec un texte plus
// long doit être re-traduit, pas servi depuis le cache du précédent passage).
$cacheKey  = sha1($uid . '|' . sha1($title . '|' . $summary . '|' . $content));
$cacheFile = $cacheDir . '/' . $cacheKey . '.json';

if (is_file($cacheFile)) {
    $cached = @file_get_contents($cacheFile);
    if ($cached !== false && $cached !== '') {
        header('X-Translate-Cache: HIT');
        echo $cached;
        exit;
    }
}

// --- Appel DeepL ------------------------------------------------------------
/**
 * Appelle l'API DeepL sur un tableau de textes (un seul appel batch = un seul
 * aller-retour HTTP, et DeepL facture au caractère total → aucun surcoût).
 *
 * @param string[] $texts
 * @return string[]|null Tableau de traductions dans le même ordre, ou null sur erreur.
 */
function deepl_translate_batch(array $texts, string $sourceLang, string $apiKey): ?array
{
    if (count($texts) === 0) return [];

    // L'endpoint Free est obligatoire quand la clé se termine par ":fx"
    $endpoint = (substr($apiKey, -3) === ':fx')
        ? 'https://api-free.deepl.com/v2/translate'
        : 'https://api.deepl.com/v2/translate';

    // Construction du corps x-www-form-urlencoded (plusieurs `text=` permis)
    $fields = [
        'target_lang'          => 'FR',
        'source_lang'          => $sourceLang,
        'preserve_formatting'  => '1',
        'tag_handling'         => 'html',
        'formality'            => 'default',
    ];
    $body = http_build_query($fields);
    foreach ($texts as $t) {
        $body .= '&text=' . rawurlencode($t);
    }

    $ch = curl_init($endpoint);
    curl_setopt_array($ch, [
        CURLOPT_POST           => true,
        CURLOPT_POSTFIELDS     => $body,
        CURLOPT_RETURNTRANSFER => true,
        CURLOPT_TIMEOUT        => 30,
        CURLOPT_CONNECTTIMEOUT => 10,
        CURLOPT_HTTPHEADER     => [
            'Authorization: DeepL-Auth-Key ' . $apiKey,
            'Content-Type: application/x-www-form-urlencoded',
            'User-Agent: LeFil/1.0 (news.tedx-telecomsudparis.fr)',
        ],
    ]);
    $resp = curl_exec($ch);
    $code = curl_getinfo($ch, CURLINFO_HTTP_CODE);
    $err  = curl_error($ch);
    curl_close($ch);

    if ($resp === false || $code < 200 || $code >= 300) {
        error_log("DeepL error: HTTP $code — $err — resp=" . substr((string)$resp, 0, 300));
        return null;
    }
    $data = json_decode((string)$resp, true);
    if (!is_array($data) || !isset($data['translations']) || !is_array($data['translations'])) {
        return null;
    }
    return array_map(static fn($t) => (string)($t['text'] ?? ''), $data['translations']);
}

// On envoie les 3 champs en un seul batch
$batch = [
    $title,
    $summary,
    $content,
];
$translated = deepl_translate_batch($batch, $sourceLang, $apiKey);

if ($translated === null || count($translated) !== 3) {
    http_response_code(502);
    echo json_encode(['error' => 'deepl_failed']);
    exit;
}

$out = [
    'uid'         => $uid,
    'title'       => $translated[0],
    'summary'     => $translated[1],
    'content'     => $translated[2],
    'source_lang' => $sourceLang,
    'target_lang' => 'FR',
    'translated_at' => gmdate('c'),
];
$encoded = json_encode($out, JSON_UNESCAPED_UNICODE | JSON_UNESCAPED_SLASHES);

// Écriture cache (non bloquante si échec)
@file_put_contents($cacheFile, $encoded, LOCK_EX);

header('X-Translate-Cache: MISS');
echo $encoded;

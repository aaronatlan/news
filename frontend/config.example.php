<?php
/* ============================================================================
   config.example.php — Gabarit de configuration
   ----------------------------------------------------------------------------
   Copier en config.php puis renseigner la clé DeepL Free.
   En production, config.php est généré automatiquement par le workflow
   GitHub Actions à partir du secret DEEPL_API_KEY et déployé par SFTP.
   config.php est dans .gitignore — ne jamais le committer.
   ========================================================================== */

return [
    // Clé API DeepL Free. Se récupère sur https://www.deepl.com/pro-api
    // (plan "API Free" — 500 000 caractères/mois gratuits).
    // Les clés Free se terminent par ":fx" ; le proxy détecte automatiquement
    // l'endpoint à utiliser.
    'deepl_api_key' => 'REMPLACER_PAR_LA_CLE_DEEPL',
];

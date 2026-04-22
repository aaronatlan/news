# News — Application d'information PWA

Agrégateur RSS quotidien (actualité, sciences, économie) installable comme une application sur iPhone et Android.

```
news-app/
├── backend/
│   ├── fetch_articles.py    # Collecte RSS + stockage SQLite + export JSON
│   ├── cleanup.py           # Purge autonome des articles > 7 jours
│   ├── feeds.yaml           # Liste des flux RSS (éditable)
│   └── requirements.txt
├── frontend/
│   ├── index.html           # Shell de la PWA
│   ├── css/style.css
│   ├── js/app.js
│   ├── manifest.json        # Manifest PWA (installation mobile)
│   ├── service-worker.js    # Cache offline
│   ├── articles.json        # Données (généré par le cron)
│   ├── translate.php        # Proxy DeepL pour traduire EN→FR à la demande
│   ├── config.example.php   # Gabarit de config (la vraie clé est déployée par le cron)
│   ├── cache/               # Cache serveur des traductions (protégé .htaccess)
│   └── icons/
├── .github/workflows/
│   └── daily-fetch.yml      # Cron quotidien GitHub Actions → SFTP Gandi
└── README.md
```

---

## 1. Créer le repo GitHub

Sur [github.com](https://github.com), créer un nouveau repo **privé** (au choix : `news` ou autre). Puis, depuis ton Mac, en ligne de commande :

```bash
cd ~/Documents                       # ou où tu veux
git clone https://github.com/TON_USER/TON_REPO.git news
cd news
# Copier le contenu de ce dossier dans le repo
cp -r /chemin/vers/News/. .
git add .
git commit -m "initial commit"
git push
```

---

## 2. Récupérer tes identifiants SFTP Gandi

Sur [admin.gandi.net](https://admin.gandi.net) → **Hébergement Web** → clique sur ton instance **GPRODUCTION** → onglet **SFTP / SSH**.

Tu trouveras :

- **Serveur SFTP** (ex. `sftp.dc0.gpaas.net`)
- **Port** (en général `22`)
- **Utilisateur** (ton login Gandi pour l'instance)
- **Mot de passe** (ou clé SSH si configurée)

Note aussi le **chemin de destination** sur le serveur. Sur Simple Hosting c'est généralement `/lamp0/web/vhosts/default/htdocs` (pour le site par défaut) ou un sous-dossier d'un vhost configuré. Si tu as un vhost nommé, l'adresse est `/lamp0/web/vhosts/TON-VHOST/htdocs`.

> **Astuce** : en attendant d'avoir un nom de domaine, ton instance expose un URL automatique HTTPS du type `https://[hash].dc0.gpaas.net/`. Tu la trouveras dans le panneau Gandi, section "Domaines". C'est cet URL qui servira à installer la PWA.

---

## 3. Configurer les secrets GitHub

Dans ton repo GitHub : **Settings → Secrets and variables → Actions → New repository secret**.

Crée **6 secrets** :

| Nom | Valeur |
|-----|--------|
| `GANDI_SFTP_HOST` | ex. `sftp.dc0.gpaas.net` |
| `GANDI_SFTP_PORT` | `22` |
| `GANDI_SFTP_USER` | ton login SFTP Gandi |
| `GANDI_SFTP_PASSWORD` | ton mot de passe SFTP Gandi |
| `GANDI_REMOTE_PATH` | ex. `/lamp0/web/vhosts/default/htdocs` |
| `DEEPL_API_KEY` | clé DeepL Free — voir section **13** |

---

## 4. Premier déploiement (manuel)

Dans l'onglet **Actions** de ton repo GitHub :

1. Sélectionne le workflow **Daily News Fetch**
2. Clique sur **Run workflow** → **Run workflow** (bouton vert)
3. Attends environ 2 minutes — tu verras les étapes s'enchaîner : fetch RSS → cleanup → upload SFTP vers Gandi.

Si tout est vert, va sur l'URL HTTPS de ton instance Gandi (ou ton domaine si tu en as un) — tu dois voir l'app.

---

## 5. Cron quotidien

Le fichier `.github/workflows/daily-fetch.yml` contient `cron: '0 6 * * *'` → **tous les jours à 06:00 UTC** (soit 7h l'hiver / 8h l'été en France).

Pour modifier l'heure, change cette ligne. Syntaxe cron : `minute heure jour mois jour-semaine`.

Exemples :
- `'0 5 * * *'` → 5h UTC (7h été / 6h hiver)
- `'30 4 * * *'` → 4h30 UTC (6h30 été / 5h30 hiver)

> GitHub Actions utilise **UTC**, pas l'heure de Paris — pense à ajuster si tu veux un horaire précis.

---

## 6. Installer la PWA sur ton téléphone

### Sur iPhone (Safari)

1. Ouvre l'URL de ton app (ex. `https://TON-SITE.dc0.gpaas.net/`)
2. Appuie sur l'icône **Partager** (carré avec flèche vers le haut)
3. Fais défiler → **Sur l'écran d'accueil**
4. Valide. L'app apparaît comme une vraie appli, avec son icône.

### Sur Android (Chrome)

1. Ouvre l'URL
2. Menu ⋮ (3 points) → **Installer l'application** ou **Ajouter à l'écran d'accueil**
3. Valide.

> L'installation PWA **exige HTTPS**. L'URL par défaut `.gpaas.net` fourni par Gandi est déjà en HTTPS, donc ça marche.

---

## 7. Ajouter un nom de domaine (optionnel)

Quand tu seras prêt, dans le panneau Gandi :

1. **Domaine** → acheter ou importer un nom (ex. `lefil.moi`)
2. **Hébergement Web → GPRODUCTION → Domaines** → ajouter un vhost pour `lefil.moi` qui pointe sur `htdocs/`
3. Gandi génère automatiquement un certificat Let's Encrypt (HTTPS gratuit)
4. Dans `GANDI_REMOTE_PATH` (secret GitHub), ajuste si besoin le chemin du vhost : `/lamp0/web/vhosts/lefil.moi/htdocs`
5. Re-run le workflow pour redéployer

---

## 8. Modifier les sources RSS

Édite `backend/feeds.yaml` et commit/push. Le prochain run quotidien utilisera la nouvelle config.

Format :

```yaml
- name: "Nom affiché de la source"
  url:  "https://exemple.fr/rss.xml"
  category: actualite       # actualite | sciences | economie
  lang: fr                   # fr | en
  priority: 1                # 1 (haute) à 3 (basse)
  max_items: 30              # optionnel — limite le nb d'articles
```

---

## 9. Tester en local

```bash
cd backend
pip install -r requirements.txt
python fetch_articles.py
cp articles.json ../frontend/articles.json

# Lance un serveur local pour ouvrir la PWA
cd ../frontend
python -m http.server 8000
# Ouvre http://localhost:8000 dans Safari / Chrome
```

Note : le service worker et l'installation PWA ne marchent que si la page est servie en HTTPS ou via `localhost` (Safari accepte `localhost` pour le dev).

---

## 10. Articles complets vs extraits

Les flux RSS fournissent rarement le texte intégral. L'app distingue deux cas :

- **Contenu étoffé** (≥ 300 caractères) : affiché tel quel dans la modale.
- **Extrait court** (< 300 caractères) : affiché avec une note « disponible en extrait seulement — lisez l'article complet chez [source] ».

Dans tous les cas, un bouton **« Lire sur [source] »** en bas ouvre l'article complet sur le site d'origine. C'est ce que tu as choisi (Option 1 de notre discussion).

Les sources qui fournissent du contenu complet : arXiv, The Guardian, RFI (partiel). Les autres (Le Monde, Les Échos, BBC, Libération…) fournissent des extraits — tu ouvriras ces articles sur le site de la source.

---

## 11. Résolution de problèmes

**Le workflow GitHub Actions échoue sur l'étape SFTP**
→ Vérifier les 5 secrets (pas de faute dans les noms). Tester la connexion SFTP depuis ton Mac : `sftp -P 22 USER@sftp.dc0.gpaas.net`.

**`articles.json` n'est pas à jour sur le site**
→ Vérifier que le workflow s'est bien exécuté dans l'onglet **Actions**. Vérifier sur Gandi via SFTP que le fichier est bien à jour dans `htdocs/`.

**Certains flux RSS échouent (log "flux invalide")**
→ C'est normal : certains sites bloquent les bots par IP (Akamai / Cloudflare). Ignorer ou remplacer dans `feeds.yaml`.

**L'app ne s'installe pas sur iPhone**
→ Safari exige HTTPS. Vérifier qu'on utilise bien l'URL `https://…`, pas `http://`.

**Catégorie vide sur certaines dates**
→ L'app garde un historique glissant de 7 jours. Si tu n'as que 3 jours d'articles (parce que le cron n'a tourné que 3 fois), c'est normal.

**Le bouton « Traduire » renvoie « Échec — réessayer »**
→ Ouvrir la console navigateur pour voir le message exact. Cas courants :
- `HTTP 500 — config_missing` : le secret `DEEPL_API_KEY` n'est pas défini côté GitHub, ou le dernier déploiement ne contient pas `config.php`. Re-lance le workflow.
- `HTTP 500 — api_key_empty` : le secret est vide, ajouter la clé puis redéployer.
- `HTTP 502 — deepl_failed` : DeepL a refusé la requête (quota épuisé, clé invalide, langue source non supportée). Voir les logs `error_log` de PHP côté Gandi.

---

## 13. Traduction FR des articles en anglais

Les articles en anglais affichent un bouton **« Traduire en français »** dans la modale de lecture. La traduction passe par **DeepL API Free** (500 000 caractères/mois offerts) via un proxy PHP hébergé chez Gandi — la clé reste côté serveur et n'est jamais exposée au navigateur.

### Créer la clé DeepL

1. Aller sur [deepl.com/pro-api](https://www.deepl.com/pro-api) → s'inscrire au plan **API Free** (gratuit, carte bancaire demandée pour prévenir les abus mais jamais prélevée tant que tu restes en Free).
2. Dans le dashboard → section **Votre clé d'authentification pour l'API DeepL**.
3. Copier la clé (se termine par `:fx` pour les comptes Free).
4. Dans GitHub → **Settings → Secrets → Actions** → créer un secret nommé `DEEPL_API_KEY` avec cette valeur.
5. Relancer le workflow **Daily News Fetch** manuellement : il va déployer `translate.php` + un `config.php` contenant la clé.

### Comportement

- Seuls les articles dont `lang ≠ fr` affichent le bouton.
- Au clic, titre + résumé + corps sont envoyés à DeepL en **un seul appel batch** (minimise la latence et le quota).
- Le résultat est caché à **deux niveaux** :
  - **localStorage** du navigateur — invalidé si le contenu de l'article change (ré-scraping).
  - **cache fichier serveur** (`frontend/cache/translations/`) — bénéficie à tous les visiteurs, survit au déploiement.
- Un article plafonné à **30 000 caractères** maximum de corps pour protéger le quota sur les rares sources très longues.

### Consommation

Hypothèse pessimiste : 40 articles en anglais/jour × 3 500 caractères moyens = 140 000 caractères/jour. Mais comme tu ne traduis que **ce que tu lis** (et que le cache évite les doublons), la consommation réelle sera bien plus faible. Le quota Free de 500 000 caractères/mois est très large pour un usage personnel.

Si tu dépasses un jour, DeepL renverra un 456 ; le bouton affichera « Échec — réessayer » et tu pourras soit attendre le mois suivant, soit passer au plan payant (20 €/mois illimité).

### Désactiver temporairement

Pour couper la fonctionnalité sans toucher au code : supprimer le secret `DEEPL_API_KEY` → au prochain déploiement, `config.php` sera généré avec une clé vide → le proxy renverra 500 et le bouton affichera simplement une erreur. Alternative plus propre : retirer l'appel `Generate frontend/config.php` du workflow.

---

## 14. Coûts

- **GitHub Actions** : gratuit pour repo privé jusqu'à 2000 min/mois (ce cron consomme ~2 min/jour = 60 min/mois).
- **Gandi Simple Hosting** : ton abonnement actuel.
- **Nom de domaine** : optionnel, ~12 €/an chez Gandi pour un `.fr`.
- **DeepL API Free** : gratuit jusqu'à 500 000 caractères/mois (carte bancaire requise à l'inscription mais non prélevée tant que tu restes en Free).

---

## Licence

Usage personnel. Les articles récupérés restent la propriété de leurs sources respectives — l'app agit comme un lecteur RSS, comme Feedly ou Flipboard.

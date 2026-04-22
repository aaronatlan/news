/* ==========================================================================
   Service Worker — News
   Cache l'app shell pour fonctionnement offline.
   Les données (articles.json) sont toujours fetchées via le réseau, avec
   fallback au cache en cas de coupure.
   ========================================================================== */

const CACHE_NAME = 'news-v5';
const APP_SHELL = [
  './',
  './index.html',
  './manifest.json',
  './css/style.css',
  './js/app.js',
  './icons/favicon.svg',
  './icons/icon-192.png',
  './icons/icon-512.png',
];

// Install : pré-cache l'app shell
self.addEventListener('install', (event) => {
  event.waitUntil(
    caches.open(CACHE_NAME).then(cache => cache.addAll(APP_SHELL).catch(() => {}))
  );
  self.skipWaiting();
});

// Activate : supprime les anciens caches
self.addEventListener('activate', (event) => {
  event.waitUntil(
    caches.keys().then(keys => Promise.all(
      keys.filter(k => k !== CACHE_NAME).map(k => caches.delete(k))
    ))
  );
  self.clients.claim();
});

// Fetch :
//   - articles.json → network-first (toujours tenter du frais, fallback cache)
//   - app shell     → cache-first  (rapide, revalidation en arrière-plan)
self.addEventListener('fetch', (event) => {
  const req = event.request;
  if (req.method !== 'GET') return;

  const url = new URL(req.url);
  const isData = url.pathname.endsWith('/articles.json') || url.pathname.endsWith('articles.json');
  // translate.php est un endpoint dynamique : jamais mis en cache côté SW.
  // Le cache applicatif (localStorage + cache PHP serveur) suffit.
  const isTranslate = url.pathname.endsWith('/translate.php');

  if (isTranslate) {
    return; // laisse passer au réseau sans interception
  }
  if (isData) {
    event.respondWith(networkFirst(req));
  } else {
    event.respondWith(cacheFirst(req));
  }
});

async function networkFirst(req) {
  const cache = await caches.open(CACHE_NAME);
  try {
    const fresh = await fetch(req);
    if (fresh && fresh.ok) cache.put(req, fresh.clone());
    return fresh;
  } catch (e) {
    const cached = await cache.match(req);
    if (cached) return cached;
    throw e;
  }
}

async function cacheFirst(req) {
  const cache = await caches.open(CACHE_NAME);
  const cached = await cache.match(req);
  if (cached) {
    // Revalidation en arrière-plan
    fetch(req).then(fresh => {
      if (fresh && fresh.ok) cache.put(req, fresh);
    }).catch(() => {});
    return cached;
  }
  try {
    const fresh = await fetch(req);
    if (fresh && fresh.ok) cache.put(req, fresh.clone());
    return fresh;
  } catch (e) {
    // Fallback : page offline minimale
    if (req.mode === 'navigate') {
      return new Response(
        '<!DOCTYPE html><html lang="fr"><head><meta charset="UTF-8"><title>Hors ligne</title><style>body{font-family:sans-serif;text-align:center;padding:40px;color:#333}</style></head><body><h1>Hors ligne</h1><p>Vérifiez votre connexion et réessayez.</p></body></html>',
        { headers: { 'Content-Type': 'text/html; charset=utf-8' }, status: 503 }
      );
    }
    throw e;
  }
}

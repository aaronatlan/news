/* ==========================================================================
   News — logique frontend
   ========================================================================== */

'use strict';

const DATA_URL = 'articles.json';
const CATEGORY_LABELS = {
  actualite: 'Actualité',
  sciences:  'Sciences',
  economie:  'Économie',
};

// Paramètres du classement Top 10
const TOP_N              = 10;
const TOP_MIN_PER_CAT    = 2;     // plancher garanti si possible, par catégorie
const TOP_MAX_PER_CAT    = 5;     // plafond (évite qu'une catégorie monopolise)
const TOP_MAX_PER_SOURCE = 2;     // évite qu'une source monopolise
const TOP_MIN_CONTENT_CH = 600;   // texte brut minimum pour être "complet"
const TOP_CATEGORIES     = ['actualite', 'sciences', 'economie'];
const DATE_FMT = new Intl.DateTimeFormat('fr-FR', {
  weekday: 'long', day: 'numeric', month: 'long',
});
const TIME_FMT = new Intl.DateTimeFormat('fr-FR', {
  hour: '2-digit', minute: '2-digit',
});

/* ---------- État ---------- */
const state = {
  articles: [],
  generatedAt: null,
  category: 'top10',     // vue par défaut
  dateOffset: 0,         // 0 = aujourd'hui, -1 = hier, etc.
  dates: [],             // liste des jours disponibles (YYYY-MM-DD, desc)
};

/* ---------- Sélecteurs DOM ---------- */
const feedEl       = document.getElementById('feed');
const tabsEl       = document.querySelector('.category-tabs');
const currentDateEl = document.getElementById('current-date');
const prevDayBtn   = document.getElementById('prev-day');
const nextDayBtn   = document.getElementById('next-day');
const themeToggle  = document.getElementById('theme-toggle');
const refreshBtn   = document.getElementById('refresh-btn');
const lastUpdateEl = document.getElementById('last-update');
const modal        = document.getElementById('article-modal');
const modalContent = document.getElementById('modal-content');

/* ---------- Thème ---------- */
function initTheme() {
  const saved = localStorage.getItem('theme');
  if (saved === 'dark' || saved === 'light') {
    document.documentElement.setAttribute('data-theme', saved);
  }
}
themeToggle.addEventListener('click', () => {
  const current = document.documentElement.getAttribute('data-theme');
  const systemDark = window.matchMedia('(prefers-color-scheme: dark)').matches;
  const isDark = current === 'dark' || (!current && systemDark);
  const next = isDark ? 'light' : 'dark';
  document.documentElement.setAttribute('data-theme', next);
  localStorage.setItem('theme', next);
});

/* ---------- Chargement des données ---------- */
async function loadArticles() {
  try {
    // Cache-busting léger : query param avec la date (change chaque minute)
    const bust = Math.floor(Date.now() / 60000);
    const response = await fetch(`${DATA_URL}?v=${bust}`, { cache: 'no-cache' });
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    const data = await response.json();

    state.articles = Array.isArray(data.articles) ? data.articles : [];
    state.generatedAt = data.generated_at || null;

    computeAvailableDates();
    render();
    updateLastUpdate();
  } catch (err) {
    console.error('Erreur chargement articles.json :', err);
    renderError(err);
  }
}

function computeAvailableDates() {
  // Jours uniques (ISO YYYY-MM-DD) présents dans les articles, du + récent au + ancien
  const set = new Set();
  for (const a of state.articles) {
    if (!a.published_at) continue;
    const d = new Date(a.published_at);
    if (!isNaN(d)) set.add(isoDay(d));
  }
  // On ajoute toujours "aujourd'hui" en tête même si 0 article ce jour
  set.add(isoDay(new Date()));
  state.dates = Array.from(set).sort().reverse();
  // S'assurer que dateOffset reste valide
  if (-state.dateOffset >= state.dates.length) {
    state.dateOffset = -(state.dates.length - 1);
  }
}

function isoDay(d) {
  const y = d.getFullYear();
  const m = String(d.getMonth() + 1).padStart(2, '0');
  const day = String(d.getDate()).padStart(2, '0');
  return `${y}-${m}-${day}`;
}

/* ---------- Filtrage ---------- */
function getVisibleArticles() {
  const selectedDay = state.dates[-state.dateOffset] || isoDay(new Date());

  if (state.category === 'top10') {
    return getTopArticles(selectedDay);
  }

  return state.articles.filter(a => {
    if (state.category !== 'all' && a.category !== state.category) return false;
    if (!a.published_at) return false;
    return isoDay(new Date(a.published_at)) === selectedDay;
  }).sort((a, b) => {
    return new Date(b.published_at) - new Date(a.published_at);
  });
}

/* ---------- Classement Top 10 ----------
   Critères :
   - article du jour sélectionné
   - has_full_content (pas de paywall / tronqué)
   - contenu texte substantiel (≥ 600 caractères)
   Score = base selon priorité source (héritée de feeds.yaml côté backend)
         + longueur de contenu (log)
         + présence d'une image
         + bonus récence
   Diversité : maximum 5 articles par catégorie dans le top. */
function getTopArticles(selectedDay) {
  const candidates = state.articles.filter(a => {
    if (!a.has_full_content) return false;
    if (!a.published_at) return false;
    if (isoDay(new Date(a.published_at)) !== selectedDay) return false;
    // Longueur texte brut (sans HTML)
    const textLen = stripHtmlLen(a.content || '');
    return textLen >= TOP_MIN_CONTENT_CH;
  });

  // Plus récent = date la plus récente du jour sélectionné parmi les candidats
  const maxTs = candidates.reduce((m, a) => {
    const t = new Date(a.published_at).getTime();
    return t > m ? t : m;
  }, 0);
  const DAY_MS = 24 * 3600 * 1000;

  const scored = candidates.map(a => {
    const textLen = stripHtmlLen(a.content || '');
    // Priorité source (1=haute, 3=basse) → bonus (3 pour prio 1, 1 pour prio 3)
    const prio = Number.isInteger(a.source_priority) ? a.source_priority : 2;
    const priorityBonus = (4 - prio) * 1.5;                  // 4.5 / 3 / 1.5
    const lenBonus = Math.min(Math.log10(textLen / 400) * 1.2, 2.5);
    const imgBonus = a.image_url ? 0.4 : 0;
    const ageHours = maxTs ? (maxTs - new Date(a.published_at).getTime()) / 3600000 : 0;
    const recencyBonus = Math.max(0, 1 - ageHours / 24);     // 1 → 0 sur 24h
    // Petite pénalité pour les sources "via Google News" qui redirigent
    const redirectPenalty = /news\.google\.com/.test(a.url) ? -0.8 : 0;
    // arXiv = contenu très technique, moins "relevant" pour un Top 10 généraliste
    const arxivPenalty = /arxiv\.org/.test(a.url) ? -1.2 : 0;
    const score = priorityBonus + lenBonus + imgBonus + recencyBonus
                  + redirectPenalty + arxivPenalty;
    return { article: a, score };
  }).sort((x, y) => y.score - x.score);

  const scoreMap = new Map(scored.map(s => [s.article, s.score]));
  const byCat = {};
  for (const cat of TOP_CATEGORIES) byCat[cat] = [];
  for (const { article } of scored) {
    if (byCat[article.category]) byCat[article.category].push(article);
  }

  const picked = [];
  const pickedSet = new Set();
  const catCounts = {};
  const srcCounts = {};
  for (const cat of TOP_CATEGORIES) catCounts[cat] = 0;

  const tryAdd = (article, { ignoreSrcCap = false, ignoreCatCap = false } = {}) => {
    if (pickedSet.has(article)) return false;
    const c = article.category;
    const s = article.source;
    if (!ignoreCatCap && (catCounts[c] || 0) >= TOP_MAX_PER_CAT) return false;
    if (!ignoreSrcCap && (srcCounts[s] || 0) >= TOP_MAX_PER_SOURCE) return false;
    picked.push(article);
    pickedSet.add(article);
    catCounts[c] = (catCounts[c] || 0) + 1;
    srcCounts[s] = (srcCounts[s] || 0) + 1;
    return true;
  };

  // Phase 1 : garantir le plancher de TOP_MIN_PER_CAT par catégorie.
  // On prend les meilleurs de chaque catégorie jusqu'à atteindre le minimum.
  // Si une catégorie n'a pas assez de candidats (paywall, etc.), on accepte
  // le manque et on remplira ailleurs en phase 2.
  for (const cat of TOP_CATEGORIES) {
    for (const article of byCat[cat]) {
      if ((catCounts[cat] || 0) >= TOP_MIN_PER_CAT) break;
      tryAdd(article);
    }
  }

  // Phase 2 : remplir le reste en suivant le score global, caps actifs.
  for (const { article } of scored) {
    if (picked.length >= TOP_N) break;
    tryAdd(article);
  }

  // Phase 3 : si on n'a pas TOP_N, relâche le cap par source.
  if (picked.length < TOP_N) {
    for (const { article } of scored) {
      if (picked.length >= TOP_N) break;
      tryAdd(article, { ignoreSrcCap: true });
    }
  }

  // Phase 4 : en dernier recours, relâche aussi le cap catégorie.
  if (picked.length < TOP_N) {
    for (const { article } of scored) {
      if (picked.length >= TOP_N) break;
      tryAdd(article, { ignoreSrcCap: true, ignoreCatCap: true });
    }
  }

  // Tri final par score (pour présenter la liste ordonnée par pertinence,
  // le plancher min-par-cat ayant déjà sélectionné les items).
  picked.sort((a, b) => (scoreMap.get(b) || 0) - (scoreMap.get(a) || 0));
  return picked;
}

function stripHtmlLen(html) {
  // Approximation rapide : enlève les balises, compresse les blancs
  return html.replace(/<[^>]+>/g, ' ').replace(/\s+/g, ' ').trim().length;
}

/* ---------- Rendu ---------- */
function render() {
  updateDateLabel();
  const items = getVisibleArticles();
  const isTop = state.category === 'top10';

  feedEl.classList.toggle('feed-top10', isTop);

  if (items.length === 0) {
    const msg = isTop
      ? `<p><strong>Pas encore de Top 10 pour ce jour.</strong></p>
         <p>Le classement ne retient que les articles dont le texte complet est disponible dans l'app.</p>`
      : `<p><strong>Aucun article pour ce jour.</strong></p>
         <p>Essayez une autre date ou catégorie.</p>`;
    feedEl.innerHTML = `<div class="empty">${msg}</div>`;
    return;
  }

  const frag = document.createDocumentFragment();
  if (isTop) {
    const header = document.createElement('div');
    header.className = 'top10-header';
    header.innerHTML = `
      <h2>Top 10 du jour</h2>
      <p>Les 10 articles les plus substantiels de la journée, texte intégral disponible dans l'app.</p>
    `;
    frag.appendChild(header);
  }
  items.forEach((a, i) => {
    frag.appendChild(renderCard(a, isTop ? i + 1 : null));
  });
  feedEl.replaceChildren(frag);
}

function renderCard(article, rank) {
  const card = document.createElement('article');
  card.className = 'article-card';
  if (rank) card.classList.add('article-card-ranked');
  card.dataset.uid = article.uid;

  const pubDate = new Date(article.published_at);
  const timeStr = isNaN(pubDate) ? '' : TIME_FMT.format(pubDate);
  const catLabel = CATEGORY_LABELS[article.category] || article.category;

  const thumbHTML = article.image_url
    ? `<img class="article-thumb" src="${escapeAttr(article.image_url)}" alt="" loading="lazy" onerror="this.remove()">`
    : '';

  const rankHTML = rank
    ? `<span class="article-rank" aria-label="Rang ${rank}">${rank}</span>`
    : '';

  const extractBadge = !article.has_full_content
    ? `<span class="extract-badge" title="Contenu limité à un extrait — article complet chez ${escapeAttr(article.source)}">Extrait</span>`
    : '';

  card.innerHTML = `
    ${rankHTML}
    <div class="article-main">
      <div class="article-meta">
        <span class="category-badge ${article.category}" aria-hidden="true"></span>
        <span class="source-name">${escapeHtml(article.source)}</span>
        <span>·</span>
        <span>${catLabel}</span>
        ${timeStr ? `<span>·</span><span>${timeStr}</span>` : ''}
        ${extractBadge}
      </div>
      <h2 class="article-title">${escapeHtml(article.title)}</h2>
      <p class="article-summary">${escapeHtml(article.summary || '')}</p>
    </div>
    ${thumbHTML}
  `;
  card.addEventListener('click', () => openModal(article));
  return card;
}

function renderError(err) {
  feedEl.innerHTML = `
    <div class="error">
      <p><strong>Impossible de charger les articles.</strong></p>
      <p>${escapeHtml(err.message || 'erreur inconnue')}</p>
      <button onclick="location.reload()">Réessayer</button>
    </div>`;
}

/* ---------- Date label ---------- */
function updateDateLabel() {
  const iso = state.dates[-state.dateOffset];
  let label = 'Aujourd\'hui';
  if (iso) {
    const d = new Date(iso + 'T12:00:00');
    const todayIso = isoDay(new Date());
    if (iso === todayIso) label = 'Aujourd\'hui';
    else {
      const yest = new Date();
      yest.setDate(yest.getDate() - 1);
      if (iso === isoDay(yest)) label = 'Hier';
      else label = DATE_FMT.format(d);
    }
  }
  currentDateEl.textContent = label;
  // Désactive les flèches en bout de liste
  prevDayBtn.disabled = (-state.dateOffset) >= (state.dates.length - 1);
  nextDayBtn.disabled = state.dateOffset >= 0;
  prevDayBtn.style.opacity = prevDayBtn.disabled ? 0.3 : 1;
  nextDayBtn.style.opacity = nextDayBtn.disabled ? 0.3 : 1;
}

function updateLastUpdate() {
  if (!state.generatedAt) { lastUpdateEl.textContent = ''; return; }
  const d = new Date(state.generatedAt);
  if (isNaN(d)) return;
  const timeStr = TIME_FMT.format(d);
  const dayStr = DATE_FMT.format(d);
  lastUpdateEl.textContent = `Mis à jour ${dayStr} à ${timeStr}`;
}

/* ---------- Modal article ---------- */
// Langues considérées comme "traduisibles" → affichage du bouton Traduire.
// Le français natif ne l'a évidemment pas. Les autres langues restent
// refusées par le proxy PHP si non supportées par DeepL.
const TRANSLATABLE_LANGS = new Set(['en', 'de', 'es', 'it', 'pt', 'nl', 'pl', 'ru', 'ja', 'zh']);
const TRANSLATE_ENDPOINT = 'translate.php';
const TRANSLATE_CACHE_PREFIX = 'tr:';   // clé localStorage : tr:<uid>:<hash>

function openModal(article) {
  const pubDate = new Date(article.published_at);
  const dateStr = isNaN(pubDate) ? '' : `${DATE_FMT.format(pubDate)} · ${TIME_FMT.format(pubDate)}`;
  const catLabel = CATEGORY_LABELS[article.category] || article.category;

  const notice = !article.has_full_content
    ? `<div class="truncated-note">
         Cet article est disponible en extrait seulement. Lisez-le dans son intégralité chez ${escapeHtml(article.source)}.
       </div>`
    : '';

  const lang = String(article.lang || 'fr').toLowerCase();
  const canTranslate = TRANSLATABLE_LANGS.has(lang);
  const translateBtn = canTranslate
    ? `<button class="translate-btn" type="button" data-translate-toggle aria-live="polite">
         Traduire en français
       </button>`
    : '';

  modalContent.innerHTML = `
    <p class="meta">
      <span class="source-name">${escapeHtml(article.source)}</span>
      · ${catLabel}${dateStr ? ' · ' + dateStr : ''}
    </p>
    ${translateBtn}
    <h1 data-field="title">${escapeHtml(article.title)}</h1>
    ${notice}
    <div class="article-body" data-field="content">${article.content || '<p>Contenu indisponible.</p>'}</div>
    <a class="read-more" href="${escapeAttr(article.url)}" target="_blank" rel="noopener noreferrer">
      Lire sur ${escapeHtml(article.source)} ↗
    </a>
  `;

  if (canTranslate) {
    const btn = modalContent.querySelector('[data-translate-toggle]');
    bindTranslateButton(btn, article);
  }

  modal.setAttribute('aria-hidden', 'false');
  document.body.style.overflow = 'hidden';
}

/* ---------- Traduction à la demande (DeepL via translate.php) ---------- */
// État local pour la modale ouverte : texte d'origine + texte traduit + mode courant.
let currentTranslationState = null;

function bindTranslateButton(btn, article) {
  const originalTitle   = article.title || '';
  const originalSummary = article.summary || '';
  const originalContent = article.content || '';
  const sourceLang      = String(article.lang || 'en').toUpperCase();

  currentTranslationState = {
    mode: 'original',          // 'original' | 'translated'
    original: { title: originalTitle, summary: originalSummary, content: originalContent },
    translated: null,          // rempli après 1er fetch réussi
  };

  btn.addEventListener('click', async () => {
    if (!currentTranslationState) return;
    if (currentTranslationState.mode === 'translated') {
      applyArticleText(currentTranslationState.original, btn, false);
      currentTranslationState.mode = 'original';
      return;
    }

    // Déjà traduit plus tôt ? on applique sans ré-appeler le réseau.
    if (currentTranslationState.translated) {
      applyArticleText(currentTranslationState.translated, btn, true);
      currentTranslationState.mode = 'translated';
      return;
    }

    // Cache localStorage (survit aux rechargements)
    const cacheKey = buildCacheKey(article);
    const cached = readTranslationCache(cacheKey);
    if (cached) {
      currentTranslationState.translated = cached;
      applyArticleText(cached, btn, true);
      currentTranslationState.mode = 'translated';
      return;
    }

    // Appel réseau
    setTranslateBtnLoading(btn, true);
    try {
      const data = await fetchTranslation(article, sourceLang);
      const translated = {
        title:   data.title   || originalTitle,
        summary: data.summary || originalSummary,
        content: data.content || originalContent,
      };
      currentTranslationState.translated = translated;
      writeTranslationCache(cacheKey, translated);
      applyArticleText(translated, btn, true);
      currentTranslationState.mode = 'translated';
    } catch (err) {
      console.error('Traduction échouée :', err);
      setTranslateBtnError(btn, err);
    } finally {
      setTranslateBtnLoading(btn, false);
    }
  });
}

function applyArticleText(text, btn, isTranslated) {
  const titleEl   = modalContent.querySelector('[data-field="title"]');
  const contentEl = modalContent.querySelector('[data-field="content"]');
  if (titleEl)   titleEl.textContent = decodeEntities(text.title);
  // content peut contenir du HTML (scraping trafilatura renvoie du markup)
  if (contentEl) contentEl.innerHTML = text.content || '<p>Contenu indisponible.</p>';
  btn.textContent = isTranslated ? 'Voir la version originale' : 'Traduire en français';
  btn.classList.toggle('is-translated', isTranslated);
  // Remonte en haut pour que l'utilisateur voie le nouveau titre
  modalContent.scrollTop = 0;
}

// DeepL renvoie des entités HTML (&amp;, &#39;…) même pour les titres :
// on les décode pour un affichage propre via textContent.
function decodeEntities(s) {
  if (!s) return '';
  const tmp = document.createElement('div');
  tmp.innerHTML = String(s);
  return tmp.textContent || '';
}

function setTranslateBtnLoading(btn, isLoading) {
  if (isLoading) {
    btn.disabled = true;
    btn.dataset.prevText = btn.textContent;
    btn.textContent = 'Traduction en cours…';
    btn.classList.add('is-loading');
  } else {
    btn.disabled = false;
    btn.classList.remove('is-loading');
    if (btn.dataset.prevText && btn.textContent === 'Traduction en cours…') {
      btn.textContent = btn.dataset.prevText;
    }
    delete btn.dataset.prevText;
  }
}

function setTranslateBtnError(btn, err) {
  btn.textContent = 'Échec — réessayer';
  btn.classList.add('is-error');
  setTimeout(() => {
    btn.classList.remove('is-error');
    btn.textContent = 'Traduire en français';
  }, 3500);
}

async function fetchTranslation(article, sourceLang) {
  const resp = await fetch(TRANSLATE_ENDPOINT, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      uid:         article.uid,
      title:       article.title || '',
      summary:     article.summary || '',
      content:     article.content || '',
      source_lang: sourceLang,
    }),
  });
  if (!resp.ok) {
    let detail = '';
    try { detail = (await resp.json()).error || ''; } catch (_) {}
    throw new Error(`HTTP ${resp.status}${detail ? ' — ' + detail : ''}`);
  }
  return resp.json();
}

function buildCacheKey(article) {
  // On inclut un hash court du contenu : si l'article est ré-scrapé avec
  // un texte plus complet, on force une nouvelle traduction.
  const sig = shortHash((article.title || '') + '|' + (article.content || '').length);
  return TRANSLATE_CACHE_PREFIX + article.uid + ':' + sig;
}
function shortHash(s) {
  // FNV-1a 32-bit, suffisant pour invalider le cache sur changement de contenu.
  let h = 0x811c9dc5;
  for (let i = 0; i < s.length; i++) {
    h ^= s.charCodeAt(i);
    h = (h + ((h << 1) + (h << 4) + (h << 7) + (h << 8) + (h << 24))) >>> 0;
  }
  return h.toString(16);
}

function readTranslationCache(key) {
  try {
    const raw = localStorage.getItem(key);
    if (!raw) return null;
    const obj = JSON.parse(raw);
    if (!obj || typeof obj.title !== 'string') return null;
    return obj;
  } catch (_) { return null; }
}
function writeTranslationCache(key, value) {
  try { localStorage.setItem(key, JSON.stringify(value)); }
  catch (_) { /* quota plein : on ignore silencieusement */ }
}

function closeModal() {
  modal.setAttribute('aria-hidden', 'true');
  document.body.style.overflow = '';
  currentTranslationState = null;
}

modal.addEventListener('click', (e) => {
  if (e.target.hasAttribute('data-close') || e.target.closest('[data-close]')) {
    closeModal();
  }
});
document.addEventListener('keydown', (e) => {
  if (e.key === 'Escape' && modal.getAttribute('aria-hidden') === 'false') closeModal();
});

/* ---------- Tabs & navigation date ---------- */
tabsEl.addEventListener('click', (e) => {
  const btn = e.target.closest('.tab');
  if (!btn) return;
  document.querySelectorAll('.tab').forEach(t => {
    t.classList.toggle('active', t === btn);
    t.setAttribute('aria-selected', t === btn ? 'true' : 'false');
  });
  state.category = btn.dataset.category;
  render();
});

prevDayBtn.addEventListener('click', () => {
  if (-state.dateOffset < state.dates.length - 1) {
    state.dateOffset -= 1;
    render();
  }
});
nextDayBtn.addEventListener('click', () => {
  if (state.dateOffset < 0) {
    state.dateOffset += 1;
    render();
  }
});

refreshBtn.addEventListener('click', () => {
  feedEl.innerHTML = '<div class="loading"><div class="spinner"></div><p>Actualisation…</p></div>';
  loadArticles();
});

/* ---------- Sécurité / échappement ---------- */
function escapeHtml(str) {
  return String(str ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}
function escapeAttr(str) { return escapeHtml(str); }

/* ---------- Service Worker ---------- */
if ('serviceWorker' in navigator) {
  window.addEventListener('load', () => {
    navigator.serviceWorker.register('service-worker.js').catch(err => {
      console.warn('SW registration failed:', err);
    });
  });
}

/* ---------- Init ---------- */
initTheme();
loadArticles();

// Re-fetch auto quand l'app revient au premier plan après + de 5 min
let lastVisibility = Date.now();
document.addEventListener('visibilitychange', () => {
  if (!document.hidden && Date.now() - lastVisibility > 5 * 60 * 1000) {
    loadArticles();
  }
  lastVisibility = Date.now();
});

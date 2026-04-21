/* ==========================================================================
   Le Fil — logique frontend
   ========================================================================== */

'use strict';

const DATA_URL = 'articles.json';
const CATEGORY_LABELS = {
  actualite: 'Actualité',
  sciences:  'Sciences',
  economie:  'Économie',
};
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
  category: 'all',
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
  return state.articles.filter(a => {
    if (state.category !== 'all' && a.category !== state.category) return false;
    if (!a.published_at) return false;
    return isoDay(new Date(a.published_at)) === selectedDay;
  }).sort((a, b) => {
    return new Date(b.published_at) - new Date(a.published_at);
  });
}

/* ---------- Rendu ---------- */
function render() {
  updateDateLabel();
  const items = getVisibleArticles();

  if (items.length === 0) {
    feedEl.innerHTML = `
      <div class="empty">
        <p><strong>Aucun article pour ce jour.</strong></p>
        <p>Essayez une autre date ou catégorie.</p>
      </div>`;
    return;
  }

  const frag = document.createDocumentFragment();
  for (const a of items) {
    frag.appendChild(renderCard(a));
  }
  feedEl.replaceChildren(frag);
}

function renderCard(article) {
  const card = document.createElement('article');
  card.className = 'article-card';
  card.dataset.uid = article.uid;

  const pubDate = new Date(article.published_at);
  const timeStr = isNaN(pubDate) ? '' : TIME_FMT.format(pubDate);
  const catLabel = CATEGORY_LABELS[article.category] || article.category;

  const thumbHTML = article.image_url
    ? `<img class="article-thumb" src="${escapeAttr(article.image_url)}" alt="" loading="lazy" onerror="this.remove()">`
    : '';

  card.innerHTML = `
    <div class="article-main">
      <div class="article-meta">
        <span class="category-badge ${article.category}" aria-hidden="true"></span>
        <span class="source-name">${escapeHtml(article.source)}</span>
        <span>·</span>
        <span>${catLabel}</span>
        ${timeStr ? `<span>·</span><span>${timeStr}</span>` : ''}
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
function openModal(article) {
  const pubDate = new Date(article.published_at);
  const dateStr = isNaN(pubDate) ? '' : `${DATE_FMT.format(pubDate)} · ${TIME_FMT.format(pubDate)}`;
  const catLabel = CATEGORY_LABELS[article.category] || article.category;

  const notice = !article.has_full_content
    ? `<div class="truncated-note">
         Cet article est disponible en extrait seulement. Lisez-le dans son intégralité chez ${escapeHtml(article.source)}.
       </div>`
    : '';

  modalContent.innerHTML = `
    <p class="meta">
      <span class="source-name">${escapeHtml(article.source)}</span>
      · ${catLabel}${dateStr ? ' · ' + dateStr : ''}
    </p>
    <h1>${escapeHtml(article.title)}</h1>
    ${notice}
    <div class="article-body">${article.content || '<p>Contenu indisponible.</p>'}</div>
    <a class="read-more" href="${escapeAttr(article.url)}" target="_blank" rel="noopener noreferrer">
      Lire sur ${escapeHtml(article.source)} ↗
    </a>
  `;

  modal.setAttribute('aria-hidden', 'false');
  document.body.style.overflow = 'hidden';
}

function closeModal() {
  modal.setAttribute('aria-hidden', 'true');
  document.body.style.overflow = '';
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

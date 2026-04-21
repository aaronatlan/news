#!/usr/bin/env python3
"""
fetch_articles.py — Collecte quotidienne des articles RSS.

- Parse tous les flux RSS listés dans feeds.yaml.
- Stocke les articles dans SQLite (articles.db), avec dédoublonnage par URL.
- Exporte articles.json consommé par la PWA frontend.
- Purge les articles > 7 jours.

Prévu pour être exécuté par GitHub Actions (cron quotidien), mais fonctionne
aussi en local : `python fetch_articles.py`.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import sqlite3
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import bleach
import feedparser
import requests
import trafilatura
import yaml
from bs4 import BeautifulSoup
from dateutil import parser as dateparser

# ---------- CONFIG ----------

BASE_DIR = Path(__file__).resolve().parent
FEEDS_FILE = BASE_DIR / "feeds.yaml"
DB_FILE = BASE_DIR / "articles.db"
OUTPUT_JSON = BASE_DIR / "articles.json"

RETENTION_DAYS = 7
MIN_PER_CATEGORY = 10
HTTP_TIMEOUT = 20  # secondes
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) "
    "Version/17.0 Safari/605.1.15"
)

# --- Scraping du contenu complet (pour les flux qui donnent juste un extrait)
SCRAPE_WORKERS = 6          # nb de requêtes HTTP en parallèle
SCRAPE_TIMEOUT = 15         # secondes par article
MIN_FULL_CONTENT_CHARS = 500  # seuil pour considérer un article comme "complet"
# Domaines à ne même pas tenter de scraper (paywall dur / anti-bot strict).
# On évite de perdre du temps dessus ; on garde l'extrait RSS + bouton source.
SCRAPE_SKIP_DOMAINS = {
    # Ajouter ici si un domaine s'avère systématiquement bloqué.
    # Ex : "www.lesechos.fr",
}
# Marqueurs de paywall — si présents, on garde la version RSS.
PAYWALL_MARKERS = (
    "réservé aux abonnés",
    "article réservé",
    "contenu réservé",
    "pour lire la suite",
    "abonnez-vous",
    "subscribe to read",
    "subscribers only",
)

# Tags/attrs HTML autorisés dans le contenu des articles (tout le reste est
# supprimé pour éviter XSS + allégeer le JSON).
ALLOWED_TAGS = [
    "p", "br", "strong", "em", "b", "i", "u", "a",
    "ul", "ol", "li", "blockquote", "h2", "h3", "h4",
    "code", "pre", "figure", "figcaption", "img",
]
ALLOWED_ATTRS = {
    "a": ["href", "title"],
    "img": ["src", "alt", "title"],
}

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("fetch")


# ---------- MODELES ----------

@dataclass
class Feed:
    name: str
    url: str
    category: str
    lang: str
    priority: int
    max_items: int | None = None  # None = pas de limite


@dataclass
class Article:
    uid: str
    title: str
    summary: str      # texte court (200 chars max)
    content: str      # HTML nettoyé (peut être vide si flux tronqué)
    has_full_content: bool
    url: str
    source: str
    category: str
    lang: str
    published_at: str  # ISO 8601 UTC
    fetched_at: str    # ISO 8601 UTC
    image_url: str | None = None
    source_priority: int = 2  # 1 = haute, 3 = basse (hérité de feeds.yaml)


# ---------- UTILITAIRES ----------

def load_feeds() -> list[Feed]:
    with open(FEEDS_FILE, "r", encoding="utf-8") as f:
        data = yaml.safe_load(f)
    feeds = []
    for entry in data.get("feeds", []):
        feeds.append(Feed(
            name=entry["name"],
            url=entry["url"],
            category=entry["category"],
            lang=entry.get("lang", "fr"),
            priority=int(entry.get("priority", 2)),
            max_items=entry.get("max_items"),
        ))
    return feeds


def make_uid(url: str) -> str:
    """UID stable à partir de l'URL canonique."""
    parsed = urlparse(url)
    canonical = f"{parsed.scheme}://{parsed.netloc}{parsed.path}".rstrip("/").lower()
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def clean_html(raw_html: str) -> str:
    """Nettoie le HTML d'un article (sanitize + strip des classes/styles)."""
    if not raw_html:
        return ""
    # bleach supprime les tags/attrs non whitelistés
    cleaned = bleach.clean(
        raw_html,
        tags=ALLOWED_TAGS,
        attributes=ALLOWED_ATTRS,
        strip=True,
        strip_comments=True,
    )
    # Normalisation : supprime les whitespace excessifs
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


def html_to_text(html: str, max_len: int = 300) -> str:
    """Convertit du HTML en texte plat, tronqué à max_len."""
    if not html:
        return ""
    # Supprime les warnings de BS quand l'input ressemble à une URL/filename
    import warnings
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        soup = BeautifulSoup(html, "html.parser")
    text = soup.get_text(separator=" ", strip=True)
    text = re.sub(r"\s+", " ", text)
    if len(text) > max_len:
        text = text[:max_len].rsplit(" ", 1)[0] + "…"
    return text


def extract_image(entry: Any, content_html: str = "") -> str | None:
    """Essaie de dénicher une image de couverture dans l'entry RSS."""
    # 1. media:content ou media:thumbnail
    if hasattr(entry, "media_content"):
        for media in entry.media_content:
            if media.get("url"):
                return media["url"]
    if hasattr(entry, "media_thumbnail"):
        for media in entry.media_thumbnail:
            if media.get("url"):
                return media["url"]
    # 2. enclosures
    if hasattr(entry, "enclosures"):
        for enc in entry.enclosures:
            if enc.get("type", "").startswith("image/") and enc.get("href"):
                return enc["href"]
    # 3. première <img> dans le contenu HTML
    if content_html:
        soup = BeautifulSoup(content_html, "html.parser")
        img = soup.find("img")
        if img and img.get("src"):
            return img["src"]
    return None


def parse_published(entry: Any) -> datetime:
    """Date de publication → datetime UTC. Fallback sur now() si absent/invalide."""
    for key in ("published", "updated", "created"):
        raw = entry.get(key)
        if not raw:
            continue
        try:
            dt = dateparser.parse(raw)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc)
        except (ValueError, TypeError):
            continue
    # published_parsed est un time.struct_time
    for key in ("published_parsed", "updated_parsed"):
        t = entry.get(key)
        if t:
            try:
                return datetime.fromtimestamp(time.mktime(t), tz=timezone.utc)
            except Exception:
                continue
    return datetime.now(timezone.utc)


def extract_content(entry: Any) -> tuple[str, bool]:
    """
    Retourne (contenu_html_propre, has_full_content).
    `has_full_content=True` quand le contenu semble suffisamment étoffé
    (>= 300 caractères de texte). En dessous, on marque l'article comme
    "extrait tronqué" et l'UI affiche une note incitant à ouvrir la source.
    """
    # Ordre de préférence : content:encoded > content > summary_detail > summary
    raw = ""
    if hasattr(entry, "content") and entry.content:
        # feedparser normalise content:encoded dans entry.content
        raw = entry.content[0].get("value", "")
    if not raw and hasattr(entry, "summary_detail"):
        raw = entry.summary_detail.get("value", "")
    if not raw:
        raw = entry.get("summary", "") or entry.get("description", "")

    cleaned = clean_html(raw)
    text_len = len(html_to_text(cleaned, max_len=10000))
    has_full = text_len >= 300
    return cleaned, has_full


# ---------- SCRAPING (pour récupérer le texte complet des articles) ----------

# Session partagée avec headers "navigateur" pour éviter les 403 basiques
_session = requests.Session()
_session.headers.update({
    "User-Agent": USER_AGENT,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "fr-FR,fr;q=0.9,en-US;q=0.7,en;q=0.6",
    "Accept-Encoding": "gzip, deflate",
    "Cache-Control": "no-cache",
    "Pragma": "no-cache",
})


def scrape_full_content(url: str) -> tuple[str, int]:
    """
    Télécharge la page article et extrait le contenu principal avec trafilatura.

    Retourne (html_nettoyé, longueur_texte).
    Si échec (réseau, paywall détecté, extraction vide), retourne ("", 0).
    """
    # Skip des domaines réputés bloqués
    try:
        host = urlparse(url).netloc.lower()
    except Exception:
        return "", 0
    if host in SCRAPE_SKIP_DOMAINS:
        return "", 0

    try:
        resp = _session.get(url, timeout=SCRAPE_TIMEOUT, allow_redirects=True)
    except Exception as e:  # noqa: BLE001
        log.debug("scrape network error for %s: %s", url, e)
        return "", 0

    if resp.status_code != 200 or not resp.text:
        log.debug("scrape HTTP %d for %s", resp.status_code, url)
        return "", 0

    try:
        extracted_html = trafilatura.extract(
            resp.text,
            url=url,
            output_format="html",
            include_images=True,
            include_links=True,
            include_comments=False,
            include_tables=False,
            favor_recall=True,
        )
    except Exception as e:  # noqa: BLE001
        log.debug("scrape extract error for %s: %s", url, e)
        return "", 0

    if not extracted_html:
        return "", 0

    cleaned = clean_html(extracted_html)
    plain = html_to_text(cleaned, max_len=100000)

    # Détection paywall : si marqueur présent à la fin du texte, on refuse
    tail = plain[-400:].lower() if len(plain) > 400 else plain.lower()
    if any(marker in tail for marker in PAYWALL_MARKERS):
        log.debug("paywall detected on %s", url)
        return "", 0

    return cleaned, len(plain)


def scrape_missing_articles(articles: list["Article"], existing_uids: set[str]) -> int:
    """
    Pour chaque article pas encore en base ET dont le contenu RSS est tronqué,
    tente de récupérer le contenu complet par scraping (parallèle).

    Modifie les articles in-place. Retourne le nb d'articles upgradés.
    """
    to_scrape = [
        a for a in articles
        if a.uid not in existing_uids and not a.has_full_content
    ]
    if not to_scrape:
        log.info("Scraping : rien à récupérer (tous les articles complets ou déjà en DB)")
        return 0

    log.info("Scraping : %d article(s) à récupérer en parallèle (workers=%d)",
             len(to_scrape), SCRAPE_WORKERS)

    upgraded = 0
    t0 = time.time()

    with ThreadPoolExecutor(max_workers=SCRAPE_WORKERS) as pool:
        future_to_article = {pool.submit(scrape_full_content, a.url): a for a in to_scrape}
        done = 0
        for future in as_completed(future_to_article):
            article = future_to_article[future]
            done += 1
            try:
                html, text_len = future.result()
            except Exception as e:  # noqa: BLE001
                log.debug("scrape worker error: %s", e)
                continue
            if html and text_len >= MIN_FULL_CONTENT_CHARS:
                article.content = html
                article.has_full_content = True
                # Met à jour le summary à partir du nouveau contenu
                article.summary = html_to_text(html, max_len=300)
                upgraded += 1
            if done % 25 == 0:
                log.info("  scraping progress : %d / %d", done, len(to_scrape))

    elapsed = time.time() - t0
    log.info("Scraping terminé : %d / %d upgradé(s) en %.1fs",
             upgraded, len(to_scrape), elapsed)
    return upgraded


# ---------- COLLECTE ----------

def fetch_feed(feed: Feed) -> list[Article]:
    """Parse un flux RSS et retourne la liste d'articles extraits."""
    log.info("Fetching %s [%s]", feed.name, feed.category)
    try:
        # feedparser gère ETag/Last-Modified et timeouts via requests
        parsed = feedparser.parse(
            feed.url,
            agent=USER_AGENT,
            request_headers={"Accept": "application/rss+xml, application/xml, text/xml"},
        )
    except Exception as e:  # noqa: BLE001
        log.warning("  → erreur réseau %s: %s", feed.name, e)
        return []

    if parsed.bozo and not parsed.entries:
        log.warning("  → flux invalide %s: %s", feed.name, parsed.bozo_exception)
        return []

    articles: list[Article] = []
    now_iso = datetime.now(timezone.utc).isoformat()

    entries = parsed.entries
    if feed.max_items:
        entries = entries[: feed.max_items]

    for entry in entries:
        url = entry.get("link") or entry.get("id") or ""
        if not url:
            continue
        title = (entry.get("title") or "").strip()
        if not title:
            continue

        content_html, has_full = extract_content(entry)
        summary = html_to_text(content_html, max_len=300)
        published = parse_published(entry)
        image = extract_image(entry, content_html)

        articles.append(Article(
            uid=make_uid(url),
            title=title,
            summary=summary,
            content=content_html,
            has_full_content=has_full,
            url=url,
            source=feed.name,
            category=feed.category,
            lang=feed.lang,
            published_at=published.isoformat(),
            fetched_at=now_iso,
            image_url=image,
            source_priority=feed.priority,
        ))

    log.info("  → %d articles extraits", len(articles))
    return articles


# ---------- SQLITE ----------

SCHEMA = """
CREATE TABLE IF NOT EXISTS articles (
    uid TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    summary TEXT,
    content TEXT,
    has_full_content INTEGER DEFAULT 0,
    url TEXT NOT NULL,
    source TEXT NOT NULL,
    category TEXT NOT NULL,
    lang TEXT DEFAULT 'fr',
    image_url TEXT,
    published_at TEXT NOT NULL,
    fetched_at TEXT NOT NULL,
    source_priority INTEGER DEFAULT 2
);
CREATE INDEX IF NOT EXISTS idx_published ON articles(published_at DESC);
CREATE INDEX IF NOT EXISTS idx_category  ON articles(category, published_at DESC);
"""


def init_db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_FILE)
    conn.executescript(SCHEMA)
    # Migration : ajoute source_priority si la colonne n'existe pas sur une DB
    # créée avant l'introduction du champ.
    cur = conn.cursor()
    cur.execute("PRAGMA table_info(articles)")
    cols = {row[1] for row in cur.fetchall()}
    if "source_priority" not in cols:
        log.info("DB migration : ajout de la colonne source_priority")
        cur.execute("ALTER TABLE articles ADD COLUMN source_priority INTEGER DEFAULT 2")
        conn.commit()
    return conn


def backfill_source_priorities(conn: sqlite3.Connection, feeds: list[Feed]) -> None:
    """
    Met à jour la priorité des articles déjà en DB à partir du feeds.yaml courant.
    Utile quand on change une priorité dans la config : les anciens articles
    s'alignent sur la nouvelle valeur au prochain run.
    """
    cur = conn.cursor()
    for feed in feeds:
        cur.execute(
            "UPDATE articles SET source_priority = ? WHERE source = ?",
            (feed.priority, feed.name),
        )
    conn.commit()


def load_existing_uids_with_full_content(conn: sqlite3.Connection) -> set[str]:
    """
    Retourne les UIDs déjà présents en DB avec un contenu complet.
    Permet d'éviter de re-scraper les articles déjà enrichis lors des runs précédents.
    Les articles en DB avec has_full_content=0 seront ré-essayés.
    """
    cur = conn.cursor()
    cur.execute("SELECT uid FROM articles WHERE has_full_content = 1")
    return {row[0] for row in cur.fetchall()}


def load_all_existing_uids(conn: sqlite3.Connection) -> set[str]:
    """Tous les UIDs en DB (utile pour savoir ce qui est vraiment nouveau)."""
    cur = conn.cursor()
    cur.execute("SELECT uid FROM articles")
    return {row[0] for row in cur.fetchall()}


def update_article_content(
    conn: sqlite3.Connection,
    uid: str,
    content: str,
    summary: str,
    has_full: bool,
) -> None:
    """Met à jour le contenu d'un article existant (quand on l'a enrichi par scraping)."""
    cur = conn.cursor()
    cur.execute(
        """
        UPDATE articles
        SET content = ?, summary = ?, has_full_content = ?
        WHERE uid = ?
        """,
        (content, summary, 1 if has_full else 0, uid),
    )
    conn.commit()


def upsert_articles(conn: sqlite3.Connection, articles: list[Article]) -> int:
    """Insère uniquement les nouveaux articles (idempotent). Retourne le nb inséré."""
    inserted = 0
    cur = conn.cursor()
    for a in articles:
        try:
            cur.execute(
                """
                INSERT OR IGNORE INTO articles
                (uid, title, summary, content, has_full_content, url, source,
                 category, lang, image_url, published_at, fetched_at, source_priority)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    a.uid, a.title, a.summary, a.content,
                    1 if a.has_full_content else 0,
                    a.url, a.source, a.category, a.lang, a.image_url,
                    a.published_at, a.fetched_at, a.source_priority,
                ),
            )
            if cur.rowcount > 0:
                inserted += 1
        except sqlite3.Error as e:
            log.warning("DB error for %s: %s", a.url, e)
    conn.commit()
    return inserted


def purge_old(conn: sqlite3.Connection, days: int = RETENTION_DAYS) -> int:
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    cur = conn.cursor()
    cur.execute("DELETE FROM articles WHERE published_at < ?", (cutoff,))
    deleted = cur.rowcount
    conn.commit()
    # Compact DB périodiquement
    conn.execute("VACUUM")
    return deleted


# ---------- EXPORT ----------

def export_json(conn: sqlite3.Connection) -> dict:
    """Construit le payload articles.json."""
    cur = conn.cursor()
    cur.execute(
        """
        SELECT uid, title, summary, content, has_full_content, url, source,
               category, lang, image_url, published_at, fetched_at, source_priority
        FROM articles
        ORDER BY published_at DESC
        """
    )
    rows = cur.fetchall()

    articles_list = [
        {
            "uid": r[0],
            "title": r[1],
            "summary": r[2],
            "content": r[3],
            "has_full_content": bool(r[4]),
            "url": r[5],
            "source": r[6],
            "category": r[7],
            "lang": r[8],
            "image_url": r[9],
            "published_at": r[10],
            "fetched_at": r[11],
            "source_priority": r[12] if r[12] is not None else 2,
        }
        for r in rows
    ]

    # Compteurs par catégorie (pour afficher les tabs avec badges)
    counts = {"actualite": 0, "sciences": 0, "economie": 0}
    for a in articles_list:
        cat = a["category"]
        if cat in counts:
            counts[cat] += 1

    payload = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "retention_days": RETENTION_DAYS,
        "total": len(articles_list),
        "counts_by_category": counts,
        "articles": articles_list,
    }

    with open(OUTPUT_JSON, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)

    return payload


# ---------- MAIN ----------

def main() -> int:
    log.info("=== Début collecte RSS ===")
    feeds = load_feeds()
    log.info("%d flux configurés", len(feeds))

    conn = init_db()
    # Réaligne les priorités des articles existants sur la config courante
    backfill_source_priorities(conn, feeds)

    # Cache : UIDs déjà en base avec contenu complet (on ne les re-scrape pas)
    uids_with_full_content = load_existing_uids_with_full_content(conn)
    log.info("Cache DB : %d article(s) déjà enrichi(s)", len(uids_with_full_content))

    all_articles: list[Article] = []
    total_fetched = 0
    errors = 0

    # 1) Parsing de tous les flux RSS
    for feed in feeds:
        try:
            articles = fetch_feed(feed)
            total_fetched += len(articles)
            all_articles.extend(articles)
        except Exception as e:  # noqa: BLE001
            log.error("Erreur sur %s: %s", feed.name, e)
            errors += 1

    # 2) Scraping du contenu complet pour les articles à contenu tronqué.
    #    On exclut les articles qui sont DÉJÀ en DB avec has_full_content=1.
    upgraded = scrape_missing_articles(all_articles, uids_with_full_content)

    # 3) Upsert en DB (idempotent grâce à INSERT OR IGNORE).
    #    Pour les articles déjà en DB mais qu'on a enrichis via scraping, on
    #    fait un UPDATE explicite.
    existing_all = load_all_existing_uids(conn)
    new_articles = [a for a in all_articles if a.uid not in existing_all]
    refreshed = [
        a for a in all_articles
        if a.uid in existing_all
        and a.uid not in uids_with_full_content
        and a.has_full_content
    ]

    total_inserted = upsert_articles(conn, new_articles)
    for a in refreshed:
        update_article_content(conn, a.uid, a.content, a.summary, a.has_full_content)

    deleted = purge_old(conn)
    payload = export_json(conn)
    conn.close()

    log.info("=== Résumé ===")
    log.info("Articles récupérés : %d", total_fetched)
    log.info("Scrapés (full text): %d", upgraded)
    log.info("Nouveaux insérés   : %d", total_inserted)
    log.info("Existants enrichis : %d", len(refreshed))
    log.info("Anciens purgés     : %d", deleted)
    log.info("Erreurs flux       : %d", errors)
    log.info("Total en base      : %d", payload["total"])
    log.info("Par catégorie      : %s", payload["counts_by_category"])

    # Statistique : part d'articles avec contenu complet
    full = sum(1 for a in payload["articles"] if a["has_full_content"])
    if payload["total"] > 0:
        pct = 100 * full / payload["total"]
        log.info("Articles complets  : %d / %d (%.0f%%)",
                 full, payload["total"], pct)

    # Alerte si une catégorie a moins de MIN_PER_CATEGORY articles
    for cat, count in payload["counts_by_category"].items():
        if count < MIN_PER_CATEGORY:
            log.warning("⚠  catégorie '%s' n'a que %d article(s)", cat, count)

    # Exit code non-zéro si collecte complètement vide
    if payload["total"] == 0:
        log.error("Aucun article récupéré — échec.")
        return 1

    return 0


if __name__ == "__main__":
    sys.exit(main())

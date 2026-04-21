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
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import bleach
import feedparser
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
    fetched_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_published ON articles(published_at DESC);
CREATE INDEX IF NOT EXISTS idx_category  ON articles(category, published_at DESC);
"""


def init_db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_FILE)
    conn.executescript(SCHEMA)
    conn.commit()
    return conn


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
                 category, lang, image_url, published_at, fetched_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    a.uid, a.title, a.summary, a.content,
                    1 if a.has_full_content else 0,
                    a.url, a.source, a.category, a.lang, a.image_url,
                    a.published_at, a.fetched_at,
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
               category, lang, image_url, published_at, fetched_at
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

    total_fetched = 0
    total_inserted = 0
    errors = 0

    for feed in feeds:
        try:
            articles = fetch_feed(feed)
            total_fetched += len(articles)
            inserted = upsert_articles(conn, articles)
            total_inserted += inserted
        except Exception as e:  # noqa: BLE001
            log.error("Erreur sur %s: %s", feed.name, e)
            errors += 1

    deleted = purge_old(conn)
    payload = export_json(conn)
    conn.close()

    log.info("=== Résumé ===")
    log.info("Articles récupérés : %d", total_fetched)
    log.info("Nouveaux insérés   : %d", total_inserted)
    log.info("Anciens purgés     : %d", deleted)
    log.info("Erreurs flux       : %d", errors)
    log.info("Total en base      : %d", payload["total"])
    log.info("Par catégorie      : %s", payload["counts_by_category"])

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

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
import html as html_mod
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
    # Certains flux (Science & Vie, Futura Sciences) livrent le contenu avec
    # les balises HTML déjà échappées en entités (`&lt;p&gt;...&lt;/p&gt;`).
    # Si bleach reçoit ce texte, il laisse les entités intactes et le HTML
    # finit rendu en clair dans l'app. On détecte et on désescape avant parsing.
    # On limite la détection au début du flux pour éviter un unescape inutile
    # quand l'entité apparaît légitimement dans le corps (ex : code samples).
    head = raw_html[:2000].lower()
    # Détection d'au moins deux marqueurs de balises encodées (évite les
    # faux positifs sur un simple `&lt;` isolé dans du texte).
    if sum(head.count(tok) for tok in (
        "&lt;p", "&lt;h", "&lt;a ", "&lt;a&gt;", "&lt;div", "&lt;span",
        "&lt;br", "&lt;img", "&lt;ul", "&lt;ol", "&lt;li", "&lt;strong",
        "&lt;em", "&lt;b&gt;", "&lt;i&gt;",
    )) >= 2:
        raw_html = html_mod.unescape(raw_html)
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


# ---------- NETTOYAGE ANTI-BRUIT ----------
#
# Le scraping récupère tout le contenu principal, mais laisse passer :
# - les inserts "Advertisement / SKIP ADVERTISEMENT" (NYT)
# - "Passer la publicité" (Le Figaro)
# - les encarts newsletter inline ("Subscriber-only newsletter",
#   "Sign up to…", blurb court)
# - les labels orphelins en fin d'article ("Topics:", "Tags:")
# - les sommaires audio/vidéo (timestamps type "0:45", "1:49")
# - les headers type "Tehran12:08 a.m. April 22" des live blogs
# - la duplication du titre en tête du contenu
# Le post-traitement ci-dessous retire ces paragraphes sans toucher au corps.

# Texte exact (insensible à la casse) qui fait disqualifier un paragraphe.
NOISE_EXACT = frozenset(s.lower() for s in [
    "advertisement", "advertisements", "advert", "ads", "ad",
    "publicité", "publicite", "pub",
    "skip advertisement", "skip ad", "skip ads", "skip to content",
    "passer la publicité", "passer la publicite",
    "passer la pub", "passer l'annonce",
    "subscriber-only newsletter", "subscribers only", "abonnés seulement",
    "sign up", "s'inscrire", "inscription", "s'abonner",
    "topics:", "tags:", "related:", "related articles",
    "sur le même sujet", "à lire aussi", "lire aussi", "voir aussi",
    "plus sur ce sujet", "plus d'articles", "recommandé", "recommended",
    "share", "share this", "share this article",
    "partager", "partager cet article", "partager sur",
    "comments", "commentaires",
    "all rights reserved", "copyright",
    "getty images", "afp", "reuters", "associated press", "ap",
    "read more", "continue reading", "en savoir plus",
    "continuer la lecture", "lire la suite",
    "you may like", "on the same subject", "similar articles",
    # --- ajouts v2 ---
    # NYT : "Supported by" en-tête de page
    "supported by",
    # Nature : labels de catégorie orphelins dans un <li>
    "news and views", "research highlight", "perspective", "editorial",
    "news feature", "world view", "career feature", "career column",
    "in retrospect", "retrospective", "correspondence",
    # BFM Business : headers podcast répétés
    "podcast", "autres épisodes", "autres episodes",
    # Live blogs : marqueurs de direct
    "• direct", "direct :", "en direct",
    "ce qu'il faut savoir", "ce qu'il faut retenir",
    # RFI : orphelins audio
    "publié le :", "publié le", "published on", "published on:",
    # Références / DOI orphelins
    "references", "bibliographie", "références", "voir les sources",
    # Crédits iconographiques génériques
    "illustration", "credit", "credit:", "crédit", "crédit photo",
    "photo", "photo :", "source :", "source:",
    # Newsletter CTA orphelin (en complément de strip_newsletter_block)
    "newsletter",
])

# Préfixes : un paragraphe court (<= 200 chars) commençant par l'un d'eux
# est considéré comme bruit (typiquement un insert newsletter ou un CTA).
NOISE_PREFIXES = tuple(s.lower() for s in [
    "sign up to ", "sign up for ",
    "s'inscrire à ", "s'abonner à ",
    "suivez-nous", "follow us",
    "newsletter ",
    "abonnez-vous", "subscribe to ", "subscribe now",
    "already a subscriber", "déjà abonné",
    "cet article est réservé", "article réservé aux abonnés",
    "pour lire la suite",
    "cet article est extrait",
    "à lire aussi", "à lire également",
    "more from ",
    "partager sur ",
    # --- ajouts v2 ---
    "supported by ",       # NYT
    "publié le ",          # RFI
    "écouter - ", "ecouter - ", "écouter -", "ecouter -",
    "listen - ",
    "retrouvez le ", "retrouvez l'émission ", "retrouvez l'emission ",
    "doi: ", "doi : ", "doi:",
    "prices may be subject to",
    "prices vary by",
    "rent or buy this article",
    "access nature", "get nature+",
    "cancel any time",
    "receive 51 print issues",
    "only $", "from $", "from$",
    "this article features text from",
    "this article was originally published",
    "© ",
])

# Regex : ligne = bruit si elle matche.
NOISE_RE = [
    # timestamps audio/vidéo nus : "0:45", "1:49", "12:03"
    re.compile(r"^\d{1,2}:\d{2}\s*$"),
    # en-tête live blog "Tehran12:08 a.m. April 22", "Beirut11:38 p.m. April 21"
    re.compile(r"^[A-Z][a-zÀ-ÿ]+\d{1,2}:\d{2}\s*(a\.m\.|p\.m\.|AM|PM)?.{0,40}$"),
    # variantes "Advertisement" suffixées d'un chiffre
    re.compile(r"^advertisement\s*\d*\s*$", re.I),
    re.compile(r"^skip\s+ad(vertisement)?\s*\d*\s*$", re.I),
    re.compile(r"^passer\s+la\s+(publicité|publicite|pub)\s*$", re.I),
    # Durée audio/vidéo avec label : "Écouter - 19:30", "Listen - 12:03"
    re.compile(r"^(écouter|ecouter|listen|regarder|watch)\s*[-–—]?\s*\d{1,2}:\d{2}\s*$", re.I),
    # Prix Nature "$32.99 / 30 days", "$199.00 per year", "$3.90 per issue"
    re.compile(r"^\$\d+(\.\d+)?\s*(/|per)\s*\w+.*$", re.I),
    # "from$1.95", "to$39.95"
    re.compile(r"^(from|to)\s*\$\d+(\.\d+)?\s*$", re.I),
    # DOI orphelin : "doi: https://doi.org/..." ou "doi: 10.1038/..."
    re.compile(r"^doi\s*:\s*\S+.*$", re.I),
    # Citation Nature : "Nature 652, 838 (2026)"
    re.compile(r"^Nature\s+\d+,\s*\d+.*$"),
    # Bullet seul : "•"
    re.compile(r"^[•·▪\-—–]\s*$"),
    # Copyright : "© 2026 ..." "© Nom ..."
    re.compile(r"^©\s+.{0,80}$"),
    # Descripteur de fréquence newsletter :
    #   "Chaque jour à 13h, l'essentiel de l'actualité tech."
    #   "Chaque semaine, le meilleur de..."
    #   "Chaque matin, les clés pour décoder..."
    re.compile(
        r"^Chaque\s+(jour|matin|soir|semaine|mois|"
        r"lundi|mardi|mercredi|jeudi|vendredi|samedi|dimanche)"
        r"[,\s].{0,250}$",
        re.I,
    ),
]


def _is_noise_text(text: str) -> bool:
    """Retourne True si le paragraphe est un bruit qu'il faut supprimer."""
    t = (text or "").strip()
    if not t:
        return True
    low = t.lower()
    # Comparaison exacte + variante sans ponctuation de fin (…, ..., →, :)
    low_trimmed = low.rstrip(" .…→›»:;-—–")
    if low in NOISE_EXACT or low_trimmed in NOISE_EXACT:
        return True
    # Préfixes : seulement pour les paragraphes courts (sinon on risque de
    # supprimer un paragraphe substantif qui commence par "Sign up to …")
    if len(t) <= 200 and any(low.startswith(p) for p in NOISE_PREFIXES):
        return True
    for rx in NOISE_RE:
        if rx.match(t):
            return True
    return False


# Labels "de coupure" : dès qu'un paragraphe/heading se résume à l'un de ces
# libellés, on considère que tout ce qui suit est hors-contenu (liste
# d'articles connexes, tags, partage social, « À regarder »…) et on le
# supprime avec le label.
CUTOFF_LABELS = frozenset(s.lower().rstrip(" .:?") for s in [
    "topics", "tags", "related", "related articles", "related stories",
    "sur le même sujet", "sujets liés",
    "à lire aussi", "à lire également", "à lire",
    "voir aussi", "voir également",
    "à regarder", "à écouter", "à voir",
    "plus sur ce sujet", "plus d'articles", "plus de contenu",
    "recommandé", "recommended", "recommended reading",
    "more from", "more stories", "you may like", "you might like",
    "share", "share this", "share this article", "share this story",
    "partager", "partager cet article", "partager sur",
    "further reading", "pour aller plus loin",
    "mots-clés", "keywords",
    # --- ajouts v2 ---
    # Nature : paywall et CTA d'abonnement
    "access options", "subscribe to nature",
    "enjoying our latest content",
    "log in or create an account to continue",
    # Nature : liste de références en fin d'article
    "references", "bibliographie", "références",
    # France Info : section « Participer au live »
    "participer au live", "participez au live",
    # BFM : blocs podcast répétés
    "autres épisodes", "autres episodes",
    "sur le même thème", "d'autres émissions",
    # Commentaires
    "commentaires", "comments", "leave a comment",
    # arXiv : navigation en fin d'abstract
    "bibliographic and citation tools",
    "code, data and media associated with this article",
    "recommenders and search tools",
    "arxivlabs",
    "demos",
    # NB : on N'AJOUTE PAS "newsletter" ici — la Tribune et d'autres placent
    # des encarts <p>Newsletter</p> EN MILIEU d'article ; cut-off = faux
    # positif. Le bloc est traité par strip_newsletter_block().
])


def _is_cutoff_label(text: str) -> bool:
    """
    Reconnaît un label de coupure : libellé orphelin (type « Topics: »,
    « À regarder », « Access options », « Participer au live »…) après lequel
    tout ce qui suit est hors-contenu.
    On accepte jusqu'à 120 caractères pour attraper les CTAs multi-lignes
    type « Enjoying our latest content? Log in or create an account ».
    """
    t = (text or "").strip()
    if not t or len(t) > 120:
        return False
    # Normalise : trim ponctuation de fin, collapse whitespace
    low = re.sub(r"\s+", " ", t.lower()).rstrip(" .:?!—–-")
    if low in CUTOFF_LABELS:
        return True
    # Tolère les variantes " Topics : " ou "À lire aussi :" ou labels CTAs
    # multi-phrases type "Enjoying our latest content? Log in..."
    for lbl in CUTOFF_LABELS:
        if (low == lbl
                or low.startswith(lbl + " ")
                or low.startswith(lbl + ":")
                or low.startswith(lbl + "?")
                or low.startswith(lbl + ",")):
            return True
    return False


# ---------- FILTRES DE TITRE (hors-actualité) ----------
#
# Certains flux (Futura Sciences, Sciences et Avenir, etc.) incluent dans leur
# RSS des articles purement commerciaux : tests produits, bons plans, promos
# reconditionnées, VPN, eSIM... Ce n'est pas de l'information, on les exclut
# dès le fetch. Liste ciblée sur les patterns observés.

# Motifs commerciaux — uniquement des signaux SANS AMBIGUÏTÉ. Un prix seul
# ("Amazon investit 5 milliards $") est une info économique, pas une promo :
# on ne filtre PAS là-dessus. On ne déclenche que sur des expressions qui
# trahissent un article de shopping côté consommateur (remises, bons plans,
# tests produits grand public).
_COMMERCIAL_RE = re.compile(
    r"("
    # Promo / bon plan / soldes — termes sans ambiguïté
    r"\bbons?\s+plans?\b"
    r"|\ben\s+promo\b"
    r"|\bsoldes?\b"
    r"|\btombe?\s+à\s+pic\b"
    r"|\bprix\s+(mini|cassé|cassée|imbattable|dégringol\w*)\b"
    r"|\bvoit\s+son\s+prix\s+dégringol\w*"
    r"|\ble\s+prix\s+dégringol\w*"
    r"|\bbonne?\s+affaire\b"
    r"|\boffre\s+(spéciale|flash|limitée|du\s+jour)\b"
    r"|\bcode\s+promo\b"
    r"|\bdeal\s+du\s+jour\b"
    r"|\bà\s+prix\s+mini\b"
    # "profite d'une remise/offre/promo" — contexte marchand non ambigu
    r"|\bprofite\s+d['e]une?\s+(remise|offre|promo|réduction)\b"
    r"|\bremise\s+(intéressante|exceptionnelle|folle|géniale|incroyable)\b"
    # "à moins de 140 €", "sous les 700 €" — combinaisons prix + contexte conso
    r"|\bà\s+moins\s+de\s+\d"
    r"|\bsous\s+les?\s+\d+\s*[€$£]"
    r"|\bpasse\s+sous\s+(les|la\s+barre)\b"
    # "€/mois" — abonnements conso (VPN, eSIM)
    r"|[€$£]\s*/\s*mois\b"
    # Reconditionné
    r"|\breconditionné[es]?\b"
    # VPN/eSIM grand public
    r"|\bvpn\s+(illimité|pas\s+cher|à\s+prix)"
    r"|\besim\s+illimité|\be-sim\s+illimité"
    r"|\b(surfshark|nordvpn|expressvpn|holafly|cyberghost)\b"
    # Patterns typiques de revue produit
    r"|^stop\s+à\s+la\s+corvée\b"
    r"|\bnotre\s+sélection\s+des\s+meilleurs?\b"
    r"|\bmeilleurs?\s+(modèles|choix)\s+en\s+\d{4}\b"
    # --- EN : affiliation Wired / CNET / The Verge / etc. ---
    r"|\bpromo\s+codes?\b"
    r"|\bdiscount\s+codes?\b"
    r"|\bcoupon\s+codes?\b"
    r"|\bgift\s+cards?\b"
    r"|\d+\s*%\s+off\b"
    r"|\bsave\s+up\s+to\s+\d+\s*%"
    r"|\bdeals?\s+(of\s+the\s+)?(day|week|month|year)\b"
    r"|\bbest\s+(deals?|discounts?|bargains?)\b"
    r"|\bmemorial\s+day\s+sale\b"
    r"|\bblack\s+friday\s+(deals?|sale)\b"
    r"|\bcyber\s+monday\s+(deals?|sale)\b"
    r"|\bprime\s+day\s+(deals?|sale)\b"
    r")",
    re.IGNORECASE,
)

# Marques produits qui, combinées à une génération récente + prix, signalent
# du shopping. On reste conservateur : un "iPhone 15 Pro annoncé" est de l'actu,
# mais "iPhone 15 Pro à 999 €" est clairement une promo.
_PRODUCT_PRICE_RE = re.compile(
    r"\b("
    r"samsung\s+galaxy\s+[sazf]\d|galaxy\s+s\d+"
    r"|iphone\s+\d+(\s+(pro|max|plus|mini))?"
    r"|airpods|apple\s+watch\s+(series|ultra|se)"
    r"|ipad\s+(pro|air|mini)"
    r"|macbook\s+(pro|air)"
    r"|garmin\s+(fenix|forerunner|venu|epix|instinct)"
    r"|fitbit"
    r"|black\s*\+\s*decker|karcher|dyson|shark\s+robot"
    r"|playstation\s+\d|ps\d|xbox\s+(series|one)|nintendo\s+switch"
    r"|jbl\s+(charge|flip|clip|xtreme)|bose\s+quietcomfort|sony\s+wh-\d"
    r"|roborock|ecovacs|irobot"
    r"|xiaomi\s+(redmi|mi)|redmi\s+note"
    r"|philips\s+hue"
    r")\b",
    re.IGNORECASE,
)
_PRICE_EUR_RE = re.compile(r"\d+[\s\u00a0]*[€$£]|[€$£]\s*\d+")


def is_commercial_title(title: str) -> bool:
    """
    Retourne True si le titre ressemble à un article promo/test produit/bon
    plan. On reste conservateur : dans le doute on laisse passer (mieux vaut
    un article pub dans le fil qu'un article d'actu éco filtré à tort).
    """
    if not title:
        return False
    t = title.strip()
    if len(t) > 250:
        t = t[:250]
    # Signal 1 : formulations sans ambiguïté (bons plans, tombe à pic, etc.)
    if _COMMERCIAL_RE.search(t):
        return True
    # Signal 2 : marque produit consommation + prix dans le même titre
    if _PRODUCT_PRICE_RE.search(t) and _PRICE_EUR_RE.search(t):
        return True
    return False


# Motifs live-blog — titres à exclure entièrement.
# Deux classes de motifs :
#  - ancrés en début de titre (typiquement FR : "EN DIRECT - ...")
#  - reconnus partout dans le titre (typiquement NYT : "... Live Updates: ...")
_LIVE_BLOG_ANCHORED_RE = re.compile(
    r"^("
    r"en\s+direct\b"
    r"|direct\s*[:\-–—]"
    r"|[•·▪]\s*direct\b"
    r"|liveblog\b"
    r"|suivez\s+(en\s+direct|notre\s+direct)\b"
    r"|minute\s+par\s+minute\b"
    r")",
    re.IGNORECASE,
)
_LIVE_BLOG_ANYWHERE_RE = re.compile(
    r"\b(live\s+(updates?|blog|coverage)|live[-\s]ticker)\b",
    re.IGNORECASE,
)


def is_live_blog_title(title: str) -> bool:
    """
    Détecte les titres de live-blogs / directs : un titre qui est constamment
    réécrit au fil de la journée, avec un contenu qui déborde de scores,
    timestamps et widgets. On les exclut du fil.
    """
    if not title:
        return False
    t = title.strip()
    if _LIVE_BLOG_ANCHORED_RE.search(t):
        return True
    if _LIVE_BLOG_ANYWHERE_RE.search(t):
        return True
    return False


def _norm_title(s: str) -> str:
    """Normalise un titre pour comparaison (case-insensitive, ponctuation triviale)."""
    s = re.sub(r"\s+", " ", (s or "").lower().strip())
    # Strip ponctuation et guillemets en début/fin
    return s.strip(" .…—–-:?!«»\"'‹›")


def sanitize_article_content(html: str, title: str = "") -> str:
    """
    Nettoie post-extraction : retire les paragraphes bruit (pubs, newsletters,
    timestamps audio, labels orphelins), la duplication du titre (y compris en
    texte libre hors-balise au début), les blocs de paywall (Nature), les CTAs
    de fin (Guardian "Continue reading...", NYT "Supported by", etc.).

    Ne touche pas au corps substantiel de l'article. Idempotent.
    """
    if not html:
        return ""

    from bs4 import NavigableString
    import warnings
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        soup = BeautifulSoup(html, "html.parser")

    # -1) Blocs newsletter embarqués en milieu d'article.
    #     La Tribune (et similaires) insèrent un triptyque :
    #        <p>Newsletter</p>
    #        <h3>Tech & IA</h3>        (topic court)
    #        <p>Chaque jour à 13h, ...</p>
    #     On repère le label « Newsletter » et on décompose jusqu'à 3
    #     siblings courts/descripteurs qui le suivent.
    for root in [soup, soup.find("body"), soup.find("article")]:
        if root is None:
            continue
        tags_at_root = [c for c in root.children if getattr(c, "name", None)]
        i = 0
        while i < len(tags_at_root):
            el = tags_at_root[i]
            txt = el.get_text(" ", strip=True)
            if el.name in ("p", "h2", "h3", "h4") and txt.lower().strip(" .:?!") == "newsletter":
                # Consomme jusqu'à 3 siblings qui ressemblent à un descriptif
                victims = [el]
                for j in range(i + 1, min(i + 4, len(tags_at_root))):
                    nxt = tags_at_root[j]
                    nxt_txt = nxt.get_text(" ", strip=True)
                    # heading court (topic) OU phrase de fréquence OU CTA
                    if (
                        nxt.name in ("h1", "h2", "h3", "h4", "h5", "h6")
                        and len(nxt_txt) <= 60
                    ) or (
                        nxt.name == "p"
                        and (_is_noise_text(nxt_txt) or len(nxt_txt) <= 180)
                    ):
                        victims.append(nxt)
                    else:
                        break
                for v in victims:
                    v.decompose()
                # Rafraîchit la liste puisqu'on a muté l'arbre
                tags_at_root = [c for c in root.children if getattr(c, "name", None)]
                continue
            i += 1

    # 0) Coupure nette : dès qu'on trouve un label type « À regarder »,
    #    « Topics: », « Access options », « Participer au live », on supprime
    #    ce label ET tous les éléments qui le suivent (listes d'articles
    #    connexes, tags, paywall, partage social…).
    #    On scanne au premier niveau de chaque conteneur racine pour éviter
    #    de couper du contenu imbriqué (ex : un H3 dans un blockquote).
    #    Le scan inclut aussi les NavigableStrings (arXiv place ses labels de
    #    fin « Bibliographic and Citation Tools », « Demos »… en texte libre).
    for root in [soup, soup.find("body"), soup.find("article")]:
        if root is None:
            continue
        for child in list(root.children):
            name = getattr(child, "name", None)
            if name in ("p", "h1", "h2", "h3", "h4", "h5", "h6"):
                text = child.get_text(" ", strip=True)
            elif isinstance(child, NavigableString):
                text = str(child).strip()
            else:
                continue
            if text and _is_cutoff_label(text):
                # Décompose/extract TOUS les siblings qui suivent, y compris
                # les NavigableStrings (pas seulement les tags).
                for sibling in list(child.next_siblings):
                    if isinstance(sibling, NavigableString):
                        sibling.extract()
                    else:
                        sibling.decompose()
                if isinstance(child, NavigableString):
                    child.extract()
                else:
                    child.decompose()
                break

    # 1) Liens-ancres dont le texte est purement un CTA de pub/navigation
    for a in list(soup.find_all("a")):
        inner = a.get_text(" ", strip=True)
        if _is_noise_text(inner):
            a.decompose()

    # 2) Paragraphes/headings/items contenant uniquement du bruit, ou une
    #    duplication du titre (avec tolérance ponctuation).
    title_norm = _norm_title(title)
    for tag in list(soup.find_all(
        ["p", "h1", "h2", "h3", "h4", "h5", "h6", "li", "figcaption", "blockquote"]
    )):
        text = tag.get_text(" ", strip=True)
        if _is_noise_text(text):
            tag.decompose()
            continue
        # Titre dupliqué (tolérance ponctuation + préfixes/suffixes courts
        # type "• Direct <titre>" ou "INFO FRANCETV. <titre>")
        if title_norm and len(text) <= max(len(title) + 60, 200):
            text_norm = _norm_title(text)
            if text_norm and (
                text_norm == title_norm
                or (len(text_norm) <= len(title_norm) * 1.4 and title_norm in text_norm)
            ):
                tag.decompose()
                continue

    # 3) Paragraphes / listes vides (ou juste <br>, espaces insécables, etc.)
    #    On fait ce nettoyage AVANT de scanner le texte libre en tête pour
    #    éviter qu'un <ul></ul> résiduel ne nous bloque.
    for tag in list(soup.find_all(["p", "h1", "h2", "h3", "h4", "h5", "h6", "li"])):
        if not tag.get_text(strip=True) and not tag.find("img"):
            tag.decompose()
    for tag in list(soup.find_all(["ul", "ol"])):
        # Liste vide après décomposition des items
        if not tag.find(["li"]) and not tag.get_text(strip=True):
            tag.decompose()

    # 3bis) Texte libre (NavigableString) en tête du document dupliquant le
    #       titre. Trafilatura laisse parfois le headline comme simple texte
    #       avant le premier <p>. On scanne les racines au premier niveau et
    #       on strippe tout texte libre en début qui :
    #       - est vide/whitespace,
    #       - OU contient le titre (avec tolérance),
    #       jusqu'à rencontrer le premier contenu réel.
    if title_norm:
        for root in [soup, soup.find("body"), soup.find("article")]:
            if root is None:
                continue
            for child in list(root.children):
                if isinstance(child, NavigableString):
                    raw = str(child)
                    txt = raw.strip()
                    if not txt:
                        # whitespace pur : on retire et on continue à scanner
                        child.extract()
                        continue
                    txt_norm = _norm_title(txt)
                    # Doublon du titre en texte libre (éventuellement préfixé
                    # par "• Direct", "INFO FRANCETV.", etc.) — texte court.
                    if len(txt) <= 400 and (
                        txt_norm == title_norm
                        or title_norm in txt_norm
                        or (len(txt_norm) >= 20 and txt_norm in title_norm)
                    ):
                        child.extract()
                        continue
                    # Texte libre non-trivial qui n'est pas un doublon → stop
                    break
                else:
                    # Premier élément (tag) rencontré → fin du scan racine
                    break

    # 4) Strip en fin : tant que le dernier élément est un label orphelin
    #    (style "Topics:" sans liste suivante), on l'enlève.
    body = soup
    while True:
        tail = None
        for child in reversed(list(body.children)):
            name = getattr(child, "name", None)
            if name:
                tail = child
                break
        if tail is None:
            break
        text = tail.get_text(" ", strip=True)
        if _is_noise_text(text) or not text:
            tail.decompose()
            continue
        break

    out = str(soup)
    out = re.sub(r"\n{3,}", "\n\n", out)
    return out.strip()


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


def extract_content(entry: Any, title: str = "") -> tuple[str, bool]:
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
    cleaned = sanitize_article_content(cleaned, title=title)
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


def scrape_full_content(url: str, title: str = "") -> tuple[str, int]:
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
    cleaned = sanitize_article_content(cleaned, title=title)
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
        future_to_article = {
            pool.submit(scrape_full_content, a.url, a.title): a for a in to_scrape
        }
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

    n_skipped_commercial = 0
    n_skipped_live = 0

    for entry in entries:
        url = entry.get("link") or entry.get("id") or ""
        if not url:
            continue
        title = (entry.get("title") or "").strip()
        if not title:
            continue

        # Filtres de titre : on ne veut pas de pub ni de live-blog dans le fil.
        if is_commercial_title(title):
            n_skipped_commercial += 1
            continue
        if is_live_blog_title(title):
            n_skipped_live += 1
            continue

        content_html, has_full = extract_content(entry, title=title)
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

    skipped_note = ""
    if n_skipped_commercial or n_skipped_live:
        skipped_note = " (skip %d pub, %d direct)" % (
            n_skipped_commercial, n_skipped_live,
        )
    log.info("  → %d articles extraits%s", len(articles), skipped_note)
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


def resanitize_existing_articles(conn: sqlite3.Connection) -> int:
    """
    Passe de re-nettoyage sur les articles déjà en DB.
    Les articles avec has_full_content=1 ne sont PAS re-scrapés (pour éviter
    de re-frapper les serveurs), donc leur contenu n'est jamais mis à jour
    spontanément. Cette passe applique `sanitize_article_content` rétroactivement
    pour que les articles existants bénéficient des améliorations du pipeline.

    Idempotent : les articles déjà propres ne sont pas re-écrits.
    """
    cur = conn.cursor()
    cur.execute("SELECT uid, title, content FROM articles")
    rows = cur.fetchall()
    updated = 0
    for uid, title, content in rows:
        if not content:
            continue
        # Cas des articles stockés avec du HTML échappé en entités
        # (Science & Vie, Futura Sciences). clean_html() les normalise en
        # HTML réel avant de ré-appliquer le sanitize.
        source_content = content
        head = content[:2000].lower()
        needs_unescape = sum(head.count(tok) for tok in (
            "&lt;p", "&lt;h", "&lt;a ", "&lt;a&gt;", "&lt;div", "&lt;span",
            "&lt;br", "&lt;img", "&lt;ul", "&lt;ol", "&lt;li", "&lt;strong",
            "&lt;em", "&lt;b&gt;", "&lt;i&gt;",
        )) >= 2
        if needs_unescape:
            source_content = clean_html(content)
        cleaned = sanitize_article_content(source_content, title or "")
        if cleaned == content:
            continue
        new_summary = html_to_text(cleaned, max_len=300)
        cur.execute(
            "UPDATE articles SET content = ?, summary = ? WHERE uid = ?",
            (cleaned, new_summary, uid),
        )
        updated += 1
    conn.commit()
    return updated


def purge_filtered_articles(conn: sqlite3.Connection) -> tuple[int, int]:
    """
    Supprime rétroactivement les articles déjà en base qui correspondent
    aux filtres (publicité/shopping, live-blogs). Utile après un changement
    des règles de filtrage : on ne peut pas attendre la purge de rétention
    pour nettoyer un article qu'on ne veut plus voir.

    Retourne (n_commercial, n_live).
    """
    cur = conn.cursor()
    cur.execute("SELECT uid, title FROM articles")
    rows = cur.fetchall()
    commercial_uids: list[str] = []
    live_uids: list[str] = []
    for uid, title in rows:
        if is_commercial_title(title or ""):
            commercial_uids.append(uid)
        elif is_live_blog_title(title or ""):
            live_uids.append(uid)
    if commercial_uids:
        cur.executemany(
            "DELETE FROM articles WHERE uid = ?",
            [(u,) for u in commercial_uids],
        )
    if live_uids:
        cur.executemany(
            "DELETE FROM articles WHERE uid = ?",
            [(u,) for u in live_uids],
        )
    conn.commit()
    return len(commercial_uids), len(live_uids)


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
    # Supprime les articles déjà en base qui tombent sous les règles courantes
    # de filtrage (publicité, live-blogs). Permet d'appliquer rétroactivement
    # les nouveaux filtres sans attendre la purge de rétention.
    n_pub, n_live = purge_filtered_articles(conn)
    if n_pub or n_live:
        log.info("Purge filtres : %d article(s) pub + %d direct supprimés", n_pub, n_live)
    # Applique les règles de nettoyage courantes aux articles historiques
    # (les articles has_full_content=1 ne sont pas re-scrapés, donc sans cette
    #  passe ils gardent le bruit des anciennes versions du pipeline).
    n_resan = resanitize_existing_articles(conn)
    if n_resan:
        log.info("Re-sanitization : %d article(s) nettoyé(s) rétroactivement", n_resan)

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

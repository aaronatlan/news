#!/usr/bin/env python3
"""
cleanup.py — Purge autonome des articles > 7 jours.

Exécutable manuellement ou en cron séparé si besoin.
Note : fetch_articles.py purge déjà automatiquement à chaque run,
donc ce script est surtout utile pour des opérations de maintenance.

Usage :
    python cleanup.py              # purge > 7 jours (défaut)
    python cleanup.py --days 3     # purge > 3 jours
    python cleanup.py --all        # supprime TOUS les articles (reset)
"""

from __future__ import annotations

import argparse
import logging
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
DB_FILE = BASE_DIR / "articles.db"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("cleanup")


def purge(days: int | None, wipe_all: bool = False) -> int:
    if not DB_FILE.exists():
        log.warning("Base %s introuvable — rien à purger.", DB_FILE)
        return 0

    conn = sqlite3.connect(DB_FILE)
    cur = conn.cursor()

    if wipe_all:
        cur.execute("DELETE FROM articles")
        deleted = cur.rowcount
        log.info("Tous les articles supprimés : %d", deleted)
    else:
        assert days is not None
        cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
        cur.execute("DELETE FROM articles WHERE published_at < ?", (cutoff,))
        deleted = cur.rowcount
        log.info("Purge > %d jours : %d articles supprimés", days, deleted)

    conn.commit()
    conn.execute("VACUUM")
    conn.close()
    return deleted


def main() -> int:
    parser = argparse.ArgumentParser(description="Purge des articles anciens.")
    parser.add_argument("--days", type=int, default=7,
                        help="Supprime les articles > N jours (défaut: 7)")
    parser.add_argument("--all", action="store_true",
                        help="Supprime TOUS les articles (reset complet)")
    args = parser.parse_args()

    purge(days=args.days, wipe_all=args.all)
    return 0


if __name__ == "__main__":
    sys.exit(main())

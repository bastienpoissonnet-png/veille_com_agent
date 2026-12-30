"""Couche SQLite persistante pour veille_com_agent.

Stocke :
- Les sources de veille (RSS, Google Trends FR, Reddit RSS) activables/désactivables.
- Les digests envoyés et chaque pépite (`sent_items`) pour la déduplication anti-répétition.
- Les feedbacks 👍 / 👎 de Fanny pour affiner le filtrage Gemini.
- Les paramètres runtime (`auto_digest_enabled`, `profile_notes`, `last_auto_digest_date`, etc.).
"""

from __future__ import annotations

import hashlib
import os
import re
import sqlite3
import threading
import unicodedata
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

VALID_SOURCE_CATEGORIES: Tuple[str, ...] = (
    "plateformes",
    "rh_cadres",
    "formats_web",
    "trends_fr",
)

VALID_SOURCE_TYPES: Tuple[str, ...] = (
    "rss",
    "google_trends",
    "reddit_rss",
)

VALID_ITEM_CATEGORIES: Tuple[str, ...] = (
    "plateforme",
    "newsjacking",
    "format",
)

TRACKING_QUERY_PARAMS = {
    "fbclid",
    "gclid",
    "gbraid",
    "wbraid",
    "mc_cid",
    "mc_eid",
    "ocid",
    "ref",
    "ref_src",
    "s",
    "smid",
    "source",
    "spm",
    "taid",
}

STOPWORDS_FR_EN = {
    "le", "la", "les", "un", "une", "des", "du", "de", "d", "l", "et", "ou", "en",
    "pour", "sur", "par", "dans", "avec", "sans", "plus", "moins", "ce", "ces",
    "cette", "cet", "son", "sa", "ses", "leur", "leurs", "est", "sont", "qui",
    "que", "quoi", "comment", "pourquoi", "aux", "au", "ne", "pas", "vers",
    "the", "a", "an", "and", "or", "for", "on", "in", "to", "of", "with", "how",
    "what", "why", "is", "are", "from", "by", "as", "at", "new",
}

DEFAULT_SOURCES: List[Tuple[str, str, str, str]] = [
    # --- Plateformes & Com ---
    (
        "Blog du Modérateur (Social)",
        "https://www.blogdumoderateur.com/social/feed/",
        "plateformes",
        "rss",
    ),
    (
        "Siècle Digital",
        "https://siecledigital.fr/feed/",
        "plateformes",
        "rss",
    ),
    (
        "La Réclame",
        "https://lareclame.fr/feed",
        "plateformes",
        "rss",
    ),
    (
        "L'ADN",
        "https://www.ladn.eu/feed/",
        "plateformes",
        "rss",
    ),
    (
        "Social Media Today",
        "https://www.socialmediatoday.com/feeds/news/",
        "plateformes",
        "rss",
    ),
    (
        "Social Media Examiner",
        "https://www.socialmediaexaminer.com/feed/",
        "plateformes",
        "rss",
    ),
    # --- RH, Cadres & Newsjacking ---
    (
        "Parlons RH",
        "https://www.parlonsrh.com/feed/",
        "rh_cadres",
        "rss",
    ),
    (
        "Maddyness",
        "https://www.maddyness.com/feed/",
        "rh_cadres",
        "rss",
    ),
    (
        "Google News — Recrutement & Cadres FR",
        "https://news.google.com/rss/search?q=recrutement+cadres+OR+%22marque+employeur%22+OR+%22salaires+cadres%22&hl=fr&gl=FR&ceid=FR:fr",
        "rh_cadres",
        "rss",
    ),
    (
        "Google News — Réseaux Sociaux B2B FR",
        "https://news.google.com/rss/search?q=(LinkedIn+OR+Instagram+OR+TikTok)+(algorithme+OR+tendance+OR+communication+OR+recrutement)&hl=fr&gl=FR&ceid=FR:fr",
        "rh_cadres",
        "rss",
    ),
    # --- Trends France ---
    (
        "Google Trends France",
        "https://trends.google.com/trending/rss?geo=FR",
        "trends_fr",
        "google_trends",
    ),
    # --- Formats & signaux web ---
    (
        "Dans Ta Pub",
        "https://www.danstapub.com/feed/",
        "formats_web",
        "rss",
    ),
    (
        "Buffer Resources",
        "https://buffer.com/resources/rss/",
        "formats_web",
        "rss",
    ),
    (
        "Sprout Social Insights",
        "https://sproutsocial.com/insights/feed/",
        "formats_web",
        "rss",
    ),
    (
        "Google News — Formats Reels, TikTok & Vidéo Courte FR",
        "https://news.google.com/rss/search?q=(%22Instagram+Reels%22+OR+TikTok+OR+%22vid%C3%A9o+courte%22)+(marque+OR+tendance+OR+format+OR+cr%C3%A9ateur)&hl=fr&gl=FR&ceid=FR:fr",
        "formats_web",
        "rss",
    ),
]

LEGACY_BROKEN_SOURCE_URLS: Tuple[str, ...] = (
    "https://www.blogdumoderateur.com/web/reseaux-sociaux/feed/",
    "https://later.com/blog/rss/",
    "https://blog.swello.com/feed/",
    "https://www.reddit.com/r/SocialMediaMarketing/hot/.rss?limit=15",
    "https://www.reddit.com/r/marketing/hot/.rss?limit=15",
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def canonicalize_url(url: str) -> str:
    """Normalise une URL pour la déduplication (supprime UTM, ancres, slash final)."""
    raw = (url or "").strip()
    if not raw:
        return ""
    parsed = urlparse(raw)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        return raw

    scheme = parsed.scheme.lower()
    netloc = parsed.netloc.lower()
    if netloc.startswith("www."):
        # On garde une canonisation stable sans casser la résolution HTTP (utilisée pour le hash uniquement)
        netloc = netloc[4:]

    path = re.sub(r"/{2,}", "/", parsed.path or "")
    if path != "/":
        path = path.rstrip("/")

    filtered_query = [
        (k, v)
        for k, v in parse_qsl(parsed.query, keep_blank_values=False)
        if not k.lower().startswith("utm_") and k.lower() not in TRACKING_QUERY_PARAMS
    ]
    filtered_query.sort()
    query = urlencode(filtered_query)

    return urlunparse((scheme, netloc, path, "", query, ""))


def hash_url(url: str) -> str:
    """Retourne le hash SHA-256 d'une URL canonisée."""
    canon = canonicalize_url(url)
    return hashlib.sha256(canon.encode("utf-8")).hexdigest()


def normalize_title(title: str) -> str:
    """Normalise un titre en minuscules ASCII sans ponctuation."""
    raw = (title or "").strip().lower()
    if not raw:
        return ""
    folded = unicodedata.normalize("NFKD", raw)
    ascii_only = "".join(ch for ch in folded if not unicodedata.combining(ch))
    cleaned = re.sub(r"[^a-z0-9]+", " ", ascii_only)
    return re.sub(r"\s+", " ", cleaned).strip()


def _significant_tokens(title_norm: str) -> set[str]:
    return {
        tok
        for tok in title_norm.split()
        if len(tok) >= 3 and tok not in STOPWORDS_FR_EN
    }


def _validate_http_url(url: str) -> str:
    cleaned = (url or "").strip()
    parsed = urlparse(cleaned)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        raise ValueError("L'URL doit commencer par http:// ou https:// et inclure un nom de domaine valide.")
    return cleaned


class VeilleDB:
    """Gestionnaire SQLite thread-safe pour la veille com & réseaux sociaux."""

    def __init__(self, db_path: Optional[str] = None) -> None:
        resolved = db_path or os.getenv("DB_PATH", "data/veille_com.db")
        self.db_path = Path(resolved)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._init_schema()
        self._migrate_broken_default_sources()
        self._seed_default_sources()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            conn = sqlite3.connect(str(self.db_path), timeout=15.0)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("PRAGMA journal_mode = WAL")
            try:
                yield conn
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS sources (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    url TEXT NOT NULL UNIQUE,
                    category TEXT NOT NULL,
                    source_type TEXT NOT NULL DEFAULT 'rss',
                    enabled INTEGER NOT NULL DEFAULT 1,
                    last_fetched_at TEXT DEFAULT '',
                    last_error TEXT DEFAULT '',
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS digests (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    channel_id TEXT NOT NULL,
                    digest_type TEXT NOT NULL,
                    topic TEXT DEFAULT '',
                    headline TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS sent_items (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    digest_id INTEGER NOT NULL,
                    channel_id TEXT NOT NULL,
                    title TEXT NOT NULL,
                    url TEXT NOT NULL,
                    url_hash TEXT NOT NULL,
                    title_norm TEXT NOT NULL,
                    source_name TEXT NOT NULL,
                    category TEXT NOT NULL,
                    platforms TEXT DEFAULT '',
                    summary TEXT DEFAULT '',
                    angle_recrutement TEXT DEFAULT '',
                    target_audience TEXT DEFAULT '',
                    sent_at TEXT NOT NULL,
                    FOREIGN KEY (digest_id) REFERENCES digests(id) ON DELETE CASCADE
                );

                CREATE INDEX IF NOT EXISTS idx_sent_items_url_hash
                    ON sent_items(url_hash);
                CREATE INDEX IF NOT EXISTS idx_sent_items_title_norm
                    ON sent_items(title_norm);
                CREATE INDEX IF NOT EXISTS idx_sent_items_sent_at
                    ON sent_items(sent_at);

                CREATE TABLE IF NOT EXISTS feedback (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    item_id INTEGER NOT NULL,
                    user_id TEXT NOT NULL,
                    vote TEXT NOT NULL CHECK(vote IN ('up', 'down')),
                    created_at TEXT NOT NULL,
                    UNIQUE(item_id, user_id),
                    FOREIGN KEY (item_id) REFERENCES sent_items(id) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                """
            )

    def _migrate_broken_default_sources(self) -> None:
        """Supprime une seule fois les 5 anciens flux cassés et corrige La Réclame."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT value FROM settings WHERE key = 'sources_migration_v2_done'"
            ).fetchone()
            if row and row["value"] == "true":
                return

            placeholders = ",".join("?" for _ in LEGACY_BROKEN_SOURCE_URLS)
            conn.execute(
                f"DELETE FROM sources WHERE url IN ({placeholders})",
                LEGACY_BROKEN_SOURCE_URLS,
            )

            # Met à jour La Réclame /rss -> /feed sans conflit si /feed existe déjà
            existing_feed = conn.execute(
                "SELECT id FROM sources WHERE url = 'https://lareclame.fr/feed'"
            ).fetchone()
            if existing_feed:
                conn.execute("DELETE FROM sources WHERE url = 'https://lareclame.fr/rss'")
            else:
                conn.execute(
                    "UPDATE sources SET url = 'https://lareclame.fr/feed' WHERE url = 'https://lareclame.fr/rss'"
                )

            conn.execute(
                """
                INSERT INTO settings (key, value) VALUES ('sources_migration_v2_done', 'true')
                ON CONFLICT(key) DO UPDATE SET value = 'true'
                """
            )

    def _seed_default_sources(self) -> None:
        now = _utc_now_iso()
        with self._connect() as conn:
            for name, url, category, source_type in DEFAULT_SOURCES:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO sources (name, url, category, source_type, enabled, created_at)
                    VALUES (?, ?, ?, ?, 1, ?)
                    """,
                    (name, url, category, source_type, now),
                )
            conn.execute(
                "INSERT OR IGNORE INTO settings (key, value) VALUES ('auto_digest_enabled', 'true')"
            )

    # -----------------------------------------------------------------
    # Gestion des sources
    # -----------------------------------------------------------------

    def list_sources(self, only_enabled: bool = False) -> List[Dict[str, Any]]:
        query = "SELECT * FROM sources"
        if only_enabled:
            query += " WHERE enabled = 1"
        query += " ORDER BY category ASC, name ASC"
        with self._connect() as conn:
            rows = conn.execute(query).fetchall()
            return [dict(row) for row in rows]

    def add_source(
        self,
        name: str,
        url: str,
        category: str,
        source_type: str = "rss",
    ) -> Dict[str, Any]:
        clean_name = (name or "").strip()
        if not clean_name:
            raise ValueError("Le nom de la source ne peut pas être vide.")
        clean_url = _validate_http_url(url)
        clean_cat = (category or "").strip().lower()
        if clean_cat not in VALID_SOURCE_CATEGORIES:
            raise ValueError(
                f"Catégorie invalide ({clean_cat}). Valeurs possibles : {', '.join(VALID_SOURCE_CATEGORIES)}."
            )
        clean_type = (source_type or "rss").strip().lower()
        if clean_type not in VALID_SOURCE_TYPES:
            raise ValueError(
                f"Type de source invalide ({clean_type}). Valeurs possibles : {', '.join(VALID_SOURCE_TYPES)}."
            )

        now = _utc_now_iso()
        with self._connect() as conn:
            try:
                cur = conn.execute(
                    """
                    INSERT INTO sources (name, url, category, source_type, enabled, created_at)
                    VALUES (?, ?, ?, ?, 1, ?)
                    """,
                    (clean_name, clean_url, clean_cat, clean_type, now),
                )
            except sqlite3.IntegrityError as exc:
                raise ValueError(f"Cette URL existe déjà dans les sources : {clean_url}") from exc
            row = conn.execute("SELECT * FROM sources WHERE id = ?", (cur.lastrowid,)).fetchone()
            return dict(row)

    def find_source(self, identifier: str) -> Optional[Dict[str, Any]]:
        ident = (identifier or "").strip()
        if not ident:
            return None
        with self._connect() as conn:
            if ident.isdigit():
                row = conn.execute("SELECT * FROM sources WHERE id = ?", (int(ident),)).fetchone()
                if row:
                    return dict(row)

            # Correspondance exacte insensible à la casse
            row = conn.execute(
                "SELECT * FROM sources WHERE lower(name) = lower(?)",
                (ident,),
            ).fetchone()
            if row:
                return dict(row)

            # Correspondance partielle unique
            matches = conn.execute(
                "SELECT * FROM sources WHERE lower(name) LIKE lower(?) ORDER BY id ASC",
                (f"%{ident}%",),
            ).fetchall()
            if len(matches) == 1:
                return dict(matches[0])
            return None

    def set_source_enabled(self, identifier: str, enabled: bool) -> Optional[Dict[str, Any]]:
        src = self.find_source(identifier)
        if not src:
            return None
        with self._connect() as conn:
            conn.execute(
                "UPDATE sources SET enabled = ? WHERE id = ?",
                (1 if enabled else 0, src["id"]),
            )
            row = conn.execute("SELECT * FROM sources WHERE id = ?", (src["id"],)).fetchone()
            return dict(row) if row else None

    def remove_source(self, identifier: str) -> Optional[Dict[str, Any]]:
        src = self.find_source(identifier)
        if not src:
            return None
        with self._connect() as conn:
            conn.execute("DELETE FROM sources WHERE id = ?", (src["id"],))
        return src

    def update_source_fetch_status(self, source_id: int, error: str = "") -> None:
        now = _utc_now_iso()
        with self._connect() as conn:
            conn.execute(
                "UPDATE sources SET last_fetched_at = ?, last_error = ? WHERE id = ?",
                (now, (error or "")[:500], source_id),
            )

    # -----------------------------------------------------------------
    # Déduplication & historique des digests
    # -----------------------------------------------------------------

    def is_recently_sent(
        self,
        url: str,
        title: str,
        days: int = 30,
        channel_id: Optional[str] = None,
    ) -> bool:
        cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")
        url_h = hash_url(url) if url else ""
        t_norm = normalize_title(title)
        cand_tokens = _significant_tokens(t_norm)

        params: List[Any] = [cutoff]
        channel_clause = ""
        if channel_id is not None:
            channel_clause = " AND channel_id = ?"
            params.append(str(channel_id))

        with self._connect() as conn:
            if url_h:
                row = conn.execute(
                    f"SELECT 1 FROM sent_items WHERE sent_at >= ?{channel_clause} AND url_hash = ? LIMIT 1",
                    (*params, url_h),
                ).fetchone()
                if row:
                    return True

            if t_norm:
                row = conn.execute(
                    f"SELECT 1 FROM sent_items WHERE sent_at >= ?{channel_clause} AND title_norm = ? LIMIT 1",
                    (*params, t_norm),
                ).fetchone()
                if row:
                    return True

            if len(cand_tokens) >= 4:
                rows = conn.execute(
                    f"SELECT title_norm FROM sent_items WHERE sent_at >= ?{channel_clause}",
                    tuple(params),
                ).fetchall()
                for row in rows:
                    existing_tokens = _significant_tokens(row["title_norm"])
                    if len(existing_tokens) < 4:
                        continue
                    overlap = len(cand_tokens & existing_tokens)
                    ratio = overlap / min(len(cand_tokens), len(existing_tokens))
                    if ratio >= 0.8:
                        return True
        return False

    def get_recent_sent_titles(
        self,
        days: int = 30,
        limit: int = 40,
        channel_id: Optional[str] = None,
    ) -> List[str]:
        cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")
        params: List[Any] = [cutoff]
        channel_clause = ""
        if channel_id is not None:
            channel_clause = " AND channel_id = ?"
            params.append(str(channel_id))
        params.append(limit)

        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT title FROM sent_items
                WHERE sent_at >= ?{channel_clause}
                ORDER BY id DESC
                LIMIT ?
                """,
                tuple(params),
            ).fetchall()
            return [row["title"] for row in rows]

    def save_digest(
        self,
        channel_id: str,
        digest_type: str,
        headline: str,
        items: List[Dict[str, Any]],
        topic: str = "",
    ) -> Tuple[int, List[int]]:
        now = _utc_now_iso()
        cid = str(channel_id)
        item_ids: List[int] = []
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO digests (channel_id, digest_type, topic, headline, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (cid, digest_type, topic or "", headline or "Veille Com & Réseaux", now),
            )
            digest_id = int(cur.lastrowid)

            for item in items:
                title = (item.get("title") or "").strip()
                url = (item.get("url") or item.get("source_url") or "").strip()
                cat = (item.get("category") or "format").strip().lower()
                if cat not in VALID_ITEM_CATEGORIES:
                    cat = "format"
                platforms = item.get("platforms", "")
                if isinstance(platforms, list):
                    platforms = ", ".join(str(p) for p in platforms)
                cur_item = conn.execute(
                    """
                    INSERT INTO sent_items (
                        digest_id, channel_id, title, url, url_hash, title_norm,
                        source_name, category, platforms, summary,
                        angle_recrutement, target_audience, sent_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        digest_id,
                        cid,
                        title,
                        url,
                        hash_url(url) if url else "",
                        normalize_title(title),
                        (item.get("source_name") or "").strip(),
                        cat,
                        str(platforms).strip(),
                        (item.get("summary") or "").strip(),
                        (item.get("angle_recrutement") or "").strip(),
                        (item.get("target_audience") or "").strip(),
                        now,
                    ),
                )
                item_ids.append(int(cur_item.lastrowid))
        return digest_id, item_ids

    def get_item(self, item_id: int) -> Optional[Dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT s.*,
                    COALESCE(SUM(CASE WHEN f.vote = 'up' THEN 1 ELSE 0 END), 0) AS up_count,
                    COALESCE(SUM(CASE WHEN f.vote = 'down' THEN 1 ELSE 0 END), 0) AS down_count
                FROM sent_items s
                LEFT JOIN feedback f ON f.item_id = s.id
                WHERE s.id = ?
                GROUP BY s.id
                """,
                (item_id,),
            ).fetchone()
            return dict(row) if row else None

    def get_recent_items(
        self,
        limit: int = 10,
        channel_id: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        params: List[Any] = []
        channel_clause = ""
        if channel_id is not None:
            channel_clause = " WHERE s.channel_id = ?"
            params.append(str(channel_id))
        params.append(limit)
        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT s.*,
                    COALESCE(SUM(CASE WHEN f.vote = 'up' THEN 1 ELSE 0 END), 0) AS up_count,
                    COALESCE(SUM(CASE WHEN f.vote = 'down' THEN 1 ELSE 0 END), 0) AS down_count
                FROM sent_items s
                LEFT JOIN feedback f ON f.item_id = s.id
                {channel_clause}
                GROUP BY s.id
                ORDER BY s.id DESC
                LIMIT ?
                """,
                tuple(params),
            ).fetchall()
            return [dict(row) for row in rows]

    # -----------------------------------------------------------------
    # Feedback & préférences apprises
    # -----------------------------------------------------------------

    def record_feedback(self, item_id: int, user_id: str, vote: str) -> Dict[str, int]:
        clean_vote = (vote or "").strip().lower()
        if clean_vote not in ("up", "down"):
            raise ValueError("Vote invalide : 'up' ou 'down' attendu.")
        now = _utc_now_iso()
        with self._connect() as conn:
            exists = conn.execute("SELECT 1 FROM sent_items WHERE id = ?", (item_id,)).fetchone()
            if not exists:
                raise ValueError(f"Item introuvable : {item_id}")
            conn.execute(
                """
                INSERT INTO feedback (item_id, user_id, vote, created_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(item_id, user_id)
                DO UPDATE SET vote = excluded.vote, created_at = excluded.created_at
                """,
                (item_id, str(user_id), clean_vote, now),
            )
            return self._feedback_counts_with_conn(conn, item_id)

    def _feedback_counts_with_conn(self, conn: sqlite3.Connection, item_id: int) -> Dict[str, int]:
        row = conn.execute(
            """
            SELECT
                COALESCE(SUM(CASE WHEN vote = 'up' THEN 1 ELSE 0 END), 0) AS up_count,
                COALESCE(SUM(CASE WHEN vote = 'down' THEN 1 ELSE 0 END), 0) AS down_count
            FROM feedback
            WHERE item_id = ?
            """,
            (item_id,),
        ).fetchone()
        return {"up": int(row["up_count"]), "down": int(row["down_count"])}

    def get_feedback_counts(self, item_id: int) -> Dict[str, int]:
        with self._connect() as conn:
            return self._feedback_counts_with_conn(conn, item_id)

    def get_feedback_preferences(self, limit: int = 15) -> Dict[str, List[str]]:
        with self._connect() as conn:
            liked_rows = conn.execute(
                """
                SELECT s.title, s.category, s.platforms, COUNT(*) AS score
                FROM feedback f
                JOIN sent_items s ON s.id = f.item_id
                WHERE f.vote = 'up'
                GROUP BY s.id
                ORDER BY MAX(f.created_at) DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
            disliked_rows = conn.execute(
                """
                SELECT s.title, s.category, s.platforms, COUNT(*) AS score
                FROM feedback f
                JOIN sent_items s ON s.id = f.item_id
                WHERE f.vote = 'down'
                GROUP BY s.id
                ORDER BY MAX(f.created_at) DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()

        def _fmt(rows: List[sqlite3.Row]) -> List[str]:
            out: List[str] = []
            for r in rows:
                plat = f" [{r['platforms']}]" if r["platforms"] else ""
                out.append(f"{r['title']} ({r['category']}{plat})")
            return out

        return {"liked": _fmt(liked_rows), "disliked": _fmt(disliked_rows)}

    # -----------------------------------------------------------------
    # Paramètres globaux
    # -----------------------------------------------------------------

    def get_setting(self, key: str, default: str = "") -> str:
        with self._connect() as conn:
            row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
            return str(row["value"]) if row else default

    def set_setting(self, key: str, value: str) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO settings (key, value) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (key, str(value)),
            )

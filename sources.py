"""Collecteur léger et gratuit (0 € API) : RSS 2.0, Atom/Reddit, Google Trends FR.

Zéro scraping agressif : uniquement des flux publics structurés via `httpx` + `ElementTree`.
"""

from __future__ import annotations

import html
import logging
import re
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import Dict, List, Optional, Tuple
from urllib.parse import quote_plus, urlparse

import httpx

from database import VeilleDB, canonicalize_url

logger = logging.getLogger("veille_sources")

USER_AGENT = "VeilleComAgent/1.0 (+https://github.com/bastienpoissonnet-png/veille_com_agent)"

_TAG_RE = re.compile(r"<[^>]+>")
_SCRIPT_STYLE_RE = re.compile(r"<(script|style)\b[^>]*>.*?</\1>", re.IGNORECASE | re.DOTALL)
_WS_RE = re.compile(r"\s+")
_STRAY_AMP_RE = re.compile(r"&(?!(?:amp|lt|gt|quot|apos|#\d+|#x[0-9a-fA-F]+);)")
_TITLE_TAG_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)
_META_DESC_RE = re.compile(
    r'<meta[^>]+(?:name|property)=["\'](?:description|og:description)["\'][^>]+content=["\'](.*?)["\']',
    re.IGNORECASE | re.DOTALL,
)
_META_DESC_REV_RE = re.compile(
    r'<meta[^>]+content=["\'](.*?)["\'][^>]+(?:name|property)=["\'](?:description|og:description)["\']',
    re.IGNORECASE | re.DOTALL,
)

ATOM_NS = "http://www.w3.org/2005/Atom"
CONTENT_NS = "http://purl.org/rss/1.0/modules/content/"
DC_NS = "http://purl.org/dc/elements/1.1/"
HT_NS = "https://trends.google.com/trending/rss"


@dataclass
class RawArticle:
    title: str
    url: str
    source_name: str
    category: str
    summary: str = ""
    published_at: str = ""
    source_type: str = "rss"


@dataclass
class SourceFetchReport:
    source_id: int
    source_name: str
    ok: bool
    fetched_count: int
    fresh_count: int
    error: str = ""


@dataclass
class CollectResult:
    articles: List[RawArticle] = field(default_factory=list)
    reports: List[SourceFetchReport] = field(default_factory=list)


def strip_html(raw: str, max_len: int = 380) -> str:
    """Supprime balises HTML/scripts, décode les entités et tronque proprement."""
    if not raw:
        return ""
    cleaned = _SCRIPT_STYLE_RE.sub(" ", raw)
    cleaned = _TAG_RE.sub(" ", cleaned)
    cleaned = html.unescape(cleaned)
    cleaned = _WS_RE.sub(" ", cleaned).strip()
    if max_len > 0 and len(cleaned) > max_len:
        cut = cleaned[: max_len - 1].rsplit(" ", 1)[0]
        cleaned = (cut if cut else cleaned[: max_len - 1]) + "…"
    return cleaned


def parse_datetime(raw: str) -> Optional[datetime]:
    """Parse RFC 2822 ou ISO 8601 et normalise en UTC."""
    text = (raw or "").strip()
    if not text:
        return None
    # 1. RFC 2822 (RSS 2.0 pubDate)
    try:
        dt = parsedate_to_datetime(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except (TypeError, ValueError, IndexError):
        pass

    # 2. ISO 8601 (Atom / Reddit)
    try:
        iso = text[:-1] + "+00:00" if text.endswith("Z") else text
        dt = datetime.fromisoformat(iso)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def _child_text(elem: ET.Element, tags: Tuple[str, ...]) -> str:
    for tag in tags:
        child = elem.find(tag)
        if child is not None and child.text and child.text.strip():
            return child.text.strip()
    return ""


def _local_name(tag: str) -> str:
    if "}" in tag:
        return tag.split("}", 1)[1]
    return tag


def _find_child_by_local(elem: ET.Element, local: str) -> Optional[ET.Element]:
    for child in elem:
        if _local_name(child.tag) == local:
            return child
    return None


def _find_all_by_local(elem: ET.Element, local: str) -> List[ET.Element]:
    return [child for child in elem if _local_name(child.tag) == local]


def _extract_atom_link(entry: ET.Element) -> str:
    fallback_href = ""
    for child in entry:
        if _local_name(child.tag) != "link":
            continue
        href = (child.attrib.get("href") or "").strip()
        rel = (child.attrib.get("rel") or "alternate").strip().lower()
        if href and rel == "alternate":
            return href
        if href and not fallback_href:
            fallback_href = href
        if not href and child.text and child.text.strip():
            fallback_href = child.text.strip()
    return fallback_href


def _is_valid_http_url(url: str) -> bool:
    if not url:
        return False
    parsed = urlparse(url.strip())
    return parsed.scheme.lower() in ("http", "https") and bool(parsed.netloc)


def _parse_xml_root(xml_text: str) -> ET.Element:
    cleaned = (xml_text or "").lstrip("\ufeff \t\r\n")
    if not cleaned:
        raise ValueError("Flux XML vide.")
    try:
        return ET.fromstring(cleaned)
    except ET.ParseError:
        repaired = _STRAY_AMP_RE.sub("&amp;", cleaned)
        return ET.fromstring(repaired)


def _parse_google_trends_item(item: ET.Element, source_name: str, category: str) -> Optional[RawArticle]:
    title = strip_html(_child_text(item, ("title",)), max_len=140)
    if not title:
        return None
    pub_raw = _child_text(item, ("pubDate",))
    parsed_dt = parse_datetime(pub_raw)
    published_at = parsed_dt.isoformat(timespec="seconds") if parsed_dt else ""

    traffic_elem = _find_child_by_local(item, "approx_traffic")
    traffic = (traffic_elem.text or "").strip() if traffic_elem is not None else ""

    news_items = _find_all_by_local(item, "news_item")
    best_url = ""
    news_titles: List[str] = []
    for ni in news_items[:2]:
        ni_title_el = _find_child_by_local(ni, "news_item_title")
        ni_url_el = _find_child_by_local(ni, "news_item_url")
        if ni_title_el is not None and ni_title_el.text:
            news_titles.append(strip_html(ni_title_el.text, max_len=140))
        if not best_url and ni_url_el is not None and ni_url_el.text:
            candidate = ni_url_el.text.strip()
            if _is_valid_http_url(candidate):
                best_url = candidate

    if not best_url:
        trend_link = _child_text(item, ("link",))
        if _is_valid_http_url(trend_link):
            best_url = trend_link
    if not best_url:
        return None

    parts: List[str] = []
    if traffic:
        parts.append(f"Volume de recherche : {traffic}")
    if news_titles:
        parts.append("Articles liés : " + " | ".join(news_titles))
    summary = " — ".join(parts) if parts else "Tendance de recherche en hausse en France."

    return RawArticle(
        title=f"Tendance FR : {title}",
        url=best_url,
        source_name=source_name,
        category=category,
        summary=summary,
        published_at=published_at,
        source_type="google_trends",
    )


def parse_feed_xml(
    xml_text: str,
    source_name: str,
    category: str,
    source_type: str = "rss",
    max_items: int = 15,
) -> List[RawArticle]:
    """Parse un flux RSS 2.0, Atom (Reddit inclus) ou Google Trends RSS."""
    root = _parse_xml_root(xml_text)
    articles: List[RawArticle] = []

    # 1. RSS 2.0 (<rss><channel><item>)
    rss_items = root.findall("./channel/item")
    if not rss_items and _local_name(root.tag) == "channel":
        rss_items = root.findall("./item")

    if rss_items:
        for item in rss_items[:max_items]:
            if source_type == "google_trends":
                gt_art = _parse_google_trends_item(item, source_name, category)
                if gt_art:
                    articles.append(gt_art)
                continue

            title = strip_html(_child_text(item, ("title",)), max_len=200)
            link = _child_text(item, ("link",))
            if not title or not _is_valid_http_url(link):
                continue

            raw_summary = _child_text(
                item,
                ("description", f"{{{CONTENT_NS}}}encoded"),
            )
            pub_raw = _child_text(item, ("pubDate", f"{{{DC_NS}}}date"))
            parsed_dt = parse_datetime(pub_raw)
            articles.append(
                RawArticle(
                    title=title,
                    url=link.strip(),
                    source_name=source_name,
                    category=category,
                    summary=strip_html(raw_summary, max_len=360),
                    published_at=parsed_dt.isoformat(timespec="seconds") if parsed_dt else "",
                    source_type=source_type,
                )
            )
        return articles

    # 2. Atom (<feed><entry>, utilisé notamment par Reddit .rss)
    atom_entries = root.findall(f"./{{{ATOM_NS}}}entry")
    if not atom_entries:
        atom_entries = [el for el in root if _local_name(el.tag) == "entry"]

    for entry in atom_entries[:max_items]:
        title_el = _find_child_by_local(entry, "title")
        title = strip_html(title_el.text if title_el is not None and title_el.text else "", max_len=200)
        link = _extract_atom_link(entry)
        if not title or not _is_valid_http_url(link):
            continue

        summary_raw = ""
        for local in ("summary", "content"):
            el = _find_child_by_local(entry, local)
            if el is not None and el.text and el.text.strip():
                summary_raw = el.text
                break

        pub_raw = ""
        for local in ("published", "updated"):
            el = _find_child_by_local(entry, local)
            if el is not None and el.text and el.text.strip():
                pub_raw = el.text.strip()
                break
        parsed_dt = parse_datetime(pub_raw)

        articles.append(
            RawArticle(
                title=title,
                url=link.strip(),
                source_name=source_name,
                category=category,
                summary=strip_html(summary_raw, max_len=360),
                published_at=parsed_dt.isoformat(timespec="seconds") if parsed_dt else "",
                source_type=source_type,
            )
        )
    return articles


def _is_fresh_article(article: RawArticle, cutoff_utc: datetime) -> bool:
    if not article.published_at:
        return True
    dt = parse_datetime(article.published_at)
    if dt is None:
        return True
    return dt >= cutoff_utc


class SourceCollector:
    """Collecte en parallèle les sources activées en SQLite."""

    def __init__(self, timeout: float = 12.0, max_workers: int = 6) -> None:
        self.timeout = timeout
        self.max_workers = max_workers

    def _headers(self) -> Dict[str, str]:
        return {
            "User-Agent": USER_AGENT,
            "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml;q=0.9, */*;q=0.8",
            "Accept-Language": "fr-FR,fr;q=0.9,en;q=0.7",
        }

    def fetch_single_feed(
        self,
        url: str,
        source_name: str,
        category: str,
        source_type: str = "rss",
        max_items: int = 12,
    ) -> List[RawArticle]:
        with httpx.Client(
            timeout=self.timeout,
            follow_redirects=True,
            headers=self._headers(),
        ) as client:
            resp = client.get(url)
            resp.raise_for_status()
            return parse_feed_xml(
                resp.text,
                source_name=source_name,
                category=category,
                source_type=source_type,
                max_items=max_items,
            )

    def test_single_url(self, url: str, source_type: str = "rss") -> Tuple[bool, int, str]:
        """Teste un flux RSS/Atom avant ajout dans SQLite."""
        try:
            items = self.fetch_single_feed(
                url=url,
                source_name="Test",
                category="plateformes",
                source_type=source_type,
                max_items=5,
            )
            if not items:
                return False, 0, "Le flux répond mais ne contient aucun article exploitable."
            return True, len(items), ""
        except Exception as exc:
            return False, 0, str(exc)[:250]

    def collect_all(
        self,
        db: VeilleDB,
        channel_id: Optional[str] = None,
        max_age_days: int = 10,
        max_per_source: int = 8,
        topic: str = "",
    ) -> CollectResult:
        sources = db.list_sources(only_enabled=True)
        work_items: List[Dict] = list(sources)

        clean_topic = (topic or "").strip()
        if clean_topic:
            q = quote_plus(f"{clean_topic} (communication OR recrutement OR reseaux OR LinkedIn OR Instagram OR TikTok)")
            work_items.append(
                {
                    "id": -1,
                    "name": f"Google News — Recherche « {clean_topic} »",
                    "url": f"https://news.google.com/rss/search?q={q}&hl=fr&gl=FR&ceid=FR:fr",
                    "category": "plateformes",
                    "source_type": "rss",
                }
            )

        cutoff_utc = datetime.now(timezone.utc) - timedelta(days=max_age_days)
        fetched_by_source: List[Tuple[Dict, List[RawArticle], str]] = []

        def _worker(src: Dict) -> Tuple[Dict, List[RawArticle], str]:
            try:
                arts = self.fetch_single_feed(
                    url=src["url"],
                    source_name=src["name"],
                    category=src["category"],
                    source_type=src["source_type"],
                    max_items=max_per_source,
                )
                return src, arts, ""
            except Exception as exc:
                err_msg = str(exc)[:300]
                logger.warning("Erreur collecte '%s' : %s", src["name"], err_msg)
                return src, [], err_msg

        with ThreadPoolExecutor(max_workers=self.max_workers) as pool:
            futures = [pool.submit(_worker, src) for src in work_items]
            for fut in as_completed(futures):
                fetched_by_source.append(fut.result())

        # Trie pour déterminisme
        fetched_by_source.sort(key=lambda t: (t[0]["category"], t[0]["name"]))

        seen_urls: set[str] = set()
        fresh_articles: List[RawArticle] = []
        sent_fallback_pool: List[RawArticle] = []
        reports: List[SourceFetchReport] = []

        for src, arts, err in fetched_by_source:
            if src["id"] > 0:
                db.update_source_fetch_status(src["id"], error=err)

            fresh_for_source = 0
            for art in arts:
                if not _is_fresh_article(art, cutoff_utc):
                    continue
                canon = canonicalize_url(art.url)
                if not canon or canon in seen_urls:
                    continue
                seen_urls.add(canon)

                if db.is_recently_sent(art.url, art.title, days=30, channel_id=channel_id):
                    if clean_topic:
                        sent_fallback_pool.append(art)
                    continue

                fresh_articles.append(art)
                fresh_for_source += 1

            reports.append(
                SourceFetchReport(
                    source_id=int(src["id"]),
                    source_name=str(src["name"]),
                    ok=(err == ""),
                    fetched_count=len(arts),
                    fresh_count=fresh_for_source,
                    error=err,
                )
            )

        # Sur un /veille <thème>, si très peu de résultats non-envoyés, complète prudemment
        if clean_topic and len(fresh_articles) < 3 and sent_fallback_pool:
            fresh_articles.extend(sent_fallback_pool[:5])

        # Priorité aux articles les plus récents (non datés placés en milieu de peloton)
        fresh_articles.sort(
            key=lambda a: a.published_at or "0000-00-00T00:00:00+00:00",
            reverse=True,
        )

        return CollectResult(articles=fresh_articles, reports=reports)

    def fetch_url_metadata(self, url: str, max_bytes: int = 150_000) -> Dict[str, str]:
        """Récupère titre, meta description et extrait léger d'une page web pour /adapter."""
        if not _is_valid_http_url(url):
            return {"title": "", "description": "", "excerpt": "", "error": "URL invalide."}
        try:
            headers = {
                "User-Agent": USER_AGENT,
                "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.5",
                "Accept-Language": "fr-FR,fr;q=0.9,en;q=0.7",
            }
            chunks: List[bytes] = []
            total = 0
            with httpx.Client(timeout=10.0, follow_redirects=True, headers=headers) as client:
                with client.stream("GET", url) as resp:
                    resp.raise_for_status()
                    ctype = (resp.headers.get("content-type") or "").lower()
                    if "html" not in ctype and "text/" not in ctype and ctype != "":
                        return {
                            "title": "",
                            "description": "",
                            "excerpt": "",
                            "error": f"Contenu non textuel ({ctype}).",
                        }
                    encoding = resp.encoding or "utf-8"
                    for chunk in resp.iter_bytes():
                        chunks.append(chunk)
                        total += len(chunk)
                        if total >= max_bytes:
                            break
            raw_html = b"".join(chunks).decode(encoding, errors="replace")

            title_match = _TITLE_TAG_RE.search(raw_html)
            title = strip_html(title_match.group(1), max_len=200) if title_match else ""

            desc_match = _META_DESC_RE.search(raw_html) or _META_DESC_REV_RE.search(raw_html)
            desc = strip_html(desc_match.group(1), max_len=400) if desc_match else ""

            excerpt = strip_html(raw_html, max_len=1200)
            return {"title": title, "description": desc, "excerpt": excerpt, "error": ""}
        except Exception as exc:
            logger.warning("Impossible de lire les métadonnées de %s : %s", url, exc)
            return {"title": "", "description": "", "excerpt": "", "error": str(exc)[:200]}

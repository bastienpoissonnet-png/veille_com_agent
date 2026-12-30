"""Tests unitaires et d'intégration hors-ligne pour veille_com_agent."""

from __future__ import annotations

import json
import os
import re
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from analyzer import (
    AdaptationResult,
    BenchmarkResult,
    DigestItem,
    DigestResult,
    DraftResult,
    VeilleAnalyzer,
)
from database import VeilleDB, canonicalize_url, hash_url, normalize_title
from sources import RawArticle, _is_fresh_article, parse_feed_xml, strip_html


class TestVeilleDB(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "test_veille.db"
        self.db = VeilleDB(db_path=str(self.db_path))

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def test_seeds_15_default_sources(self) -> None:
        sources = self.db.list_sources()
        self.assertEqual(len(sources), 15)
        enabled = self.db.list_sources(only_enabled=True)
        self.assertEqual(len(enabled), 15)
        urls = {s["url"] for s in sources}
        for expected in (
            "https://www.blogdumoderateur.com/social/feed/",
            "https://www.danstapub.com/feed/",
            "https://buffer.com/resources/rss/",
            "https://sproutsocial.com/insights/feed/",
            "https://lareclame.fr/feed",
        ):
            self.assertIn(expected, urls)
        self.assertTrue(any("Instagram+Reels" in u for u in urls))
        for removed in (
            "https://www.blogdumoderateur.com/web/reseaux-sociaux/feed/",
            "https://later.com/blog/rss/",
            "https://blog.swello.com/feed/",
            "https://www.reddit.com/r/SocialMediaMarketing/hot/.rss?limit=15",
            "https://www.reddit.com/r/marketing/hot/.rss?limit=15",
            "https://lareclame.fr/rss",
        ):
            self.assertNotIn(removed, urls)

    def test_v2_source_migration_preserves_history(self) -> None:
        # Enregistre un item d'historique
        _, item_ids = self.db.save_digest(
            "12345",
            "auto",
            "Digest historique",
            [
                {
                    "title": "Article historique à conserver",
                    "url": "https://example.com/historique",
                    "source_name": "Maddyness",
                    "category": "newsjacking",
                }
            ],
        )
        self.assertEqual(len(item_ids), 1)

        # Simule une ancienne base avant migration v2
        conn = sqlite3.connect(str(self.db_path))
        conn.execute("DELETE FROM settings WHERE key = 'sources_migration_v2_done'")
        conn.execute("DELETE FROM sources WHERE url = 'https://lareclame.fr/feed'")
        conn.execute(
            "INSERT INTO sources (name, url, category, source_type, enabled, created_at) VALUES (?, ?, ?, ?, 1, '2026-01-01')",
            ("La Réclame OLD", "https://lareclame.fr/rss", "plateformes", "rss"),
        )
        for idx, bad_url in enumerate(
            (
                "https://www.blogdumoderateur.com/web/reseaux-sociaux/feed/",
                "https://later.com/blog/rss/",
                "https://blog.swello.com/feed/",
                "https://www.reddit.com/r/SocialMediaMarketing/hot/.rss?limit=15",
                "https://www.reddit.com/r/marketing/hot/.rss?limit=15",
            )
        ):
            conn.execute(
                "INSERT INTO sources (name, url, category, source_type, enabled, created_at) VALUES (?, ?, ?, ?, 1, '2026-01-01')",
                (f"Old {idx}", bad_url, "plateformes", "rss"),
            )
        conn.commit()
        conn.close()

        # Rouvre VeilleDB pour déclencher la migration v2
        migrated = VeilleDB(db_path=str(self.db_path))
        urls = {s["url"] for s in migrated.list_sources()}
        self.assertIn("https://lareclame.fr/feed", urls)
        self.assertNotIn("https://lareclame.fr/rss", urls)
        self.assertNotIn("https://later.com/blog/rss/", urls)
        self.assertNotIn("https://blog.swello.com/feed/", urls)
        self.assertNotIn("https://www.blogdumoderateur.com/web/reseaux-sociaux/feed/", urls)
        self.assertIn("https://www.blogdumoderateur.com/social/feed/", urls)
        self.assertIn("https://www.danstapub.com/feed/", urls)
        self.assertEqual(migrated.get_setting("sources_migration_v2_done"), "true")
        self.assertIsNotNone(migrated.get_item(item_ids[0]))

    def test_canonicalize_url_strips_tracking_and_fragment(self) -> None:
        u1 = "https://www.Example.com/Article/?utm_source=linkedin&utm_medium=social&id=42#top"
        u2 = "https://example.com/Article?id=42&fbclid=xyz"
        self.assertEqual(canonicalize_url(u1), canonicalize_url(u2))
        self.assertEqual(hash_url(u1), hash_url(u2))

    def test_source_crud_and_toggle(self) -> None:
        src = self.db.add_source(
            name="Test Feed",
            url="https://example.com/rss.xml",
            category="plateformes",
        )
        self.assertEqual(src["name"], "Test Feed")
        with self.assertRaises(ValueError):
            self.db.add_source("Dup", "https://example.com/rss.xml", "plateformes")
        with self.assertRaises(ValueError):
            self.db.add_source("Bad URL", "ftp://example.com/rss.xml", "plateformes")
        with self.assertRaises(ValueError):
            self.db.add_source("Bad Cat", "https://example.com/2.xml", "inconnue")

        disabled = self.db.set_source_enabled(str(src["id"]), False)
        self.assertIsNotNone(disabled)
        self.assertEqual(disabled["enabled"], 0)

        enabled = self.db.set_source_enabled("Test Feed", True)
        self.assertIsNotNone(enabled)
        self.assertEqual(enabled["enabled"], 1)

        removed = self.db.remove_source("Test Feed")
        self.assertIsNotNone(removed)
        self.assertIsNone(self.db.find_source("Test Feed"))

    def test_save_digest_dedup_and_feedback(self) -> None:
        items = [
            {
                "title": "LinkedIn teste un nouveau format vidéo verticale B2B",
                "url": "https://example.com/linkedin-video?utm_source=test",
                "source_name": "Social Media Today",
                "category": "plateforme",
                "platforms": ["LinkedIn"],
                "summary": "Nouveau format vidéo testé.",
                "angle_recrutement": "Tester un format coulisses 30s.",
                "target_audience": "Dirigeants / DRH",
            }
        ]
        digest_id, item_ids = self.db.save_digest("12345", "auto", "Veille test", items)
        self.assertGreater(digest_id, 0)
        self.assertEqual(len(item_ids), 1)
        item_id = item_ids[0]

        # Même URL (sans UTM) détectée comme déjà envoyée
        self.assertTrue(
            self.db.is_recently_sent(
                "https://example.com/linkedin-video",
                "Titre totalement différent",
                channel_id="12345",
            )
        )
        # Même titre normalisé détecté
        self.assertTrue(
            self.db.is_recently_sent(
                "https://autre.example.org/post",
                "LinkedIn teste un nouveau format video verticale B2B !",
                channel_id="12345",
            )
        )
        # Chevauchement fort de tokens (>= 0.8) détecté
        self.assertTrue(
            self.db.is_recently_sent(
                "https://autre.example.org/post-2",
                "Nouveau format vidéo verticale LinkedIn B2B teste",
                channel_id="12345",
            )
        )
        # Sujet différent non bloqué
        self.assertFalse(
            self.db.is_recently_sent(
                "https://example.com/salaires-cadres",
                "Baromètre des salaires cadres en finance 2026",
                channel_id="12345",
            )
        )

        # Upsert feedback up -> down pour le même utilisateur
        c1 = self.db.record_feedback(item_id, "user-1", "up")
        self.assertEqual(c1, {"up": 1, "down": 0})
        prefs_up = self.db.get_feedback_preferences()
        self.assertEqual(len(prefs_up["liked"]), 1)
        self.assertEqual(len(prefs_up["disliked"]), 0)

        c2 = self.db.record_feedback(item_id, "user-1", "down")
        self.assertEqual(c2, {"up": 0, "down": 1})
        prefs_down = self.db.get_feedback_preferences()
        self.assertEqual(len(prefs_down["liked"]), 0)
        self.assertEqual(len(prefs_down["disliked"]), 1)

        fetched = self.db.get_item(item_id)
        self.assertIsNotNone(fetched)
        self.assertEqual(fetched["down_count"], 1)

    def test_settings_persistence(self) -> None:
        self.assertEqual(self.db.get_setting("auto_digest_enabled"), "true")
        self.db.set_setting("auto_digest_enabled", "false")
        self.assertEqual(self.db.get_setting("auto_digest_enabled"), "false")
        self.db.set_setting("profile_notes", "Ton direct et sobre")
        self.assertEqual(self.db.get_setting("profile_notes"), "Ton direct et sobre")


class TestSourcesParsing(unittest.TestCase):
    def test_strip_html(self) -> None:
        raw = "<p>Bonjour &amp; <b>bienvenue</b><script>alert(1)</script> sur LinkedIn.</p>"
        self.assertEqual(strip_html(raw), "Bonjour & bienvenue sur LinkedIn.")

    def test_parse_rss2_and_malformed_amp(self) -> None:
        xml = """<?xml version="1.0" encoding="UTF-8"?>
        <rss version="2.0">
          <channel>
            <title>Test Feed</title>
            <item>
              <title>R&D & Recrutement cadres</title>
              <link>https://example.com/rd-cadres</link>
              <description><![CDATA[<p>Analyse du marché des cadres en 2026.</p>]]></description>
              <pubDate>Mon, 28 Dec 2026 08:00:00 +0100</pubDate>
            </item>
          </channel>
        </rss>"""
        articles = parse_feed_xml(xml, "Test RSS", "rh_cadres", source_type="rss")
        self.assertEqual(len(articles), 1)
        self.assertEqual(articles[0].title, "R&D & Recrutement cadres")
        self.assertEqual(articles[0].url, "https://example.com/rd-cadres")
        self.assertIn("Analyse du marché", articles[0].summary)
        self.assertTrue(articles[0].published_at.startswith("2026-12-28"))

    def test_parse_atom_reddit(self) -> None:
        xml = """<?xml version="1.0" encoding="UTF-8"?>
        <feed xmlns="http://www.w3.org/2005/Atom">
          <title>r/SocialMediaMarketing</title>
          <entry>
            <title>B2B short video hooks that actually convert</title>
            <link rel="alternate" href="https://www.reddit.com/r/SocialMediaMarketing/comments/abc/hooks/" />
            <content type="html">&lt;p&gt;Case study summary.&lt;/p&gt;</content>
            <updated>2026-12-29T10:15:00Z</updated>
          </entry>
        </feed>"""
        articles = parse_feed_xml(xml, "Reddit", "formats_web", source_type="reddit_rss")
        self.assertEqual(len(articles), 1)
        self.assertIn("hooks", articles[0].url)
        self.assertEqual(articles[0].summary, "Case study summary.")

    def test_parse_google_trends_rss(self) -> None:
        xml = """<?xml version="1.0" encoding="UTF-8"?>
        <rss version="2.0" xmlns:ht="https://trends.google.com/trending/rss">
          <channel>
            <title>Daily Search Trends</title>
            <item>
              <title>télétravail 2027</title>
              <ht:approx_traffic>20000+</ht:approx_traffic>
              <link>https://trends.google.com/trending/rss?geo=FR</link>
              <pubDate>Tue, 29 Dec 2026 07:00:00 +0100</pubDate>
              <ht:news_item>
                <ht:news_item_title>Les entreprises ajustent le télétravail des cadres</ht:news_item_title>
                <ht:news_item_url>https://news.example.fr/teletravail-2027</ht:news_item_url>
              </ht:news_item>
            </item>
          </channel>
        </rss>"""
        articles = parse_feed_xml(xml, "Google Trends FR", "trends_fr", source_type="google_trends")
        self.assertEqual(len(articles), 1)
        self.assertEqual(articles[0].title, "Tendance FR : télétravail 2027")
        self.assertEqual(articles[0].url, "https://news.example.fr/teletravail-2027")
        self.assertIn("20000+", articles[0].summary)

    def test_date_freshness_filter(self) -> None:
        cutoff = datetime.now(timezone.utc) - timedelta(days=10)
        fresh = RawArticle("F", "https://a.com/1", "S", "rh_cadres", published_at=datetime.now(timezone.utc).isoformat())
        old = RawArticle(
            "O",
            "https://a.com/2",
            "S",
            "rh_cadres",
            published_at=(datetime.now(timezone.utc) - timedelta(days=20)).isoformat(),
        )
        undated = RawArticle("U", "https://a.com/3", "S", "trends_fr", published_at="")
        self.assertTrue(_is_fresh_article(fresh, cutoff))
        self.assertFalse(_is_fresh_article(old, cutoff))
        self.assertTrue(_is_fresh_article(undated, cutoff))


class TestAnalyzer(unittest.TestCase):
    def _sample_articles(self) -> list[RawArticle]:
        return [
            RawArticle(
                title="LinkedIn met à jour son algorithme pour les carrousels PDF",
                url="https://example.com/linkedin-algo",
                source_name="BDM",
                category="plateformes",
                summary="Portée accrue pour les documents natifs éducatifs.",
                published_at="2026-12-29T08:00:00+00:00",
            ),
            RawArticle(
                title="Tensions sur le recrutement des cadres industriels en France",
                url="https://example.com/cadres-industrie",
                source_name="Parlons RH",
                category="rh_cadres",
                summary="Délais de recrutement en hausse de 15 %.",
                published_at="2026-12-28T09:00:00+00:00",
            ),
        ]

    def test_default_model_and_search_disabled(self) -> None:
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("GEMINI_MODEL", None)
            os.environ.pop("ENABLE_GEMINI_SEARCH", None)
            analyzer = VeilleAnalyzer(api_key="")
            self.assertEqual(analyzer.model_name, "gemini-3.5-flash-lite")
            self.assertFalse(analyzer.enable_search)

    def test_retry_on_503_succeeds(self) -> None:
        sleeps: list[float] = []
        analyzer = VeilleAnalyzer(api_key="", enable_search=False, sleep_fn=sleeps.append)
        fake_client = MagicMock()
        fake_client.models.generate_content.side_effect = [
            RuntimeError("503 UNAVAILABLE. This model is currently experiencing high demand."),
            RuntimeError("503 UNAVAILABLE. Spikes in demand."),
            RuntimeError("503 UNAVAILABLE. Still overloaded."),
            SimpleNamespace(
                text=json.dumps(
                    {
                        "title": "Post LinkedIn OK",
                        "hook": "Un fait concret.",
                        "body": "Analyse sobre.",
                        "cta": "Votre retour ?",
                        "tips": "Carrousel PDF.",
                    }
                )
            ),
        ]
        analyzer.client = fake_client

        draft = analyzer.draft_content({"title": "T", "summary": "S"}, "linkedin")
        self.assertFalse(draft.used_fallback)
        self.assertEqual(fake_client.models.generate_content.call_count, 4)
        self.assertEqual(sleeps, [2.0, 4.0, 8.0])

    def test_fallback_model_used_after_503(self) -> None:
        sleeps: list[float] = []
        analyzer = VeilleAnalyzer(
            api_key="",
            model_name="gemini-3.5-flash-lite",
            fallback_model="gemini-2.5-flash",
            enable_search=False,
            sleep_fn=sleeps.append,
        )
        called_models: list[str] = []

        def side_effect(*args, **kwargs):
            model = kwargs.get("model")
            called_models.append(model)
            if model == "gemini-3.5-flash-lite":
                raise RuntimeError("503 UNAVAILABLE")
            return SimpleNamespace(
                text=json.dumps(
                    {
                        "title": "Secours OK",
                        "hook": "Hook.",
                        "body": "Corps.",
                        "cta": "CTA.",
                        "tips": "Tip.",
                    }
                )
            )

        fake_client = MagicMock()
        fake_client.models.generate_content.side_effect = side_effect
        analyzer.client = fake_client

        draft = analyzer.draft_content({"title": "T", "summary": "S"}, "linkedin")
        self.assertFalse(draft.used_fallback)
        self.assertEqual(called_models, ["gemini-3.5-flash-lite"] * 4 + ["gemini-2.5-flash"])

    def test_draft_fallback_embed_is_clean(self) -> None:
        analyzer = VeilleAnalyzer(api_key="", enable_search=False, sleep_fn=lambda _: None)
        fake_client = MagicMock()
        fake_client.models.generate_content.side_effect = RuntimeError("503 UNAVAILABLE")
        analyzer.client = fake_client

        draft = analyzer.draft_content(
            {
                "title": "Sujet",
                "summary": "Résumé",
                "url": "https://news.google.com/rss/articles/CBMingFBVV95cUxN",
            },
            "linkedin",
        )
        self.assertTrue(draft.used_fallback)
        self.assertEqual(fake_client.models.generate_content.call_count, 4)
        self.assertNotIn("news.google.com", draft.body)
        self.assertEqual(draft.hook, "")
        self.assertEqual(draft.cta, "")

        import bot as bot_mod

        emb = bot_mod.build_draft_embed(draft)
        self.assertEqual(emb.title, "⚠️ Brouillon temporairement indisponible")
        self.assertEqual(len(emb.fields), 0)
        self.assertIn("30 secondes", emb.description)

    def test_fallback_when_no_api_key(self) -> None:
        analyzer = VeilleAnalyzer(api_key="", enable_search=False)
        self.assertFalse(analyzer.is_available)
        res = analyzer.generate_digest(self._sample_articles())
        self.assertTrue(res.used_fallback)
        self.assertEqual(len(res.items), 2)
        self.assertTrue(all(it.url.startswith("https://example.com/") for it in res.items))

    def test_url_whitelist_drops_hallucinated_urls(self) -> None:
        analyzer = VeilleAnalyzer(api_key="", enable_search=False)
        fake_client = MagicMock()
        payload = {
            "headline": "2 signaux clés",
            "items": [
                {
                    "article_index": 1,
                    "title": "Carrousels PDF sur LinkedIn",
                    "category": "plateforme",
                    "platforms": ["LinkedIn"],
                    "summary": "Les carrousels PDF performent mieux.",
                    "angle_recrutement": "Faire un carrousel sur les 5 erreurs d'entretien DG.",
                    "target_audience": "Les deux",
                    "source_url": "https://example.com/linkedin-algo",
                },
                {
                    "article_index": 99,
                    "title": "URL inventée",
                    "category": "format",
                    "platforms": ["TikTok"],
                    "summary": "Ne doit jamais passer.",
                    "angle_recrutement": "—",
                    "target_audience": "Candidats cadres",
                    "source_url": "https://hallucinated.example.com/fake",
                },
            ],
        }
        fake_client.models.generate_content.return_value = SimpleNamespace(text=json.dumps(payload))
        analyzer.client = fake_client

        res = analyzer.generate_digest(self._sample_articles(), enable_search=False)
        self.assertFalse(res.used_fallback)
        self.assertEqual(len(res.items), 1)
        self.assertEqual(res.dropped_unverified, 1)
        self.assertEqual(res.items[0].url, "https://example.com/linkedin-algo")

    def test_search_grounding_failure_degrades_gracefully(self) -> None:
        analyzer = VeilleAnalyzer(api_key="", enable_search=True)
        fake_client = MagicMock()

        def side_effect(*args, **kwargs):
            cfg = kwargs.get("config")
            # Le 1er appel (Search Grounding) échoue (ex. quota 429)
            if getattr(cfg, "tools", None):
                raise RuntimeError("429 Quota exceeded for grounding")
            # Le 2e appel (JSON structuré) réussit
            return SimpleNamespace(
                text=json.dumps(
                    {
                        "headline": "Digest RSS seul",
                        "items": [
                            {
                                "article_index": 2,
                                "title": "Recrutement cadres industriels",
                                "category": "newsjacking",
                                "platforms": ["LinkedIn"],
                                "summary": "Délais plus longs.",
                                "angle_recrutement": "Post benchmark délais pour DRH.",
                                "target_audience": "Dirigeants / DRH",
                                "source_url": "https://example.com/cadres-industrie",
                            }
                        ],
                    }
                )
            )

        fake_client.models.generate_content.side_effect = side_effect
        analyzer.client = fake_client

        res = analyzer.generate_digest(self._sample_articles(), enable_search=True)
        self.assertFalse(res.used_fallback)
        self.assertEqual(res.grounded_count, 0)
        self.assertEqual(len(res.items), 1)
        self.assertEqual(res.items[0].url, "https://example.com/cadres-industrie")

    def test_draft_adapt_and_benchmark_mocked(self) -> None:
        analyzer = VeilleAnalyzer(api_key="", enable_search=False)
        fake_client = MagicMock()
        analyzer.client = fake_client

        fake_client.models.generate_content.return_value = SimpleNamespace(
            text=json.dumps(
                {
                    "title": "Post LinkedIn",
                    "hook": "Recruter un DG prend 4 mois.",
                    "body": "Voici 3 leviers concrets.",
                    "cta": "Votre avis ?",
                    "tips": "Publier mardi 8h30.",
                }
            )
        )
        draft = analyzer.draft_content({"title": "T", "summary": "S"}, "linkedin")
        self.assertFalse(draft.used_fallback)
        self.assertEqual(draft.format_choice, "linkedin")

        fake_client.models.generate_content.return_value = SimpleNamespace(
            text=json.dumps(
                {
                    "verdict_pertinence": "Pertinent avec angle sobre.",
                    "angle_dirigeants": "Angle B2B.",
                    "angle_cadres": "Angle carrière.",
                    "angle_reel_tiktok": "Format face-cam 30s.",
                }
            )
        )
        adapt = analyzer.adapt_idea("Idée de test")
        self.assertFalse(adapt.used_fallback)
        self.assertEqual(adapt.angle_dirigeants, "Angle B2B.")

        fake_client.models.generate_content.return_value = SimpleNamespace(
            text=json.dumps(
                {
                    "plateforme": "Instagram",
                    "verdict_strategique": "Pertinent en priorité 2.",
                    "audience_cadres_dirigeants": "Jeunes cadres et marque employeur.",
                    "formats_qui_marchent": "Carrousels + Reels coulisses.",
                    "effort_production": "2h/semaine.",
                    "idees_pilotes": ["Idée 1", "Idée 2", "Idée 3"],
                    "pieges_a_eviter": "Éviter les tendances adolescentes.",
                }
            )
        )
        bench = analyzer.benchmark_platform("instagram", self._sample_articles())
        self.assertFalse(bench.used_fallback)
        self.assertEqual(len(bench.idees_pilotes), 3)


class TestBotHelpers(unittest.TestCase):
    def test_import_bot_creates_no_db_and_helpers_work(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_db_path = Path(tmp) / "should_not_exist.db"
            with patch.dict(os.environ, {"DB_PATH": str(fake_db_path), "DISCORD_CHANNEL_ID": "999"}):
                import bot as bot_mod

                self.assertFalse(fake_db_path.exists())

                # Regex DynamicItem (discord.py compile la template en __discord_ui_compiled_template__)
                pattern = bot_mod.VeilleActionButton.__discord_ui_compiled_template__
                for cid in ("veille:up:42", "veille:down:1", "veille:draft_li:7", "veille:draft_reel:9"):
                    self.assertIsNotNone(pattern.fullmatch(cid), f"Ne matche pas : {cid}")
                self.assertIsNone(pattern.fullmatch("veille:invalid:42"))

                # Embeds respectent les limites Discord même avec texte très long
                long_text = "A" * 5000
                item = DigestItem(
                    title=long_text,
                    url="https://example.com/long",
                    source_name="Source",
                    category="format",
                    platforms=["LinkedIn", "Instagram"],
                    summary=long_text,
                    angle_recrutement=long_text,
                    target_audience=long_text,
                )
                emb = bot_mod.build_item_embed(item, 1, 5)
                self.assertLessEqual(len(emb.title), 256)
                self.assertLessEqual(len(emb.description), 4096)
                for field in emb.fields:
                    self.assertLessEqual(len(field.value), 1024)

                header = bot_mod.build_digest_header_embed(
                    DigestResult(headline=long_text, items=[item], used_fallback=True, fallback_reason=long_text)
                )
                self.assertLessEqual(len(header.description), 4096)
                self.assertLessEqual(len(header.title), 256)

                draft_emb = bot_mod.build_draft_embed(
                    DraftResult("reel", long_text, long_text, long_text, long_text, long_text)
                )
                self.assertLessEqual(len(draft_emb.title), 256)
                for field in draft_emb.fields:
                    self.assertLessEqual(len(field.value), 1024)

                adapt_emb = bot_mod.build_adaptation_embed(
                    long_text,
                    AdaptationResult(long_text, long_text, long_text, long_text),
                )
                self.assertLessEqual(len(adapt_emb.description), 4096)

                bench_emb = bot_mod.build_benchmark_embed(
                    BenchmarkResult(long_text, long_text, long_text, long_text, long_text, [long_text], long_text)
                )
                self.assertLessEqual(len(bench_emb.title), 256)

    def test_build_digest_error_embed_clean(self) -> None:
        import bot as bot_mod

        err_emb = bot_mod.build_digest_error_embed(
            DigestResult(
                headline="Sélection brute",
                items=[],
                used_fallback=True,
                fallback_reason="503 UNAVAILABLE " + ("x" * 400),
            )
        )
        self.assertEqual(err_emb.title, "⚠️ Veille temporairement indisponible")
        self.assertEqual(len(err_emb.fields), 0)
        self.assertLessEqual(len(err_emb.description), 4096)
        self.assertIn("aucun article n'a été enregistré", err_emb.description)
        self.assertLessEqual(len(err_emb.footer.text), 2048)


if __name__ == "__main__":
    unittest.main()

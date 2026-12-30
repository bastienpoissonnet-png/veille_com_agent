"""Analyseur Gemini calibré pour la com d'un cabinet de recrutement de cadres & dirigeants.

Garde-fous intégrés :
- Séparation stricte entre Google Search Grounding (appel texte sans schéma JSON)
  et la synthèse structurée JSON (`response_schema`).
- Liste blanche URL anti-hallucination : toute pépite renvoyée doit correspondre
  à une URL réellement présente dans le pool de candidats collectés.
- Filtrage anti-cringe : priorité LinkedIn (P1) > Instagram (P2) > TikTok (P3) > Facebook (léger).
- Fallback local honnête (`used_fallback=True`, `fallback_reason=...`) si Gemini est indisponible.
"""

from __future__ import annotations

import json
import logging
import os
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Literal, Optional

from pydantic import BaseModel, Field

from database import VALID_ITEM_CATEGORIES, canonicalize_url
from sources import RawArticle

logger = logging.getLogger("veille_analyzer")

try:
    from google import genai
    from google.genai import types
    GENAI_AVAILABLE = True
except ImportError:
    genai = None  # type: ignore[assignment]
    types = None  # type: ignore[assignment]
    GENAI_AVAILABLE = False
    logger.warning("Package google-genai non disponible. Fallback local actif.")

PERSONA_CONTEXT = """Tu assistes Fanny, responsable communication d'un cabinet de recrutement français généraliste spécialisé dans le recrutement de cadres et de dirigeants (tous secteurs : industrie, tech, finance, retail, services, santé, etc.).

Cibles du cabinet :
- B2B : dirigeants, DG, DRH, décideurs qui recrutent.
- B2C / Candidats : cadres confirmés, managers, jeunes cadres à haut potentiel.

Stratégie réseaux actuelle :
- LinkedIn = PRIORITÉ 1 (canal principal actuel, crédibilité, thought leadership, acquisition clients & candidats).
- Instagram = PRIORITÉ 2 (en évaluation : marque employeur, coulisses du cabinet, carrousels pédagogiques, Reels pro).
- TikTok = PRIORITÉ 3 (en évaluation : jeunes cadres, décryptages carrière/salaire/entretiens, face-cam court et utile).
- Facebook = SURVEILLANCE LÉGÈRE uniquement (grosses évolutions Meta ; ne pousse pas de trends Facebook artificielles pour des cadres).

Règle anti-cringe & exigence éditoriale :
- Écarte les trends adolescentes, danses, blagues potaches, dramas d'influenceurs, potins people ou actus sportives sans angle RH/management solide.
- INTERDICTION formelle des recettes « growth hacking » / engagement bait : jamais de « commentez X pour recevoir le PDF/l'étude en DM », jamais de « 5 secrets que personne ne vous dit », jamais de « Je suis ravi de vous annoncer ». Privilégie les carrousels PDF natifs autonomes, les posts d'analyse de fond, le lien en premier commentaire, ou les face-cams experts concis.
- INTERDICTION de retenir un article creux : si le titre + l'extrait ne contiennent aucun fait concret, chiffre, étude, changement de fonctionnalité nommé ou signal RH/marché précis, écarte-le. Rejette notamment les articles vagues type « Instagram change son algorithme » sans détail factuel ou les généralités bateau sur « Adopter l'IA en entreprise ».
- DISTINCTION INTERNE vs POST PUBLIC : un sujet sur les algorithmes ou règles techniques d'une plateforme (ex. liens en bio Instagram, portée des liens LinkedIn) est une RECOMMANDATION INTERNE pour la stratégie com de Fanny (`target_audience = 'Usage interne (Com cabinet)'`), JAMAIS un sujet de post ou d'infographie destinée aux candidats cadres ou dirigeants (qui se fichent de l'algorithme Instagram). Réserve les idées de posts publics aux axes `newsjacking` et `format`.
- Privilégie ce qui est actionnable, crédible, pro et vérifiable.
- Tu ne dois JAMAIS inventer une URL, une statistique, ni attribuer au cabinet l'étude ou le webinaire d'un média tiers."""

PLATFORM_LABELS: Dict[str, str] = {
    "linkedin": "LinkedIn",
    "instagram": "Instagram",
    "tiktok": "TikTok",
    "facebook": "Facebook",
}


# =====================================================================
# Schémas Pydantic (sorties JSON structurées Gemini)
# =====================================================================

class DigestItemSchema(BaseModel):
    article_index: int = Field(
        description="Numéro entier [index] de l'article source choisi dans la liste fournie (1-based)."
    )
    title: str = Field(description="Titre court, clair et orienté valeur (≤ 110 caractères).")
    category: Literal["plateforme", "newsjacking", "format"] = Field(
        description="plateforme (algo/features/stratégie), newsjacking (actu RH/cadres/éco), ou format (format/hook/trend adaptable)."
    )
    platforms: List[str] = Field(
        description="Plateformes concernées parmi : LinkedIn, Instagram, TikTok, Facebook."
    )
    summary: str = Field(
        description="Résumé factuel en 2 phrases max (pourquoi c'est important maintenant)."
    )
    angle_recrutement: str = Field(
        description=(
            "Si category='plateforme' (algo/règles techniques) : action concrète INTERNE pour Fanny (comment piloter les comptes du cabinet). "
            "Si category='newsjacking' ou 'format' : 1 idée concrète de post, carrousel ou vidéo publique pour le cabinet."
        )
    )
    target_audience: str = Field(
        description=(
            "'Usage interne (Com cabinet)' pour les sujets algorithmes/règles plateformes ; "
            "sinon 'Dirigeants / DRH', 'Candidats cadres', ou 'Les deux'."
        )
    )
    source_url: str = Field(
        default="",
        description="URL exacte de l'article source choisi (recopiée à l'identique depuis la liste).",
    )


class DigestResponseSchema(BaseModel):
    headline: str = Field(description="Accroche courte résumant les signaux forts de cette veille (≤ 140 caractères).")
    items: List[DigestItemSchema] = Field(
        description="Entre 1 et 6 pépites complémentaires, triées par pertinence."
    )


class DraftResponseSchema(BaseModel):
    title: str = Field(description="Titre interne du brouillon.")
    hook: str = Field(description="Accroche forte des 2 premières lignes / 3 premières secondes.")
    body: str = Field(description="Corps prêt à publier (post LinkedIn structuré) ou déroulé plan par plan (script Reel/TikTok 30-45s).")
    cta: str = Field(description="Appel à l'action sobre et pro.")
    tips: str = Field(description="Conseil de tournage/mise en forme ou horaire/format recommandé.")


class AdaptationResponseSchema(BaseModel):
    verdict_pertinence: str = Field(
        description="Avis franc sur la pertinence de l'idée/trend pour un cabinet de recrutement de cadres (inclure si risqué/cringe)."
    )
    angle_dirigeants: str = Field(
        description="Déclinaison LinkedIn B2B ciblant dirigeants / DRH."
    )
    angle_cadres: str = Field(
        description="Déclinaison LinkedIn ciblant les candidats cadres."
    )
    angle_reel_tiktok: str = Field(
        description="Déclinaison courte vidéo (Instagram Reel / TikTok) ou recommandation honnête si non adapté."
    )


class BenchmarkResponseSchema(BaseModel):
    plateforme: str = Field(description="Nom de la plateforme analysée.")
    verdict_strategique: str = Field(
        description="Faut-il y investir maintenant pour un cabinet de recrutement de cadres tous secteurs ? Avis direct et nuancé."
    )
    audience_cadres_dirigeants: str = Field(
        description="Présence et attentes réelles des dirigeants et cadres sur cette plateforme en France."
    )
    formats_qui_marchent: str = Field(
        description="Formats concrets performants pour le recrutement / B2B / marque employeur."
    )
    effort_production: str = Field(
        description="Effort hebdomadaire réaliste (tournage, montage, rythme de publication)."
    )
    idees_pilotes: List[str] = Field(
        description="3 idées précises de posts pilotes à tester sur 2 semaines."
    )
    pieges_a_eviter: str = Field(
        description="Erreurs fréquentes et risques d'image pour un cabinet de recrutement de cadres."
    )


# =====================================================================
# Dataclasses retournées au bot Discord
# =====================================================================

@dataclass
class DigestItem:
    title: str
    url: str
    source_name: str
    category: str
    platforms: List[str]
    summary: str
    angle_recrutement: str
    target_audience: str


@dataclass
class DigestResult:
    headline: str
    items: List[DigestItem]
    used_fallback: bool = False
    fallback_reason: str = ""
    candidate_count: int = 0
    grounded_count: int = 0
    dropped_unverified: int = 0


@dataclass
class DraftResult:
    format_choice: str
    title: str
    hook: str
    body: str
    cta: str
    tips: str
    used_fallback: bool = False
    fallback_reason: str = ""


@dataclass
class AdaptationResult:
    verdict_pertinence: str
    angle_dirigeants: str
    angle_cadres: str
    angle_reel_tiktok: str
    used_fallback: bool = False
    fallback_reason: str = ""


@dataclass
class BenchmarkResult:
    plateforme: str
    verdict_strategique: str
    audience_cadres_dirigeants: str
    formats_qui_marchent: str
    effort_production: str
    idees_pilotes: List[str] = field(default_factory=list)
    pieges_a_eviter: str = ""
    used_fallback: bool = False
    fallback_reason: str = ""


def _parse_bool_env(name: str, default: bool = True) -> bool:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on", "oui")


def _select_balanced_candidates(articles: List[RawArticle], max_total: int = 45) -> List[RawArticle]:
    """Sélectionne un pool équilibré entre catégories pour ne pas noyer Gemini."""
    if len(articles) <= max_total:
        return list(articles)

    buckets: Dict[str, List[RawArticle]] = {}
    for art in articles:
        buckets.setdefault(art.category, []).append(art)

    selected: List[RawArticle] = []
    seen_urls: set[str] = set()
    order = ["plateformes", "rh_cadres", "formats_web", "trends_fr"]
    for extra in sorted(buckets.keys()):
        if extra not in order:
            order.append(extra)

    idx = 0
    while len(selected) < max_total:
        added_this_round = False
        for cat in order:
            cat_list = buckets.get(cat, [])
            if idx < len(cat_list):
                art = cat_list[idx]
                canon = canonicalize_url(art.url)
                if canon and canon not in seen_urls:
                    selected.append(art)
                    seen_urls.add(canon)
                    added_this_round = True
                    if len(selected) >= max_total:
                        break
        if not added_this_round:
            break
        idx += 1
    return selected


def _map_source_cat_to_item_cat(source_cat: str) -> str:
    if source_cat == "plateformes":
        return "plateforme"
    if source_cat in ("rh_cadres", "trends_fr"):
        return "newsjacking"
    return "format"


def _clean_platforms(platforms: List[str]) -> List[str]:
    allowed = {"linkedin": "LinkedIn", "instagram": "Instagram", "tiktok": "TikTok", "facebook": "Facebook"}
    cleaned: List[str] = []
    for p in platforms or []:
        key = str(p).strip().lower()
        for k, label in allowed.items():
            if k in key and label not in cleaned:
                cleaned.append(label)
    return cleaned or ["LinkedIn"]


def _is_transient_gemini_error(exc: Exception) -> bool:
    msg = str(exc).lower()
    tokens = (
        "503",
        "unavailable",
        "overloaded",
        "high demand",
        "temporarily",
        "deadline exceeded",
        "timed out",
        "429",
        "resource_exhausted",
    )
    return any(tok in msg for tok in tokens)


class VeilleAnalyzer:
    """Orchestre Google Search Grounding (optionnel) + synthèses structurées Gemini."""

    def __init__(
        self,
        api_key: Optional[str] = None,
        model_name: Optional[str] = None,
        fallback_model: Optional[str] = None,
        enable_search: Optional[bool] = None,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        raw_key = api_key if api_key is not None else os.getenv("GEMINI_API_KEY", "")
        self.api_key = raw_key.strip()
        self.model_name = (model_name or os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")).strip()
        self.fallback_model = (
            fallback_model
            if fallback_model is not None
            else os.getenv("GEMINI_FALLBACK_MODEL", "")
        ).strip()
        self.enable_search = (
            enable_search
            if enable_search is not None
            else _parse_bool_env("ENABLE_GEMINI_SEARCH", default=False)
        )
        self._sleep = sleep_fn
        self.client: Any = None
        if GENAI_AVAILABLE and self.api_key and self.api_key != "your_gemini_api_key_here":
            try:
                self.client = genai.Client(api_key=self.api_key)
            except Exception as exc:
                logger.warning("Échec d'initialisation Gemini : %s", exc)
                self.client = None

    @property
    def is_available(self) -> bool:
        return self.client is not None

    def _call_json(self, prompt: str, schema: Any, temperature: float = 0.35) -> Dict[str, Any]:
        config = types.GenerateContentConfig(
            response_mime_type="application/json",
            response_schema=schema,
            temperature=temperature,
        )
        delays = (2.0, 4.0, 8.0)
        max_attempts = len(delays) + 1
        last_exc: Optional[Exception] = None
        for attempt in range(max_attempts):
            try:
                response = self.client.models.generate_content(
                    model=self.model_name,
                    contents=prompt,
                    config=config,
                )
                text = (getattr(response, "text", None) or "").strip()
                if not text:
                    raise ValueError("Réponse vide de Gemini.")
                return json.loads(text)
            except Exception as exc:
                last_exc = exc
                if attempt < len(delays) and _is_transient_gemini_error(exc):
                    wait_s = delays[attempt]
                    logger.warning(
                        "Erreur temporaire Gemini sur %s (tentative %d/%d, retry dans %.1fs) : %s",
                        self.model_name,
                        attempt + 1,
                        max_attempts,
                        wait_s,
                        exc,
                    )
                    self._sleep(wait_s)
                    continue
                break

        if (
            last_exc is not None
            and _is_transient_gemini_error(last_exc)
            and self.fallback_model
            and self.fallback_model != self.model_name
        ):
            logger.warning(
                "Bascule unique vers le modèle de secours Gemini %s après échec sur %s.",
                self.fallback_model,
                self.model_name,
            )
            response = self.client.models.generate_content(
                model=self.fallback_model,
                contents=prompt,
                config=config,
            )
            text = (getattr(response, "text", None) or "").strip()
            if not text:
                raise ValueError("Réponse vide du modèle de secours Gemini.")
            return json.loads(text)

        raise last_exc if last_exc is not None else RuntimeError("Échec Gemini inconnu.")

    def _fetch_grounded_search_signals(self, topic: str = "", max_signals: int = 6) -> List[RawArticle]:
        """Appel texte séparé avec Google Search Grounding (sans schéma JSON)."""
        if not self.is_available or not GENAI_AVAILABLE:
            return []

        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        topic_clause = f" centré sur le thème « {topic} »" if topic.strip() else ""
        prompt = (
            f"Date du jour : {today}. Fais une recherche web concise{topic_clause} pour repérer "
            "les nouveautés des 7 derniers jours (LinkedIn, Instagram Reels, TikTok, évolutions "
            "d'algorithme, campagnes B2B ou RH notables en France, formats éditoriaux qui buzzent "
            "dans le recrutement de cadres/dirigeants ou la marque employeur). "
            "Liste les points factuels clés de façon brève et datée."
        )
        try:
            config = types.GenerateContentConfig(
                tools=[types.Tool(google_search=types.GoogleSearch())],
                temperature=0.2,
            )
            response = self.client.models.generate_content(
                model=self.model_name,
                contents=prompt,
                config=config,
            )
            summary_text = (getattr(response, "text", None) or "").strip()[:700]
            candidates = getattr(response, "candidates", None) or []
            if not candidates:
                return []
            metadata = getattr(candidates[0], "grounding_metadata", None)
            chunks = getattr(metadata, "grounding_chunks", None) or []

            articles: List[RawArticle] = []
            seen: set[str] = set()
            for chunk in chunks:
                web = getattr(chunk, "web", None)
                if web is None:
                    continue
                uri = (getattr(web, "uri", None) or "").strip()
                title = (getattr(web, "title", None) or "").strip()
                if not uri or not uri.startswith(("http://", "https://")):
                    continue
                canon = canonicalize_url(uri)
                if canon in seen:
                    continue
                seen.add(canon)
                articles.append(
                    RawArticle(
                        title=title or f"Signal web ({uri[:60]})",
                        url=uri,
                        source_name="Google Search Grounding",
                        category="formats_web",
                        summary=summary_text[:280],
                        published_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
                        source_type="grounded_search",
                    )
                )
                if len(articles) >= max_signals:
                    break
            return articles
        except Exception as exc:
            logger.warning("Google Search Grounding ignoré (fallback RSS/Trends) : %s", exc)
            return []

    def _resolve_verified_article(
        self,
        raw_item: Dict[str, Any],
        candidates: List[RawArticle],
        url_map: Dict[str, RawArticle],
    ) -> Optional[RawArticle]:
        """Résout un item Gemini vers un article RÉEL du pool, sinon None."""
        idx = raw_item.get("article_index")
        if isinstance(idx, int) and 1 <= idx <= len(candidates):
            return candidates[idx - 1]
        raw_url = str(raw_item.get("source_url") or "").strip()
        if raw_url:
            canon = canonicalize_url(raw_url)
            if canon in url_map:
                return url_map[canon]
        return None

    def _fallback_digest(
        self,
        candidates: List[RawArticle],
        reason: str,
        max_items: int,
    ) -> DigestResult:
        chosen = _select_balanced_candidates(candidates, max_total=max_items)
        items: List[DigestItem] = []
        for art in chosen[:max_items]:
            cat = _map_source_cat_to_item_cat(art.category)
            items.append(
                DigestItem(
                    title=art.title[:110],
                    url=art.url,
                    source_name=art.source_name,
                    category=cat,
                    platforms=["LinkedIn"] if cat != "format" else ["LinkedIn", "Instagram"],
                    summary=(art.summary[:240] or "Article récent collecté depuis tes flux de veille."),
                    angle_recrutement=(
                        "Mode secours (sans analyse IA) : ouvre la source et vois s'il y a un angle "
                        "crédible pour tes cibles dirigeants ou candidats cadres."
                    ),
                    target_audience="Les deux",
                )
            )
        headline = (
            f"Sélection brute ({len(items)} article(s) récent(s))"
            if items
            else "Aucun article exploitable sur cette collecte."
        )
        return DigestResult(
            headline=headline,
            items=items,
            used_fallback=True,
            fallback_reason=reason,
            candidate_count=len(candidates),
        )

    def generate_digest(
        self,
        articles: List[RawArticle],
        recent_titles: Optional[List[str]] = None,
        feedback_prefs: Optional[Dict[str, List[str]]] = None,
        profile_notes: str = "",
        topic: str = "",
        max_items: int = 5,
        enable_search: Optional[bool] = None,
    ) -> DigestResult:
        use_search = self.enable_search if enable_search is None else enable_search
        grounded: List[RawArticle] = []
        if use_search and self.is_available:
            grounded = self._fetch_grounded_search_signals(topic=topic, max_signals=6)

        merged_pool: List[RawArticle] = []
        seen_urls: set[str] = set()
        for art in list(articles) + grounded:
            canon = canonicalize_url(art.url)
            if not canon or canon in seen_urls:
                continue
            seen_urls.add(canon)
            merged_pool.append(art)

        if not merged_pool:
            return DigestResult(
                headline="Aucune nouvelle source disponible pour cette veille.",
                items=[],
                used_fallback=True,
                fallback_reason="Aucun article récent non encore envoyé n'a été trouvé.",
                candidate_count=0,
                grounded_count=len(grounded),
            )

        candidates = _select_balanced_candidates(merged_pool, max_total=45)
        if not self.is_available:
            return self._fallback_digest(
                candidates=candidates,
                reason="GEMINI_API_KEY absente ou client Gemini non initialisé.",
                max_items=max_items,
            )

        # Construction du catalogue indexé pour anti-hallucination
        catalog_lines: List[str] = []
        url_map: Dict[str, RawArticle] = {}
        for i, art in enumerate(candidates, start=1):
            url_map[canonicalize_url(art.url)] = art
            date_lbl = art.published_at[:10] if art.published_at else "date n/a"
            snippet = art.summary[:220].replace("\n", " ")
            catalog_lines.append(
                f"[{i}] ({art.category} | {art.source_name} | {date_lbl}) "
                f"{art.title}\n    URL: {art.url}\n    Extrait: {snippet}"
            )

        recent_block = ""
        if recent_titles:
            recent_block = (
                "Sujets et études DÉJÀ envoyés récemment (INTERDICTION de sélectionner le même sujet "
                "ou la même étude sous-jacente, même s'il provient d'un autre média) :\n- "
                + "\n- ".join(recent_titles[:25])
            )

        prefs_block = ""
        if feedback_prefs:
            liked = feedback_prefs.get("liked") or []
            disliked = feedback_prefs.get("disliked") or []
            parts: List[str] = []
            if liked:
                parts.append("Ce que Fanny a AIMÉ (👍) :\n- " + "\n- ".join(liked[:10]))
            if disliked:
                parts.append("Ce que Fanny a REJETÉ (👎) :\n- " + "\n- ".join(disliked[:10]))
            prefs_block = "\n".join(parts)

        profile_block = f"Consignes personnalisées de Fanny :\n{profile_notes.strip()}" if profile_notes.strip() else ""
        topic_block = (
            f"THÈME DEMANDÉ PAR FANNY : « {topic.strip()} ». "
            "Privilégie les articles liés à ce thème (reste honnête s'il y en a peu)."
            if topic.strip()
            else (
                "Équilibre impérativement les 3 axes : 'plateforme' (algos/features/stratégie → action INTERNE pour Fanny), "
                "'newsjacking' (actu RH/cadres/éco France → idée de post public), et 'format' (format/hook/trend transposable → idée de post/vidéo). "
                "Dès que des candidats `formats_web` sont présents (Dans Ta Pub, Buffer, Sprout Social, Reels/TikTok), inclus au moins 1 item 'format' s'il est adaptable avec crédibilité au recrutement de cadres. "
                "Varie à la fois les plateformes (inclure Instagram et/ou TikTok dès que pertinent) "
                "et les cibles ('Dirigeants / DRH', 'Candidats cadres', et 'Usage interne (Com cabinet)' pour les règles plateformes)."
            )
        )

        prompt = f"""{PERSONA_CONTEXT}

{profile_block}

{prefs_block}

{recent_block}

{topic_block}

Sélectionne au maximum {max_items} pépites UNIQUEMENT parmi les candidats numérotés ci-dessous.
Règles impératives :
- Chaque item DOIT renseigner `article_index` avec le numéro EXACT `[index]` du candidat choisi et recopier son `source_url` exact.
- Ne sélectionne jamais deux fois le même article.
- Écarte impitoyablement tout sujet hors-sujet, trop people ou inexploitable pour un cabinet de recrutement de cadres.
- Si moins de {max_items} articles sont vraiment pertinents, retourne uniquement les bons (même 1 ou 2).
- Écris en français clair, direct et pro. Zéro blabla.

CANDIDATS DISPONIBLES :
{chr(10).join(catalog_lines)}
"""
        try:
            data = self._call_json(prompt, DigestResponseSchema, temperature=0.3)
        except Exception as exc:
            logger.warning("Échec analyse Gemini pour digest : %s", exc)
            return self._fallback_digest(
                candidates=candidates,
                reason=f"Erreur Gemini : {str(exc)[:180]}",
                max_items=max_items,
            )

        headline = str(data.get("headline") or "Veille Com & Réseaux").strip()[:140]
        raw_items = data.get("items") or []
        verified_items: List[DigestItem] = []
        used_urls: set[str] = set()
        dropped = 0

        for raw in raw_items:
            if not isinstance(raw, dict):
                dropped += 1
                continue
            matched = self._resolve_verified_article(raw, candidates, url_map)
            if matched is None:
                dropped += 1
                logger.warning("Item Gemini rejeté (URL absente du pool) : %s", raw.get("source_url"))
                continue
            canon = canonicalize_url(matched.url)
            if canon in used_urls:
                continue
            used_urls.add(canon)

            cat = str(raw.get("category") or _map_source_cat_to_item_cat(matched.category)).strip().lower()
            if cat not in VALID_ITEM_CATEGORIES:
                cat = _map_source_cat_to_item_cat(matched.category)

            verified_items.append(
                DigestItem(
                    title=str(raw.get("title") or matched.title).strip()[:120],
                    url=matched.url,
                    source_name=matched.source_name,
                    category=cat,
                    platforms=_clean_platforms(raw.get("platforms") or []),
                    summary=str(raw.get("summary") or matched.summary).strip()[:400],
                    angle_recrutement=str(raw.get("angle_recrutement") or "").strip()[:450],
                    target_audience=str(raw.get("target_audience") or "Les deux").strip()[:80],
                )
            )
            if len(verified_items) >= max_items:
                break

        if not verified_items and candidates:
            return self._fallback_digest(
                candidates=candidates,
                reason="Aucun item Gemini n'a passé la vérification des URLs sources.",
                max_items=max_items,
            )

        return DigestResult(
            headline=headline,
            items=verified_items,
            used_fallback=False,
            candidate_count=len(candidates),
            grounded_count=len(grounded),
            dropped_unverified=dropped,
        )

    def draft_content(
        self,
        item: Dict[str, Any],
        format_choice: str,
        profile_notes: str = "",
    ) -> DraftResult:
        fmt = "reel" if format_choice == "reel" else "linkedin"
        title = str(item.get("title") or "Sujet de veille")
        summary = str(item.get("summary") or "")
        angle = str(item.get("angle_recrutement") or "")
        audience = str(item.get("target_audience") or "Les deux")
        url = str(item.get("url") or "")

        if not self.is_available:
            return DraftResult(
                format_choice=fmt,
                title=title,
                hook="",
                body="Google Gemini est momentanément indisponible ou surchargé. Réessaie en cliquant sur le bouton dans 30 secondes.",
                cta="",
                tips="",
                used_fallback=True,
                fallback_reason="GEMINI_API_KEY absente ou client Gemini non initialisé.",
            )

        format_instruction = (
            "Rédige un post LinkedIn prêt à publier (120 à 220 mots, paragraphes courts, ton pro mais humain, pas de hashtags excessifs, 0 emoji racoleur, 0 cliché LinkedIn type 'Je suis ravi de vous annoncer', 0 engagement bait type 'commentez X pour recevoir en DM')."
            if fmt == "linkedin"
            else "Rédige un script vidéo courte (Instagram Reel / TikTok, 30 à 45 secondes) structuré en : [0-3s] Hook visuel/oral, [3-30s] 3 points rapides face-cam avec texte à l'écran suggéré, [30-40s] Chute sobre. Ton expert, naturel, adapté à des cadres."
        )
        profile_block = f"Consignes personnalisées de Fanny : {profile_notes.strip()}" if profile_notes.strip() else ""

        prompt = f"""{PERSONA_CONTEXT}
{profile_block}

Transforme cette pépite de veille en brouillon concret :
- Titre : {title}
- Résumé : {summary}
- Angle recrutement suggéré : {angle}
- Cible : {audience}
- Source vérifiée : {url}

Consigne de format :
{format_instruction}
Règles de fiabilité absolue :
- N'invente aucune statistique qui ne figure pas dans le résumé.
- N'attribue JAMAIS au cabinet une étude, un webinaire, un replay ou un article qui appartient à un média tiers : ne dis jamais « notre analyse complète » ou « notre replay » pour un lien externe. Cite toujours la source en tant que tiers (ex. « selon une récente étude Buffer » ou « comme le souligne Parlons RH »).
"""
        try:
            data = self._call_json(prompt, DraftResponseSchema, temperature=0.55)
            return DraftResult(
                format_choice=fmt,
                title=str(data.get("title") or title).strip()[:120],
                hook=str(data.get("hook") or "").strip(),
                body=str(data.get("body") or "").strip(),
                cta=str(data.get("cta") or "").strip(),
                tips=str(data.get("tips") or "").strip(),
                used_fallback=False,
            )
        except Exception as exc:
            logger.warning("Échec génération brouillon Gemini : %s", exc)
            return DraftResult(
                format_choice=fmt,
                title=title,
                hook="",
                body="Google Gemini est momentanément indisponible ou surchargé. Réessaie en cliquant sur le bouton dans 30 secondes.",
                cta="",
                tips="",
                used_fallback=True,
                fallback_reason=str(exc)[:180],
            )

    def adapt_idea(
        self,
        user_input: str,
        url_context: Optional[Dict[str, str]] = None,
        profile_notes: str = "",
    ) -> AdaptationResult:
        if not self.is_available:
            return AdaptationResult(
                verdict_pertinence="Analyse IA indisponible (GEMINI_API_KEY absente ou invalide).",
                angle_dirigeants="Reformatter l'idée sous l'angle impact business / recrutement de cadres.",
                angle_cadres="Reformatter l'idée sous l'angle évolution de carrière / attractivité.",
                angle_reel_tiktok="Tester un face-cam 30s avec un hook direct si le sujet s'y prête.",
                used_fallback=True,
                fallback_reason="Gemini indisponible.",
            )

        ctx_lines = [f"Entrée de Fanny : {user_input.strip()}"]
        if url_context:
            if url_context.get("title"):
                ctx_lines.append(f"Titre de la page : {url_context['title']}")
            if url_context.get("description"):
                ctx_lines.append(f"Description : {url_context['description']}")
            if url_context.get("excerpt"):
                ctx_lines.append(f"Extrait : {url_context['excerpt'][:900]}")
            if url_context.get("error"):
                ctx_lines.append(f"(Note lecture URL : {url_context['error']})")

        profile_block = f"Consignes personnalisées de Fanny : {profile_notes.strip()}" if profile_notes.strip() else ""
        prompt = f"""{PERSONA_CONTEXT}
{profile_block}

Fanny te soumet une idée, une trend ou un article. Évalue franchement sa pertinence pour un cabinet de recrutement de cadres & dirigeants tous secteurs, puis décline-la concrètement.
Si la trend est trop gadget ou risquée pour l'image du cabinet, dis-le clairement dans `verdict_pertinence`.

{chr(10).join(ctx_lines)}
"""
        try:
            data = self._call_json(prompt, AdaptationResponseSchema, temperature=0.45)
            return AdaptationResult(
                verdict_pertinence=str(data.get("verdict_pertinence") or "").strip(),
                angle_dirigeants=str(data.get("angle_dirigeants") or "").strip(),
                angle_cadres=str(data.get("angle_cadres") or "").strip(),
                angle_reel_tiktok=str(data.get("angle_reel_tiktok") or "").strip(),
                used_fallback=False,
            )
        except Exception as exc:
            logger.warning("Échec adaptation Gemini : %s", exc)
            return AdaptationResult(
                verdict_pertinence=f"Erreur Gemini : {str(exc)[:180]}",
                angle_dirigeants="—",
                angle_cadres="—",
                angle_reel_tiktok="—",
                used_fallback=True,
                fallback_reason=str(exc)[:180],
            )

    def benchmark_platform(
        self,
        platform: str,
        recent_articles: List[RawArticle],
        profile_notes: str = "",
    ) -> BenchmarkResult:
        plat_key = platform.strip().lower()
        plat_label = PLATFORM_LABELS.get(plat_key, platform)

        if not self.is_available:
            return BenchmarkResult(
                plateforme=plat_label,
                verdict_strategique="Analyse IA indisponible (GEMINI_API_KEY manquante).",
                audience_cadres_dirigeants="Non évalué en mode secours.",
                formats_qui_marchent="Non évalué en mode secours.",
                effort_production="Non évalué en mode secours.",
                idees_pilotes=[],
                pieges_a_eviter="—",
                used_fallback=True,
                fallback_reason="Gemini indisponible.",
            )

        filtered = [
            a
            for a in recent_articles
            if plat_key in a.title.lower() or plat_key in a.summary.lower()
        ][:12]
        context_block = "\n".join(
            f"- {a.title} ({a.source_name}) : {a.summary[:180]}" for a in filtered
        ) or "Aucun article spécifique très récent dans le cache RSS."

        profile_block = f"Consignes personnalisées de Fanny : {profile_notes.strip()}" if profile_notes.strip() else ""
        prompt = f"""{PERSONA_CONTEXT}
{profile_block}

Fais un benchmark stratégique honnête et concret sur la plateforme **{plat_label}** pour un cabinet de recrutement de cadres & dirigeants tous secteurs en France (actuellement basé sur LinkedIn).
Rappels de bon sens : ne vends pas du rêve. Si {plat_label} a un faible ROI organique pour des dirigeants (ex. Facebook), dis-le frontalement.

Signaux récents collectés mentionnant {plat_label} :
{context_block}

Donne exactement 3 idées de posts pilotes concrètes et mesurables sur 2 semaines dans `idees_pilotes`.
"""
        try:
            data = self._call_json(prompt, BenchmarkResponseSchema, temperature=0.35)
            idees = [str(i).strip() for i in (data.get("idees_pilotes") or []) if str(i).strip()][:5]
            return BenchmarkResult(
                plateforme=str(data.get("plateforme") or plat_label).strip(),
                verdict_strategique=str(data.get("verdict_strategique") or "").strip(),
                audience_cadres_dirigeants=str(data.get("audience_cadres_dirigeants") or "").strip(),
                formats_qui_marchent=str(data.get("formats_qui_marchent") or "").strip(),
                effort_production=str(data.get("effort_production") or "").strip(),
                idees_pilotes=idees,
                pieges_a_eviter=str(data.get("pieges_a_eviter") or "").strip(),
                used_fallback=False,
            )
        except Exception as exc:
            logger.warning("Échec benchmark Gemini : %s", exc)
            return BenchmarkResult(
                plateforme=plat_label,
                verdict_strategique=f"Erreur Gemini : {str(exc)[:180]}",
                audience_cadres_dirigeants="—",
                formats_qui_marchent="—",
                effort_production="—",
                idees_pilotes=[],
                pieges_a_eviter="—",
                used_fallback=True,
                fallback_reason=str(exc)[:180],
            )

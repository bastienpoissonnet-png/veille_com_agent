"""Bot Discord veille_com_agent : veille Com & Réseaux calibrée Recrutement Cadres & Dirigeants.

Fonctionnalités :
- 2 digests automatiques/semaine (lundi & jeudi 08:30 Europe/Paris, configurable via .env).
- Boutons persistants (`DynamicItem`) survivant aux redémarrages Docker :
  👍 Pertinent | 👎 Hors-sujet | ✍️ Post LinkedIn | 🎬 Script Reel/TikTok.
- Slash commands : /veille, /adapter, /benchmark, /historique, /sources, /config, /aide.
- Cloisonnement strict aux salons autorisés (DISCORD_CHANNEL_ID / DISCORD_CHANNEL_IDS).
- Tous les appels HTTP et Gemini s'exécutent dans `run_in_executor` pour ne jamais bloquer le heartbeat Discord.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import sys
from datetime import datetime, time as dt_time
from typing import Dict, List, Literal, Optional, Set, Tuple
from zoneinfo import ZoneInfo

import discord
from discord import app_commands
from discord.ext import commands, tasks
from dotenv import load_dotenv

from analyzer import (
    AdaptationResult,
    BenchmarkResult,
    DigestItem,
    DigestResult,
    DraftResult,
    VeilleAnalyzer,
)
from database import VALID_SOURCE_CATEGORIES, VeilleDB
from sources import SourceCollector, SourceFetchReport

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)
logger = logging.getLogger("veille_bot")

PARIS_TZ = ZoneInfo("Europe/Paris")

DISCORD_TOKEN = os.getenv("DISCORD_TOKEN", "").strip()


def _parse_int_env(name: str, default: Optional[int] = None) -> Optional[int]:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        logger.error("Variable %s invalide : %s", name, raw)
        return default


def _parse_days_env(name: str, default: Set[int]) -> Set[int]:
    raw = os.getenv(name, "").strip()
    if not raw:
        return set(default)
    days: Set[int] = set()
    for part in raw.split(","):
        part = part.strip()
        if part.isdigit():
            val = int(part)
            if 0 <= val <= 6:
                days.add(val)
    return days or set(default)


PRIMARY_CHANNEL_ID = _parse_int_env("DISCORD_CHANNEL_ID")
ALLOWED_CHANNEL_IDS: Set[int] = set()
if PRIMARY_CHANNEL_ID:
    ALLOWED_CHANNEL_IDS.add(PRIMARY_CHANNEL_ID)
for _raw_cid in os.getenv("DISCORD_CHANNEL_IDS", "").split(","):
    _raw_cid = _raw_cid.strip()
    if _raw_cid.isdigit():
        ALLOWED_CHANNEL_IDS.add(int(_raw_cid))

DIGEST_DAYS: Set[int] = _parse_days_env("DIGEST_DAYS", {0, 3})  # 0=lundi, 3=jeudi
DIGEST_HOUR: int = max(0, min(23, _parse_int_env("DIGEST_HOUR", 8) or 8))
DIGEST_MINUTE: int = max(0, min(59, _parse_int_env("DIGEST_MINUTE", 30) or 30))

DAY_NAMES_FR: Dict[int, str] = {
    0: "Lundi",
    1: "Mardi",
    2: "Mercredi",
    3: "Jeudi",
    4: "Vendredi",
    5: "Samedi",
    6: "Dimanche",
}

CATEGORY_META: Dict[str, tuple[str, int]] = {
    "plateforme": ("🛠️ Plateformes & Algos", 0x3498DB),
    "newsjacking": ("🔥 Newsjacking RH & Cadres", 0xE67E22),
    "format": ("🎬 Formats & Trends adaptables", 0x9B59B6),
}

# Instances paresseuses (évite de créer SQLite lors d'un simple import)
_db: Optional[VeilleDB] = None
_collector: Optional[SourceCollector] = None
_analyzer: Optional[VeilleAnalyzer] = None
_auto_digest_running: bool = False


def get_db() -> VeilleDB:
    global _db
    if _db is None:
        _db = VeilleDB()
    return _db


def get_collector() -> SourceCollector:
    global _collector
    if _collector is None:
        _collector = SourceCollector()
    return _collector


def get_analyzer() -> VeilleAnalyzer:
    global _analyzer
    if _analyzer is None:
        _analyzer = VeilleAnalyzer()
    return _analyzer


# =====================================================================
# Utilitaires de mise en forme & sécurité Discord
# =====================================================================

def _truncate(text: str, limit: int) -> str:
    clean = (text or "").strip()
    if len(clean) <= limit:
        return clean
    return clean[: max(0, limit - 1)].rstrip() + "…"


def _chunk_lines(lines: List[str], limit: int = 1000) -> List[str]:
    chunks: List[str] = []
    current = ""
    for line in lines:
        safe_line = _truncate(line, limit)
        candidate = f"{current}\n{safe_line}" if current else safe_line
        if len(candidate) > limit and current:
            chunks.append(current)
            current = safe_line
        else:
            current = candidate
    if current:
        chunks.append(current)
    return chunks or ["—"]


def _is_allowed_channel(channel_id: Optional[int]) -> bool:
    if not ALLOWED_CHANNEL_IDS:
        return True
    return channel_id in ALLOWED_CHANNEL_IDS


async def _ensure_channel_interaction(interaction: discord.Interaction) -> bool:
    if _is_allowed_channel(interaction.channel_id):
        return True
    salons = ", ".join(f"<#{cid}>" for cid in sorted(ALLOWED_CHANNEL_IDS))
    await interaction.response.send_message(
        f"Ce bot est réservé aux salons suivants : {salons}.",
        ephemeral=True,
    )
    return False


def _format_schedule_label() -> str:
    days_lbl = " & ".join(DAY_NAMES_FR[d] for d in sorted(DIGEST_DAYS))
    return f"{days_lbl} à {DIGEST_HOUR:02d}h{DIGEST_MINUTE:02d} (Europe/Paris)"


# =====================================================================
# Constructeurs d'Embeds (limites Discord respectées)
# =====================================================================

def build_digest_header_embed(result: DigestResult, topic: str = "", is_auto: bool = False) -> discord.Embed:
    kind = "Veille automatique" if is_auto else (f"Veille sur « {topic} »" if topic else "Veille à la demande")
    now_str = datetime.now(PARIS_TZ).strftime("%d/%m/%Y")
    color = 0x2ECC71 if not result.used_fallback else 0xF39C12
    embed = discord.Embed(
        title=_truncate(f"📡 {kind} — {now_str}", 256),
        description=_truncate(result.headline, 4096),
        color=color,
    )
    meta_parts = [
        f"**{len(result.items)}** pépite(s) retenue(s)",
        f"**{result.candidate_count}** candidat(s) analysé(s)",
    ]
    if result.grounded_count:
        meta_parts.append(f"**{result.grounded_count}** signal web (Search)")
    if result.dropped_unverified:
        meta_parts.append(f"{result.dropped_unverified} source(s) non vérifiée(s) écartée(s)")
    embed.add_field(name="Synthèse collecte", value=_truncate(" • ".join(meta_parts), 1024), inline=False)

    if result.used_fallback and result.fallback_reason:
        embed.add_field(
            name="⚠️ Mode secours",
            value=_truncate(result.fallback_reason, 1024),
            inline=False,
        )
    embed.set_footer(text="Vote 👍 / 👎 pour affiner les prochaines veilles • Utilise les boutons pour générer un brouillon.")
    return embed


def build_digest_error_embed(result: DigestResult) -> discord.Embed:
    embed = discord.Embed(
        title="⚠️ Veille temporairement indisponible",
        description=(
            "Google Gemini est momentanément surchargé ou indisponible — "
            "aucun article n'a été enregistré ni consommé. Réessaie `/veille` dans 1 à 2 minutes."
        ),
        color=0xF39C12,
    )
    if result.fallback_reason:
        embed.set_footer(text=f"Détail : {_truncate(result.fallback_reason, 160)}")
    return embed


def build_item_embed(item: DigestItem, index: int, total: int) -> discord.Embed:
    cat_label, color = CATEGORY_META.get(item.category, ("📌 Veille", 0x95A5A6))
    embed = discord.Embed(
        title=_truncate(f"{index}/{total} • {item.title}", 256),
        url=item.url if item.url.startswith(("http://", "https://")) else None,
        description=_truncate(item.summary, 4096),
        color=color,
    )
    embed.add_field(name="Axe", value=_truncate(cat_label, 1024), inline=True)
    embed.add_field(
        name="Réseaux",
        value=_truncate(", ".join(item.platforms) if item.platforms else "LinkedIn", 1024),
        inline=True,
    )
    embed.add_field(
        name="Cible",
        value=_truncate(item.target_audience or "Les deux", 1024),
        inline=True,
    )
    if item.angle_recrutement:
        embed.add_field(
            name="💡 Action / Idée concrète (cabinet)",
            value=_truncate(item.angle_recrutement, 1024),
            inline=False,
        )
    embed.add_field(
        name="Source vérifiée",
        value=_truncate(f"[{item.source_name or 'Lien source'}]({item.url})", 1024),
        inline=False,
    )
    return embed


def build_draft_embed(draft: DraftResult) -> discord.Embed:
    if draft.used_fallback:
        embed = discord.Embed(
            title="⚠️ Brouillon temporairement indisponible",
            description=_truncate(
                draft.body
                or "Google Gemini est momentanément indisponible ou surchargé. Réessaie dans 30 secondes.",
                4096,
            ),
            color=0xF39C12,
        )
        if draft.fallback_reason:
            embed.set_footer(text=f"Détail : {_truncate(draft.fallback_reason, 160)}")
        return embed

    is_li = draft.format_choice == "linkedin"
    icon = "✍️" if is_li else "🎬"
    label = "Brouillon post LinkedIn" if is_li else "Script Reel / TikTok (30–45s)"
    embed = discord.Embed(
        title=_truncate(f"{icon} {label} — {draft.title}", 256),
        color=0x0A66C2 if is_li else 0xE1306C,
    )
    if draft.hook:
        embed.add_field(name="Hook", value=_truncate(draft.hook, 1024), inline=False)
    if draft.body:
        embed.add_field(name="Corps" if is_li else "Déroulé", value=_truncate(draft.body, 1024), inline=False)
    if draft.cta:
        embed.add_field(name="CTA / Chute", value=_truncate(draft.cta, 1024), inline=False)
    if draft.tips:
        embed.add_field(name="Conseil", value=_truncate(draft.tips, 1024), inline=False)
    embed.set_footer(text="Relis et adapte avec le ton du cabinet avant publication.")
    return embed


def build_adaptation_embed(user_input: str, res: AdaptationResult) -> discord.Embed:
    embed = discord.Embed(
        title="🔄 Adaptation pour le cabinet",
        description=_truncate(f"**Entrée :** {user_input}", 4096),
        color=0x1ABC9C if not res.used_fallback else 0xF39C12,
    )
    embed.add_field(name="Verdict pertinence", value=_truncate(res.verdict_pertinence, 1024), inline=False)
    embed.add_field(name="LinkedIn — Dirigeants / DRH", value=_truncate(res.angle_dirigeants, 1024), inline=False)
    embed.add_field(name="LinkedIn — Candidats cadres", value=_truncate(res.angle_cadres, 1024), inline=False)
    embed.add_field(name="Instagram Reel / TikTok", value=_truncate(res.angle_reel_tiktok, 1024), inline=False)
    return embed


def build_benchmark_embed(res: BenchmarkResult) -> discord.Embed:
    embed = discord.Embed(
        title=_truncate(f"📊 Benchmark stratégique — {res.plateforme}", 256),
        description=_truncate(res.verdict_strategique, 4096),
        color=0x34495E if not res.used_fallback else 0xF39C12,
    )
    embed.add_field(
        name="Présence cadres & dirigeants (FR)",
        value=_truncate(res.audience_cadres_dirigeants, 1024),
        inline=False,
    )
    embed.add_field(name="Formats qui fonctionnent", value=_truncate(res.formats_qui_marchent, 1024), inline=False)
    embed.add_field(name="Effort de production", value=_truncate(res.effort_production, 1024), inline=False)
    if res.idees_pilotes:
        pilots = "\n".join(f"• {idea}" for idea in res.idees_pilotes)
        embed.add_field(name="3 idées pilotes (2 semaines)", value=_truncate(pilots, 1024), inline=False)
    if res.pieges_a_eviter:
        embed.add_field(name="⚠️ Pièges à éviter", value=_truncate(res.pieges_a_eviter, 1024), inline=False)
    return embed


# =====================================================================
# Boutons persistants (survivent aux redémarrages Docker)
# =====================================================================

class VeilleActionButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"veille:(?P<action>up|down|draft_li|draft_reel):(?P<item_id>\d+)",
):
    def __init__(self, action: str, item_id: int, label: Optional[str] = None) -> None:
        self.action = action
        self.item_id = item_id

        style = discord.ButtonStyle.secondary
        default_label = action
        if action == "up":
            style = discord.ButtonStyle.success
            default_label = "👍 Pertinent"
        elif action == "down":
            style = discord.ButtonStyle.danger
            default_label = "👎 Hors-sujet"
        elif action == "draft_li":
            style = discord.ButtonStyle.primary
            default_label = "✍️ Post LinkedIn"
        elif action == "draft_reel":
            style = discord.ButtonStyle.secondary
            default_label = "🎬 Script Reel/TikTok"

        super().__init__(
            discord.ui.Button(
                label=label or default_label,
                style=style,
                custom_id=f"veille:{action}:{item_id}",
            )
        )

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Button,
        match: re.Match[str],
    ) -> "VeilleActionButton":
        return cls(
            action=match.group("action"),
            item_id=int(match.group("item_id")),
            label=item.label,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        if not await _ensure_channel_interaction(interaction):
            return

        db = get_db()
        if self.action in ("up", "down"):
            try:
                counts = db.record_feedback(
                    item_id=self.item_id,
                    user_id=str(interaction.user.id),
                    vote=self.action,
                )
            except ValueError:
                await interaction.response.send_message(
                    "Cette pépite n'est plus en base.", ephemeral=True
                )
                return

            # Met à jour le compteur sur la vue du message sans casser les autres boutons
            view = VeilleItemView(self.item_id, up_count=counts["up"], down_count=counts["down"])
            await interaction.response.edit_message(view=view)
            return

        # Génération de brouillon LinkedIn ou script Reel/TikTok
        stored_item = db.get_item(self.item_id)
        if not stored_item:
            await interaction.response.send_message(
                "Impossible de retrouver cette pépite en base.", ephemeral=True
            )
            return

        await interaction.response.defer(thinking=True)
        format_choice = "linkedin" if self.action == "draft_li" else "reel"
        profile_notes = db.get_setting("profile_notes", "")
        loop = asyncio.get_running_loop()
        draft = await loop.run_in_executor(
            None,
            get_analyzer().draft_content,
            stored_item,
            format_choice,
            profile_notes,
        )
        await interaction.followup.send(embed=build_draft_embed(draft))


class VeilleItemView(discord.ui.View):
    def __init__(self, item_id: int, up_count: int = 0, down_count: int = 0) -> None:
        super().__init__(timeout=None)
        up_label = f"👍 {up_count}" if up_count > 0 else "👍 Pertinent"
        down_label = f"👎 {down_count}" if down_count > 0 else "👎 Hors-sujet"
        self.add_item(VeilleActionButton("up", item_id, label=up_label))
        self.add_item(VeilleActionButton("down", item_id, label=down_label))
        self.add_item(VeilleActionButton("draft_li", item_id))
        self.add_item(VeilleActionButton("draft_reel", item_id))


# =====================================================================
# Exécution d'un digest (partagé entre /veille et la tâche planifiée)
# =====================================================================

def _run_digest_pipeline_sync(channel_id: str, topic: str = "", max_items: int = 5) -> DigestResult:
    db = get_db()
    collect = get_collector().collect_all(
        db=db,
        channel_id=channel_id,
        max_age_days=10,
        max_per_source=8,
        topic=topic,
    )
    recent_titles = db.get_recent_sent_titles(days=30, limit=35, channel_id=channel_id)
    prefs = db.get_feedback_preferences(limit=15)
    profile_notes = db.get_setting("profile_notes", "")
    return get_analyzer().generate_digest(
        articles=collect.articles,
        recent_titles=recent_titles,
        feedback_prefs=prefs,
        profile_notes=profile_notes,
        topic=topic,
        max_items=max_items,
    )


async def _publish_digest(
    target: discord.abc.Messageable,
    channel_id: str,
    result: DigestResult,
    topic: str = "",
    is_auto: bool = False,
) -> None:
    digest_type = "auto" if is_auto else ("topic" if topic else "manual")
    items_payload = [
        {
            "title": it.title,
            "url": it.url,
            "source_name": it.source_name,
            "category": it.category,
            "platforms": it.platforms,
            "summary": it.summary,
            "angle_recrutement": it.angle_recrutement,
            "target_audience": it.target_audience,
        }
        for it in result.items
    ]
    _, item_ids = get_db().save_digest(
        channel_id=channel_id,
        digest_type=digest_type,
        headline=result.headline,
        items=items_payload,
        topic=topic,
    )

    await target.send(embed=build_digest_header_embed(result, topic=topic, is_auto=is_auto))
    total = len(result.items)
    for idx, (item, item_id) in enumerate(zip(result.items, item_ids), start=1):
        await target.send(
            embed=build_item_embed(item, index=idx, total=total),
            view=VeilleItemView(item_id),
        )


# =====================================================================
# Client Bot & tâches planifiées
# =====================================================================

class VeilleBot(commands.Bot):
    def __init__(self) -> None:
        intents = discord.Intents.default()
        intents.message_content = True
        super().__init__(command_prefix="!", intents=intents, help_command=None)

    async def setup_hook(self) -> None:
        self.add_dynamic_items(VeilleActionButton)


bot = VeilleBot()


async def _run_auto_digest_with_retries(
    channel_ids: List[int],
    today_iso: str,
    retry_delays: Tuple[int, ...] = (900, 900, 900),
) -> None:
    global _auto_digest_running
    if _auto_digest_running:
        logger.info("Un digest auto est déjà en cours d'exécution.")
        return

    _auto_digest_running = True
    try:
        db = get_db()
        loop = asyncio.get_running_loop()
        pending_cids = list(channel_ids)
        sent_any = False

        for attempt in range(len(retry_delays) + 1):
            still_pending: List[int] = []
            for cid in pending_cids:
                channel = bot.get_channel(cid)
                if channel is None:
                    try:
                        channel = await bot.fetch_channel(cid)
                    except Exception as exc:
                        logger.warning("Impossible d'accéder au salon %s : %s", cid, exc)
                        continue
                try:
                    result = await loop.run_in_executor(None, _run_digest_pipeline_sync, str(cid), "", 5)
                    if result.used_fallback:
                        logger.warning(
                            "Digest auto reporté pour %s (tentative %d/%d) : %s",
                            cid,
                            attempt + 1,
                            len(retry_delays) + 1,
                            result.fallback_reason,
                        )
                        still_pending.append(cid)
                        continue
                    if not result.items:
                        logger.info("Digest auto vide (aucun nouvel article pertinent) pour %s.", cid)
                        continue
                    await _publish_digest(channel, str(cid), result, is_auto=True)
                    sent_any = True
                    logger.info("Digest auto envoyé dans %s (%d items).", cid, len(result.items))
                except Exception as exc:
                    logger.exception("Erreur lors du digest auto sur %s : %s", cid, exc)

            pending_cids = still_pending
            if not pending_cids:
                break
            if attempt < len(retry_delays):
                wait_s = retry_delays[attempt]
                logger.info(
                    "Nouvelle tentative de digest auto dans %ds pour %d salon(s).",
                    wait_s,
                    len(pending_cids),
                )
                await asyncio.sleep(wait_s)

        if sent_any or not pending_cids:
            db.set_setting("last_auto_digest_date", today_iso)
    finally:
        _auto_digest_running = False


@tasks.loop(time=dt_time(hour=DIGEST_HOUR, minute=DIGEST_MINUTE, tzinfo=PARIS_TZ))
async def auto_digest_loop() -> None:
    now = datetime.now(PARIS_TZ)
    if now.weekday() not in DIGEST_DAYS:
        return
    if not ALLOWED_CHANNEL_IDS:
        logger.warning("Digest auto ignoré : DISCORD_CHANNEL_ID non configuré.")
        return

    db = get_db()
    if db.get_setting("auto_digest_enabled", "true").lower() != "true":
        logger.info("Digest auto désactivé via /config auto off.")
        return

    today_iso = now.date().isoformat()
    if db.get_setting("last_auto_digest_date", "") == today_iso:
        logger.info("Digest auto déjà envoyé aujourd'hui (%s).", today_iso)
        return

    asyncio.create_task(_run_auto_digest_with_retries(sorted(ALLOWED_CHANNEL_IDS), today_iso))


@auto_digest_loop.before_loop
async def _before_auto_digest() -> None:
    await bot.wait_until_ready()


@bot.event
async def on_ready() -> None:
    logger.info("Bot connecté en tant que %s (ID: %s)", bot.user.name, bot.user.id)

    try:
        synced_guilds: Set[int] = set()
        for cid in sorted(ALLOWED_CHANNEL_IDS):
            channel = bot.get_channel(cid) or await bot.fetch_channel(cid)
            guild = getattr(channel, "guild", None)
            if guild is not None and guild.id not in synced_guilds:
                bot.tree.copy_global_to(guild=guild)
                synced = await bot.tree.sync(guild=guild)
                synced_guilds.add(guild.id)
                logger.info("%d commandes Slash synchronisées sur '%s'.", len(synced), guild.name)
        if not synced_guilds:
            synced = await bot.tree.sync()
            logger.info("%d commandes Slash synchronisées globalement.", len(synced))
    except Exception as exc:
        logger.warning("Échec de synchronisation des commandes Slash : %s", exc)

    if not auto_digest_loop.is_running():
        auto_digest_loop.start()

    await bot.change_presence(
        activity=discord.Activity(
            type=discord.ActivityType.watching,
            name="les trends Com & RH | /veille",
        )
    )


# =====================================================================
# Commandes Slash
# =====================================================================

@bot.tree.command(name="veille", description="Lance immédiatement une veille Com & Réseaux (option : thème ciblé)")
@app_commands.describe(theme="Ex : 'video linkedin', 'reels recrutement', 'salaire cadres' (optionnel)")
async def slash_veille(interaction: discord.Interaction, theme: str = "") -> None:
    if not await _ensure_channel_interaction(interaction):
        return
    await interaction.response.defer(thinking=True)
    loop = asyncio.get_running_loop()
    cid = str(interaction.channel_id)
    result = await loop.run_in_executor(None, _run_digest_pipeline_sync, cid, theme.strip(), 5)

    if result.used_fallback:
        await interaction.followup.send(embed=build_digest_error_embed(result))
        return

    if not result.items:
        await interaction.followup.send(
            embed=build_digest_header_embed(result, topic=theme.strip(), is_auto=False)
        )
        return

    await interaction.followup.send(
        f"📡 Veille prête — **{len(result.items)} pépite(s)** publiée(s) ci-dessous.",
        ephemeral=False,
    )
    if interaction.channel is not None:
        await _publish_digest(interaction.channel, cid, result, topic=theme.strip(), is_auto=False)


@bot.tree.command(name="adapter", description="Adapte une trend, une idée ou un lien pour un cabinet de recrutement de cadres")
@app_commands.describe(sujet_ou_lien="Colle une URL d'article ou décris une trend/idée")
async def slash_adapter(interaction: discord.Interaction, sujet_ou_lien: str) -> None:
    if not await _ensure_channel_interaction(interaction):
        return
    await interaction.response.defer(thinking=True)
    loop = asyncio.get_running_loop()
    cleaned = sujet_ou_lien.strip()

    url_context = None
    if cleaned.startswith(("http://", "https://")):
        url_context = await loop.run_in_executor(None, get_collector().fetch_url_metadata, cleaned)

    profile_notes = get_db().get_setting("profile_notes", "")
    res = await loop.run_in_executor(
        None,
        get_analyzer().adapt_idea,
        cleaned,
        url_context,
        profile_notes,
    )
    await interaction.followup.send(embed=build_adaptation_embed(cleaned, res))


@bot.tree.command(name="benchmark", description="Évalue honnêtement l'intérêt d'une plateforme pour le cabinet")
async def slash_benchmark(
    interaction: discord.Interaction,
    plateforme: Literal["linkedin", "instagram", "tiktok", "facebook"],
) -> None:
    if not await _ensure_channel_interaction(interaction):
        return
    await interaction.response.defer(thinking=True)
    loop = asyncio.get_running_loop()
    db = get_db()

    def _run_bench() -> BenchmarkResult:
        collect = get_collector().collect_all(
            db=db,
            channel_id=str(interaction.channel_id),
            max_age_days=14,
            max_per_source=6,
            topic=plateforme,
        )
        return get_analyzer().benchmark_platform(
            platform=plateforme,
            recent_articles=collect.articles,
            profile_notes=db.get_setting("profile_notes", ""),
        )

    res = await loop.run_in_executor(None, _run_bench)
    await interaction.followup.send(embed=build_benchmark_embed(res))


@bot.tree.command(name="historique", description="Affiche les 10 dernières pépites envoyées et les préférences apprises")
async def slash_historique(interaction: discord.Interaction) -> None:
    if not await _ensure_channel_interaction(interaction):
        return
    db = get_db()
    items = db.get_recent_items(limit=10, channel_id=str(interaction.channel_id))
    prefs = db.get_feedback_preferences(limit=6)

    embed = discord.Embed(title="📜 Historique de veille", color=0x3498DB)
    if items:
        lines = []
        for it in items:
            date_s = str(it.get("sent_at", ""))[:10]
            votes = f"👍{it['up_count']} 👎{it['down_count']}"
            lines.append(f"• [{_truncate(it['title'], 65)}]({it['url']}) *({date_s} • {votes})*")
        for i, chunk in enumerate(_chunk_lines(lines)):
            embed.add_field(name="10 dernières pépites" if i == 0 else "Suite", value=chunk, inline=False)
    else:
        embed.add_field(name="10 dernières pépites", value="Aucune veille envoyée pour l'instant.", inline=False)

    if prefs["liked"]:
        embed.add_field(
            name="👍 Ce que tu valides",
            value=_truncate("\n".join(f"• {p}" for p in prefs["liked"][:5]), 1024),
            inline=False,
        )
    if prefs["disliked"]:
        embed.add_field(
            name="👎 Ce que tu écartes",
            value=_truncate("\n".join(f"• {p}" for p in prefs["disliked"][:5]), 1024),
            inline=False,
        )
    await interaction.response.send_message(embed=embed)


@bot.tree.command(name="aide", description="Affiche le guide rapide de veille_com_agent")
async def slash_aide(interaction: discord.Interaction) -> None:
    if not await _ensure_channel_interaction(interaction):
        return
    embed = discord.Embed(
        title="🧭 Guide rapide — Veille Com & Réseaux",
        description=(
            "Agent calibré pour un **cabinet de recrutement de cadres & dirigeants (tous secteurs)**.\n"
            f"Rythme auto : **{_format_schedule_label()}**."
        ),
        color=0x2ECC71,
    )
    embed.add_field(
        name="Commandes principales",
        value=(
            "• `/veille [theme]` — Lancer un digest frais maintenant\n"
            "• `/adapter <lien ou idée>` — Décliner une trend en 3 angles (Dirigeants / Cadres / Reel)\n"
            "• `/benchmark <plateforme>` — Verdict honnête LinkedIn / Insta / TikTok / Facebook\n"
            "• `/historique` — Voir les 10 dernières pépites & votes"
        ),
        inline=False,
    )
    embed.add_field(
        name="Pilotage & sources",
        value=(
            "• `/sources lister` / `ajouter` / `activer` / `desactiver` / `supprimer` / `tester`\n"
            "• `/config voir` / `auto <on|off>` / `profil <notes>`"
        ),
        inline=False,
    )
    embed.add_field(
        name="Boutons sous chaque pépite",
        value="• `👍` / `👎` affinent les prochains filtres • `✍️ Post LinkedIn` et `🎬 Script Reel/TikTok` génèrent un brouillon.",
        inline=False,
    )
    await interaction.response.send_message(embed=embed, ephemeral=True)


# --- Groupe /sources ---
sources_group = app_commands.Group(name="sources", description="Gère les flux RSS, Google Trends et Reddit")


@sources_group.command(name="lister", description="Liste toutes les sources de veille et leur état")
async def sources_lister(interaction: discord.Interaction) -> None:
    if not await _ensure_channel_interaction(interaction):
        return
    sources = get_db().list_sources(only_enabled=False)
    lines = []
    for s in sources:
        status = "✅" if s["enabled"] else "⏸️"
        err = " ⚠️" if s.get("last_error") else ""
        lines.append(f"{status} `#{s['id']}` **{s['name']}** *({s['category']} • {s['source_type']})*{err}")

    embed = discord.Embed(title=f"📚 Sources configurées ({len(sources)})", color=0x3498DB)
    for i, chunk in enumerate(_chunk_lines(lines)):
        embed.add_field(name="Flux" if i == 0 else "Suite", value=chunk, inline=False)
    embed.set_footer(text="⚠️ = dernière collecte en erreur. Lance /sources tester pour le détail.")
    await interaction.response.send_message(embed=embed)


@sources_group.command(name="ajouter", description="Teste et ajoute un nouveau flux RSS/Atom")
@app_commands.describe(
    nom="Nom affiché de la source",
    url="URL du flux RSS ou Atom",
    categorie="Catégorie de la source",
)
async def sources_ajouter(
    interaction: discord.Interaction,
    nom: str,
    url: str,
    categorie: Literal["plateformes", "rh_cadres", "formats_web", "trends_fr"],
) -> None:
    if not await _ensure_channel_interaction(interaction):
        return
    await interaction.response.defer(thinking=True)
    loop = asyncio.get_running_loop()
    ok, count, err = await loop.run_in_executor(None, get_collector().test_single_url, url.strip(), "rss")
    if not ok:
        await interaction.followup.send(f"❌ Flux refusé : `{err}`")
        return

    try:
        src = get_db().add_source(name=nom, url=url.strip(), category=categorie, source_type="rss")
    except ValueError as exc:
        await interaction.followup.send(f"⚠️ {exc}")
        return
    await interaction.followup.send(
        f"✅ Source ajoutée : `#{src['id']}` **{src['name']}** ({categorie}) — **{count}** article(s) testé(s)."
    )


@sources_group.command(name="activer", description="Active une source désactivée")
async def sources_activer(interaction: discord.Interaction, source: str) -> None:
    if not await _ensure_channel_interaction(interaction):
        return
    updated = get_db().set_source_enabled(source, True)
    if not updated:
        await interaction.response.send_message("Source introuvable (utilise son `#ID` ou nom exact).", ephemeral=True)
        return
    await interaction.response.send_message(f"✅ Source activée : `#{updated['id']}` **{updated['name']}**.")


@sources_group.command(name="desactiver", description="Désactive temporairement une source")
async def sources_desactiver(interaction: discord.Interaction, source: str) -> None:
    if not await _ensure_channel_interaction(interaction):
        return
    updated = get_db().set_source_enabled(source, False)
    if not updated:
        await interaction.response.send_message("Source introuvable (utilise son `#ID` ou nom exact).", ephemeral=True)
        return
    await interaction.response.send_message(f"⏸️ Source désactivée : `#{updated['id']}` **{updated['name']}**.")


@sources_group.command(name="supprimer", description="Supprime définitivement une source")
async def sources_supprimer(interaction: discord.Interaction, source: str) -> None:
    if not await _ensure_channel_interaction(interaction):
        return
    deleted = get_db().remove_source(source)
    if not deleted:
        await interaction.response.send_message("Source introuvable (utilise son `#ID` ou nom exact).", ephemeral=True)
        return
    await interaction.response.send_message(f"🗑️ Source supprimée : `#{deleted['id']}` **{deleted['name']}**.")


@sources_group.command(name="tester", description="Teste en direct toutes les sources activées")
async def sources_tester(interaction: discord.Interaction) -> None:
    if not await _ensure_channel_interaction(interaction):
        return
    await interaction.response.defer(thinking=True)
    loop = asyncio.get_running_loop()
    collect = await loop.run_in_executor(
        None,
        lambda: get_collector().collect_all(
            db=get_db(),
            channel_id=str(interaction.channel_id),
            max_age_days=10,
            max_per_source=5,
        ),
    )

    ok_count = sum(1 for r in collect.reports if r.ok)
    lines = []
    for r in collect.reports:
        if r.ok:
            lines.append(f"✅ **{r.source_name}** — {r.fetched_count} lus / {r.fresh_count} frais")
        else:
            lines.append(f"❌ **{r.source_name}** — `{_truncate(r.error, 80)}`")

    embed = discord.Embed(
        title=f"🩺 Santé des sources ({ok_count}/{len(collect.reports)} OK)",
        color=0x2ECC71 if ok_count == len(collect.reports) else 0xF39C12,
    )
    for i, chunk in enumerate(_chunk_lines(lines)):
        embed.add_field(name="Résultats" if i == 0 else "Suite", value=chunk, inline=False)
    await interaction.followup.send(embed=embed)


bot.tree.add_command(sources_group)


# --- Groupe /config ---
config_group = app_commands.Group(name="config", description="Paramètres du bot de veille")


@config_group.command(name="voir", description="Affiche la configuration active")
async def config_voir(interaction: discord.Interaction) -> None:
    if not await _ensure_channel_interaction(interaction):
        return
    db = get_db()
    auto_on = db.get_setting("auto_digest_enabled", "true").lower() == "true"
    notes = db.get_setting("profile_notes", "").strip()
    last_auto = db.get_setting("last_auto_digest_date", "jamais")
    analyzer = get_analyzer()

    embed = discord.Embed(title="⚙️ Configuration active", color=0x3498DB)
    embed.add_field(name="Digests automatiques", value="✅ Activés" if auto_on else "⏸️ En pause", inline=True)
    embed.add_field(name="Horaire", value=_format_schedule_label(), inline=True)
    embed.add_field(name="Dernier envoi auto", value=last_auto or "jamais", inline=True)
    embed.add_field(
        name="Moteur Gemini",
        value=f"`{analyzer.model_name}` ({'OK' if analyzer.is_available else 'indisponible'}) • Search: {'ON' if analyzer.enable_search else 'OFF'}",
        inline=False,
    )
    embed.add_field(
        name="Consignes personnalisées",
        value=_truncate(notes, 1024) if notes else "*Aucune consigne spécifique.*",
        inline=False,
    )
    await interaction.response.send_message(embed=embed)


@config_group.command(name="auto", description="Active ou met en pause les digests automatiques")
async def config_auto(interaction: discord.Interaction, etat: Literal["on", "off"]) -> None:
    if not await _ensure_channel_interaction(interaction):
        return
    enabled = etat == "on"
    get_db().set_setting("auto_digest_enabled", "true" if enabled else "false")
    msg = (
        f"✅ Digests automatiques **activés** ({_format_schedule_label()})."
        if enabled
        else "⏸️ Digests automatiques **en pause** (`/veille` reste utilisable)."
    )
    await interaction.response.send_message(msg)


@config_group.command(name="profil", description="Ajoute des consignes métier persistantes pour affiner les analyses")
@app_commands.describe(notes="Ex: 'Privilégier le ton sobre, éviter le sujet IA générative' (écrire 'reset' pour effacer)")
async def config_profil(interaction: discord.Interaction, notes: str = "") -> None:
    if not await _ensure_channel_interaction(interaction):
        return
    cleaned = notes.strip()
    if cleaned.lower() in ("", "reset", "vider", "effacer"):
        get_db().set_setting("profile_notes", "")
        await interaction.response.send_message("🧹 Consignes personnalisées effacées.")
        return
    get_db().set_setting("profile_notes", cleaned[:1200])
    await interaction.response.send_message(
        f"✅ Consignes enregistrées pour les prochaines veilles :\n> {_truncate(cleaned, 400)}"
    )


bot.tree.add_command(config_group)


def main() -> None:
    if not DISCORD_TOKEN:
        logger.error("DISCORD_TOKEN absent du fichier .env.")
        sys.exit(1)

    db = get_db()
    logger.info("Base SQLite prête : %s (%d sources)", db.db_path, len(db.list_sources()))

    if not ALLOWED_CHANNEL_IDS:
        logger.warning("DISCORD_CHANNEL_ID non défini : le bot écoutera sans restriction de salon.")

    try:
        bot.run(DISCORD_TOKEN)
    except discord.LoginFailure:
        logger.critical("Échec de connexion : DISCORD_TOKEN invalide.")
        sys.exit(1)
    except Exception as exc:
        logger.critical("Erreur fatale : %s", exc)
        sys.exit(1)


if __name__ == "__main__":
    main()

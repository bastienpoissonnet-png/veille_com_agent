# veille_com_agent

Agent Discord de veille **Communication & Réseaux Sociaux** calibré pour un **cabinet de recrutement de cadres & dirigeants (tous secteurs, France)**, hébergé 24/7 sur NAS UGREEN.

---

## Ce que fait le bot (budget API 0 €)

- **Collecte automatique multi-sources (zéro scraping fragile) :**
  - Médias & blogs réseaux sociaux (Blog du Modérateur Social, Siècle Digital, La Réclame, L'ADN, Social Media Today, Social Media Examiner).
  - Veille RH, cadres & newsjacking France (Parlons RH, Maddyness, Google News ciblé recrutement/cadres & réseaux B2B).
  - Formats créatifs & signaux culture web (Dans Ta Pub, Buffer Resources, Sprout Social Insights, Google News Formats Reels/TikTok/Vidéo Courte FR, Google Trends France RSS).
  - Complément optionnel **Google Search Grounding** (désactivé par défaut pour éviter les erreurs `429` sur le niveau sans frais ; activable via `ENABLE_GEMINI_SEARCH=true`).
- **3 axes éditoriaux calibrés pour Fanny :**
  1. `plateforme` — évolutions d'algos, nouvelles features (LinkedIn P1 > Instagram P2 > TikTok P3 > Facebook léger).
  2. `newsjacking` — sujets chauds emploi cadres, salaires, management, RH France.
  3. `format` — formats, hooks et trends transposables sans tomber dans le *cringe*.
- **Garde-fous anti-hallucination :** chaque lien source publié est vérifié contre la liste réelle des articles collectés. Si une URL n'est pas vérifiée, l'item est écarté.
- **2 digests automatiques par semaine :** lundi et jeudi à `08h30` (`Europe/Paris`, configurable dans `.env`).
- **Boutons persistants sous chaque pépite (survivent aux redémarrages Docker) :**
  - `👍 Pertinent` / `👎 Hors-sujet` — enregistrés en SQLite pour affiner automatiquement les prochaines sélections.
  - `✍️ Post LinkedIn` — génère un brouillon prêt à relire et publier.
  - `🎬 Script Reel/TikTok` — génère un script court (30–45s).

---

## Commandes Discord

| Commande | Rôle |
| --- | --- |
| `/veille [theme]` | Lance immédiatement une veille (ex. `/veille video linkedin`) |
| `/adapter <lien ou idée>` | Évalue une trend/article et la décline en 3 angles (Dirigeants / Cadres / Reel) |
| `/benchmark <plateforme>` | Verdict stratégique honnête sur LinkedIn, Instagram, TikTok ou Facebook |
| `/historique` | 10 dernières pépites envoyées + préférences 👍/👎 apprises |
| `/sources lister` | Liste tous les flux RSS/Trends/Reddit et leur statut |
| `/sources ajouter <nom> <url> <categorie>` | Teste et ajoute un nouveau flux RSS |
| `/sources activer` / `desactiver` / `supprimer` | Active, met en pause ou supprime une source |
| `/sources tester` | Diagnostic live de toutes les sources activées |
| `/config voir` | Affiche les paramètres actifs |
| `/config auto <on\|off>` | Active ou met en pause les digests automatiques |
| `/config profil <notes>` | Ajoute des consignes métier persistantes (`reset` pour effacer) |
| `/aide` | Guide rapide dans Discord |

---

## Tuto : créer un nouveau bot Discord (Portail Développeur)

> Un bot = une application dédiée (ne réutilise jamais le `DISCORD_TOKEN` d'un autre bot).

1. Ouvre **[discord.com/developers/applications](https://discord.com/developers/applications)** et connecte-toi.
2. Clique sur **New Application**, nomme-la (ex. `Veille Com Agent`), accepte les conditions et clique sur **Create**.
3. Menu de gauche → **Bot** :
   - Clique sur **Reset Token** (ou **Copy** s'il est visible), puis copie et conserve le token → ce sera `DISCORD_TOKEN`.
   - Descends à **Privileged Gateway Intents** et active **Message Content Intent** → **Save Changes**.
4. Menu de gauche → **OAuth2** → **URL Generator** :
   - Dans **Scopes**, coche `bot` et `applications.commands`.
   - Dans **Bot Permissions**, coche :
     - `View Channels`
     - `Send Messages`
     - `Embed Links`
     - `Read Message History`
   - Copie l'URL générée en bas, ouvre-la dans ton navigateur et invite le bot sur ton serveur Discord.
5. Récupère l'ID du salon dédié (`DISCORD_CHANNEL_ID`) :
   - Dans Discord → **Paramètres utilisateur** → **Avancés** → active **Mode développeur**.
   - Clic droit sur le salon de veille de Fanny → **Copier l'identifiant du salon**.

---

## Configuration `.env`

Copie `.env.example` en `.env` (ne jamais committer `.env`) :

```bash
cp .env.example .env
```

Renseigne :
- `DISCORD_TOKEN` (récupéré à l'étape 3)
- `DISCORD_CHANNEL_ID` (récupéré à l'étape 5)
- `GEMINI_API_KEY` (réutilisable depuis `/home/bastien/repas_agent/.env`)

Optionnel :
- `GEMINI_MODEL=gemini-3.5-flash-lite` (modèle par défaut, gros quota gratuit RPD).
- `ENABLE_GEMINI_SEARCH=false` (défaut ; à passer à `true` uniquement si ton quota Search Grounding est actif).
- `DIGEST_DAYS=0,3`, `DIGEST_HOUR=8`, `DIGEST_MINUTE=30` (`0`=lundi, `3`=jeudi).

---

## Tests locaux

```bash
python3 -m py_compile database.py sources.py analyzer.py bot.py test_system.py
/home/bastien/repas_agent/.venv/bin/python -m unittest discover -s . -p "test_*.py" -v
```

---

## Déploiement sur le NAS UGREEN (`DXP4800GT-BP`)

Première installation :

```bash
ssh Bastien@100.90.178.48
mkdir -p /volume1/docker/veille_com_agent
cd /volume1/docker/veille_com_agent
curl -L https://github.com/bastienpoissonnet-png/veille_com_agent/archive/refs/heads/main.tar.gz | tar -xz --strip-components=1
cp .env.example .env
# Édite .env avec nano/vi pour renseigner DISCORD_TOKEN, DISCORD_CHANNEL_ID et GEMINI_API_KEY
sudo docker compose up -d --build
sudo docker compose logs -f
```

Mise à jour ultérieure (sans écraser `.env` ni le volume Docker `veille_com_data`) :

```bash
cd /volume1/docker/veille_com_agent
cp .env /tmp/veille_com_agent.env.bak
curl -L https://github.com/bastienpoissonnet-png/veille_com_agent/archive/refs/heads/main.tar.gz | tar -xz --strip-components=1
cp /tmp/veille_com_agent.env.bak .env && rm /tmp/veille_com_agent.env.bak
sudo docker compose up -d --build
```

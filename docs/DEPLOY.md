# Déployer Warranty (en ligne ou chez l'entreprise)

Ce guide explique pas à pas comment installer **Warranty** pour un usage réel :
1. **En ligne sur votre propre serveur (VPS)** avec HTTPS automatique (Let's Encrypt).
2. **En ligne sur un hébergeur simple** (Fly.io ou Render) sans gérer de serveur.
3. **Chez l'entreprise (PC Windows ou serveur Linux/macOS)** en une seule commande.

L'image Docker de production démarre en **`WP_MODE=production` + `WP_ENV=production`** (base vide, comptes réels, aucune donnée Appelia). La démonstration locale reste accessible séparément via `./demo.sh` ou `demo.cmd`.

L'image inclut tout ce dont Warranty a besoin : l'interface web compilée, le serveur FastAPI (Uvicorn), les migrations de base de données au démarrage, Chromium (Playwright) pour le pilotage navigateur et Tesseract (`fra` + `eng`) pour l'OCR. Le faux portail Dell et le faux serveur SMTP de démonstration ne sont **jamais** lancés en production.

### Premier lancement : créer votre espace
Au premier accès dans le navigateur, Warranty affiche l'écran **« Créer votre espace »** :
1. Renseignez le nom de votre entreprise, son domaine e-mail (ex. `votre-entreprise.fr`), le SIREN (facultatif) et les identifiants du premier administrateur.
2. Collez la clé d'installation **`WP_SETUP_KEY`** (générée dans `.env` ou vos secrets hébergeur).
3. Une fois l'espace créé, retirez `WP_SETUP_KEY` de `.env` (ou des secrets hébergeur), puis relancez la commande de démarrage pour appliquer la modification. Conservez précieusement `WP_JOURNAL_ANCHOR_KEY`. Pour les détails sur la gestion des comptes réels, voir [PRODUCTION_WORKSPACE.md](PRODUCTION_WORKSPACE.md).

Toutes les données persistantes vivent dans le volume `/data` :
- Base SQLite : `/data/warrantypilot.db`
- Ancres cryptographiques du journal : `/data/anchors/anchors.jsonl`
- Archives du journal : `/data/journal-archive/`
- Captures navigateur : `/data/browser/`
- Documents déposés ou reçus par e-mail : `/data/documents/`
- Sauvegardes automatiques : `/data/backups/`

---

## Option 1 — En ligne sur un serveur VPS (OVH, Hetzner, Scaleway)

### Étape 1 : Louer un serveur
Prenez un petit serveur Linux Ubuntu 24.04 avec au moins **2 vCPU, 2 Go de RAM et 20 Go de disque** (comptez ~5 à 10 €/mois chez Hetzner, OVH ou Scaleway).

### Étape 2 : Pointer votre nom de domaine
Chez votre hébergeur de domaine (OVH, Cloudflare, Gandi, etc.), ajoutez un enregistrement DNS de type **A** :
- **Nom** : `warranty` (pour obtenir `warranty.votre-entreprise.fr`)
- **Valeur** : l'adresse IP publique de votre serveur VPS

Attendez quelques minutes que le DNS soit actif.

### Étape 3 : Installer Warranty en une commande
Connectez-vous au serveur en SSH, puis lancez :

```bash
# 1. Installer Docker si ce n'est pas déjà fait
curl -fsSL https://get.docker.com | sh

# 2. Récupérer le projet
git clone https://github.com/barrage75/WarrantyPilot.git
cd WarrantyPilot

# 3. Créer le fichier .env avec des clés uniques
cat > .env <<EOF
WP_MODE=production
WP_ENV=production
WP_DOMAIN=warranty.votre-entreprise.fr
WP_PUBLIC_URL=https://warranty.votre-entreprise.fr
WP_COOKIE_SECURE=true
WP_JOURNAL_ANCHOR_KEY=$(openssl rand -hex 32)
WP_SECRET_KEY=$(openssl rand -hex 32)
WP_SETUP_KEY=$(openssl rand -hex 32)
EOF
chmod 600 .env
grep '^WP_SETUP_KEY=' .env

# 4. Lancer Warranty + HTTPS automatique (Caddy) + sauvegardes quotidiennes
docker compose up -d --build
```

Ouvrez `https://warranty.votre-entreprise.fr` dans votre navigateur : Caddy génère automatiquement le certificat HTTPS Let's Encrypt, et Warranty affiche l'écran **« Créer votre espace »** (utilisez la clé `WP_SETUP_KEY` affichée ci-dessus, puis retirez-la de `.env`).

### Mettre à jour
```bash
cd WarrantyPilot
git pull
docker compose up -d --build
```
Les migrations de base de données s'exécutent automatiquement au redémarrage du conteneur.

---

## Option 2 — En ligne sur un hébergeur simple (Fly.io ou Render)

### Avec Fly.io (`fly.toml`)
1. Installez l'outil Fly : `curl -L https://fly.io/install.sh | sh` puis `fly auth login`.
2. Créez l'application et son volume persistant (10 Go à Paris `cdg`) :
   ```bash
   fly apps create warranty-pilot
   fly volumes create warranty_data --region cdg --size 10
   ```
3. Configurez les secrets :
   ```bash
   fly secrets set \
     WP_JOURNAL_ANCHOR_KEY="$(openssl rand -hex 32)" \
     WP_SECRET_KEY="$(openssl rand -hex 32)" \
     WP_SETUP_KEY="$(openssl rand -hex 32)" \
     WP_PUBLIC_URL="https://warranty-pilot.fly.dev"
   ```
4. Déployez :
   ```bash
   fly deploy
   ```
5. Ouvrez `https://warranty-pilot.fly.dev`, créez votre espace avec `WP_SETUP_KEY`, puis retirez cette clé (`fly secrets unset WP_SETUP_KEY`).

### Avec Render (`render.yaml`)
1. Sur [render.com](https://render.com), cliquez sur **New → Blueprint** et sélectionnez le dépôt `barrage75/WarrantyPilot`.
2. Render lit `render.yaml`, crée le disque persistant `/data` et génère automatiquement `WP_JOURNAL_ANCHOR_KEY`, `WP_SECRET_KEY` et `WP_SETUP_KEY`.
3. Renseignez `WP_PUBLIC_URL` avec l'URL HTTPS attribuée par Render (ex. `https://warranty-pilot.onrender.com`), déployez, puis ouvrez l'URL pour créer votre espace avec `WP_SETUP_KEY`.

---

## Option 3 — Installation chez l'entreprise en un clic (PC ou serveur local)

### Sur Windows
1. Téléchargez le dossier du projet sur le PC ou le serveur de l'entreprise.
2. Faites un clic droit sur `install.ps1` → **Exécuter avec PowerShell** (ou dans PowerShell : `.\install.ps1`).
3. Le script vérifie/installe Docker Desktop, génère automatiquement les clés secrètes (`WP_JOURNAL_ANCHOR_KEY`, `WP_SECRET_KEY`, `WP_SETUP_KEY`) dans `.env`, démarre Warranty en mode production et ouvre votre navigateur sur `http://localhost:8080` pour créer votre espace entreprise.
4. Pour que Warranty redémarre tout seul après un redémarrage du PC, laissez cochée l'option **Start Docker Desktop when you sign in to your computer** dans Docker Desktop.

### Sur Linux ou macOS
```bash
./install.sh
```
Le script vérifie/installe Docker, génère `.env` (`chmod 600`) avec `WP_SETUP_KEY`, démarre Warranty en mode production avec redémarrage automatique (`restart: unless-stopped`) et ouvre `http://localhost:8080` sur l'écran **« Créer votre espace »**.

> **Accès depuis le réseau local de l'entreprise** : les cookies de session de production exigent HTTPS sur une adresse autre que `localhost`. Pour exposer Warranty sur le réseau local, placez Caddy en façade avec HTTPS (voir Option 1) plutôt que de l'exposer en HTTP sur une IP réseau.

## IA locale sans clé API (Ollama, facultatif)

Sans `MISTRAL_API_KEY`, Warranty peut utiliser un modèle local pour compléter la
classification des e-mails et reformuler les réponses du chat. Les règles
prioritaires et contrôles des e-mails restent en place ; Ollama ne remplace ni
l'OCR Mistral ni le moteur de décisions de garantie.

Avec Docker Compose, ajoutez ces lignes à `.env` :

```dotenv
WP_OLLAMA_URL=http://ollama:11434
WP_OLLAMA_MODEL=qwen2.5:0.5b
```

```bash
docker compose --profile ollama up -d ollama
docker compose --profile ollama exec ollama ollama pull qwen2.5:0.5b
docker compose --profile ollama up -d --build
```

Pour l'installation locale (option 3), utilisez `docker compose -f docker-compose.local.yml`
à la place de `docker compose` dans les trois commandes. Le profil est désactivé
par défaut, les modèles sont conservés dans un volume et aucun port Ollama
n'est publié. Prévoyez de la RAM et du disque supplémentaires pour le modèle.

Sans Docker, installez et démarrez Ollama avec `OLLAMA_NO_CLOUD=1 ollama serve`,
chargez le modèle avec `ollama pull qwen2.5:0.5b`, puis définissez
`WP_OLLAMA_URL=http://localhost:11434` et `WP_OLLAMA_MODEL=qwen2.5:0.5b`
dans l'environnement de Warranty ou son `.env`. Utilisez un serveur Ollama
de confiance sur le réseau privé et un modèle local : le texte à classifier
est transmis à ce serveur.

Dans **Réglages → Intelligence artificielle**, le bouton **Tester Ollama**
envoie un exemple au modèle configuré. Si le modèle est absent ou le serveur
injoignable, le test affiche une erreur et le chat conserve la réponse d'origine ;
la classification revient aux règles locales. Pour désactiver Ollama, retirez
les deux variables, redémarrez Warranty et, avec Compose, arrêtez le service
avec `docker compose --profile ollama stop ollama`.

---

## Sauvegardes et restauration

### Sauvegarde automatique quotidienne
Les fichiers `docker-compose.yml` et `docker-compose.local.yml` incluent un service `backup` qui crée automatiquement une archive compressée chaque jour dans `/data/backups/` et conserve les **14 dernières archives** (configurable via `WP_BACKUP_RETENTION` et `WP_BACKUP_INTERVAL_SECONDS`).
L'archive couvre la base, le journal, le suivi et les captures navigateur. Sauvegardez également le reste du volume, notamment `/data/documents/` et les Maildir si vous les utilisez.

Dans les commandes suivantes, utilisez `docker compose -f docker-compose.local.yml` à la place de `docker compose` pour une installation locale.

### Sauvegarde manuelle
```bash
# Serveur en ligne
docker compose exec app python -m app.core.backup create --browser-dir /data/browser

# Installation locale entreprise
docker compose -f docker-compose.local.yml exec app python -m app.core.backup create --browser-dir /data/browser
```

### Lister les sauvegardes disponibles
```bash
docker compose exec app python -m app.core.backup list
```

### Copier une sauvegarde hors du serveur (recommandé)
```bash
docker compose cp app:/data/backups ./mes-sauvegardes
```
Conservez également une copie sécurisée de votre fichier `.env` (en particulier `WP_JOURNAL_ANCHOR_KEY`), indispensable pour vérifier le journal après restauration.

### Restaurer une sauvegarde et vérifier le journal
La commande `restore` vérifie l'empreinte SHA-256 de chaque fichier et contrôle **l'intégrité complète de la chaîne du journal et de ses ancres** avant et après restauration :

```bash
# 1. Arrêter le service web et les sauvegardes automatiques avant de remplacer les fichiers
docker compose stop app backup

# 2. Restaurer et vérifier automatiquement le journal
docker compose run --rm --no-deps --entrypoint python app -m app.core.backup restore /data/backups/warranty-backup-YYYYMMDD-HHMMSS.tar.gz --browser-dir /data/browser

# 3. Redémarrer
docker compose start app backup
```

Pour simplement vérifier une archive sans rien modifier :
```bash
docker compose exec app python -m app.core.backup verify /data/backups/warranty-backup-YYYYMMDD-HHMMSS.tar.gz
```

---

## Sécurité en production

- **Refus des clés de démonstration** : en mode production, Warranty exige une clé du journal privée (32 caractères min.), refuse les valeurs de démo de `WP_SECRET_KEY` et refuse une base de démonstration. `WP_SETUP_KEY` (32 caractères min.) est nécessaire au premier lancement uniquement. Utilisez une clé privée de 32 caractères min. pour `WP_SECRET_KEY` si vous enregistrez des identifiants de messagerie.
- **CORS et hôtes autorisés** : dérivés automatiquement de `WP_DOMAIN` et `WP_PUBLIC_URL`.
- **Cookies sécurisés** : `HttpOnly`, `SameSite=Strict`, et `Secure` activé par défaut en production (`WP_COOKIE_SECURE=true`).
- **En-têtes de sécurité** : `X-Content-Type-Options`, `X-Frame-Options`, `Referrer-Policy`, `Permissions-Policy`, `Content-Security-Policy` et `Strict-Transport-Security` (en HTTPS) sont envoyés automatiquement.
- **Utilisateur non-root** : le conteneur tourne sous l'utilisateur dédié `warrantypilot` (UID 10001).

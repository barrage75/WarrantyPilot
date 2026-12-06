<div align="center">

<img src="docs/images/banner.svg" alt="Warranty — L'agent IA qui transforme les garanties oubliées en économies" width="900"/>

<br/><br/>

[![CI](https://github.com/barrage75/WarrantyPilot/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/barrage75/WarrantyPilot/actions/workflows/ci.yml)
![Python 3.12](https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-009688?logo=fastapi&logoColor=white)
![React 19](https://img.shields.io/badge/React-19-61DAFB?logo=react&logoColor=black)
![TypeScript](https://img.shields.io/badge/TypeScript-3178C6?logo=typescript&logoColor=white)
![Docker · Windows · macOS · Linux](https://img.shields.io/badge/Docker%20%C2%B7%20Win%20%C2%B7%20macOS%20%C2%B7%20Linux-pr%C3%AAt-111111)

**Warranty** repère l'équipement en panne, retrouve sa facture, vérifie la couverture garantie et accompagne l'ouverture du dossier chez le fabricant — tout en vous laissant toujours la décision finale.

[**Vidéo de démo**](#vidéo-de-démo) · [**Aperçu**](#aperçu) · [**Lancer la démo**](#lancer-la-démo-en-5-minutes) · [**Déployer en entreprise**](#utiliser-warranty-en-entreprise) · [**Architecture**](#architecture) · [**Développement & tests**](#développement-et-tests)

<br/>

<img src="docs/images/accueil.png" alt="Accueil de Warranty (version bureau)" width="900"/>

</div>

---

## Vidéo de démo

<div align="center">

<a href="docs/demo/warranty-demo-en.mp4"><img src="docs/images/demo-video-poster.jpg" alt="Vidéo de démo de Warranty (1 min 09, en anglais)" width="900"/></a>

**[Regarder la vidéo (1 min 09, en anglais, voix off)](docs/demo/warranty-demo-en.mp4)**

</div>

Une salariée signale une panne en une phrase. L'agent identifie le PC, vérifie sur la facture que la panne est couverte, puis, après validation du responsable informatique, dépose la demande sur la reproduction locale du portail Dell et suit le dossier jusqu'à sa résolution. Ce sont de vrais enregistrements de l'application sur données fictives (Appelia) ; le portail Dell est une reproduction locale et la clôture côté Dell est simulée.

---

## Le problème

Les entreprises rachètent chaque année du matériel encore sous garantie : facture introuvable, durée constructeur mal connue, démarches trop longues. **Warranty centralise les preuves, calcule la couverture de façon déterministe et structure chaque dossier** de la facture jusqu'à la résolution.

## Fonctionnalités

| Fonction | En pratique |
|---|---|
| **Lecture de factures & OCR** | Extraction structurée depuis PDF texte, **Factur-X** (XML CII/UBL) et factures scannées ou photos (`JPG`/`PNG`) via **Tesseract local** (`fra+eng`) ou **Mistral OCR**, avec dépôt en masse (fichiers ou `.zip`) et provenance de chaque fait. |
| **Import du parc (CSV / Excel)** | Importation d'équipements et de collaborateurs depuis `.csv` ou `.xlsx` avec suggestion automatique de colonnes, aperçu ligne par ligne et dédoublonnage par numéro de série ou e-mail. |
| **Catalogue de 15 fabricants B2B** | Règles documentées pour les achats professionnels en France : Acer, Apple, ASUS, Brother, Canon, Cisco Meraki, Dell, Epson, HP, Jabra, Lenovo, Logitech, Microsoft, Poly et Samsung — plus vérification par numéro de série à la demande via les API **Dell TechDirect** et **Lenovo eSupport** (si configurées). |
| **Moteur de règles déterministe** | Calcule sans appel réseau un verdict par équipement (`couvert`, `probable`, `non couvert`, `hors garantie`, `à vérifier`) et rappelle les recours B2B (Code civil art. 1641–1649 et 1103). |
| **Signalement par chat ou e-mail** | Déclaration en langage naturel (« Mon casque Jabra ne marche plus ») dans le chat ou par e-mail (Maildir, **Gmail**, **Microsoft OAuth** ou **SMTP/IMAP**), avec IA facultative (`Mistral` > `Ollama` local > règles locales). |
| **Validation humaine & garde-fou d'achat** | Aucune soumission sans politique explicite ou validation humaine (avec délai d'annulation de 5 s). Alerte avant tout rachat d'un matériel encore couvert. |
| **Automatisation navigateur (démo)** | Pilotage Playwright (ou **H Company Holo** / `browser_use` en option) sur la reproduction locale du portail Dell, avec suivi automatique du dossier. |
| **Journal infalsifiable** | Piste d'audit append-only signée **HMAC** et ancrée périodiquement, vérifiable depuis l'interface. |
| **Espace production entreprise** | Mode `WP_MODE=production` isolé de la démo : assistant de premier lancement (`WP_SETUP_KEY`), comptes réels et rôles (Argon2), identifiants mail chiffrés (`WP_SECRET_KEY`), sauvegardes automatiques. |

---

## Comment ça marche

```mermaid
flowchart LR
    A["Panne signalée<br/>chat ou e-mail"] --> B["Équipement<br/>identifié"]
    B --> C["Facture & preuves<br/>PDF · Factur-X · OCR"]
    C --> D["Moteur de règles<br/>& catalogue B2B"]
    D --> E{"Validation<br/>humaine"}
    E -->|accord| F["Dossier ouvert<br/>e-mail ou portail"]
    E -->|annulé| X["Aucun envoi"]
    F --> G["Suivi<br/>des échanges"]
    G --> H["Résolu<br/>économie tracée"]
```

---

## Aperçu

<table>
  <tr>
    <td width="50%"><img src="docs/images/parc.png" alt="Parc d'équipements"/><p align="center"><b>Parc</b> : 230 équipements suivis, import CSV/Excel et répartition des garanties</p></td>
    <td width="50%"><img src="docs/images/fabricants.png" alt="Catalogue des fabricants B2B"/><p align="center"><b>Fabricants</b> : 15 constructeurs B2B documentés (France) et liens portail</p></td>
  </tr>
  <tr>
    <td width="50%"><img src="docs/images/documents.png" alt="Documents et dépôt en masse"/><p align="center"><b>Documents</b> : PDF, Factur-X, photos JPG/PNG, dépôt en masse (.zip) et boîte mail</p></td>
    <td width="50%"><img src="docs/images/dossiers.png" alt="Liste des dossiers"/><p align="center"><b>Dossiers</b> : suivi des demandes de garantie et actions en attente</p></td>
  </tr>
  <tr>
    <td width="50%"><img src="docs/images/dashboard.png" alt="Tableau de bord"/><p align="center"><b>Tableau de bord</b> : rapport d'économies, export CSV et échéances proches</p></td>
    <td width="50%"><img src="docs/images/journal.png" alt="Journal intègre"/><p align="center"><b>Journal</b> : piste d'audit signée HMAC et vérifiable</p></td>
  </tr>
</table>

<p align="center">
  <img src="docs/images/mobile-accueil.png" alt="Interface mobile de Warranty" width="260"/><br/>
  <sub>Interface Bento responsive (bureau et mobile), disponible en français et en anglais, avec recherche rapide <kbd>⌘K</kbd> / <kbd>Ctrl</kbd>+<kbd>K</kbd>.</sub>
</p>

---

## Lancer la démo en 5 minutes

> La démo tourne **entièrement en local** sur des données fictives (l'entreprise *Appelia*).
> Le portail Dell et le serveur SMTP sont des **reproductions locales** : aucun fabricant réel n'est contacté et aucun vrai e-mail n'est envoyé.

### Windows

1. [Téléchargez le ZIP du projet](https://github.com/barrage75/WarrantyPilot/archive/refs/heads/main.zip) et extrayez-le.
2. Installez **uv** dans PowerShell :
   ```powershell
   powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
   ```
3. Installez **[Node.js LTS](https://nodejs.org/)**, puis rouvrez vos terminaux.
4. Double-cliquez sur **`demo.cmd`**.

### macOS / Linux

Installez [uv](https://docs.astral.sh/uv/) et Node.js LTS, puis :

```sh
sh demo.sh
```

### Après le démarrage

Le premier lancement télécharge Python 3.12, les dépendances et Chromium (2 à 5 minutes). Les lancements suivants prennent quelques secondes et ouvrent **http://127.0.0.1:5173**.

| Élément | Détail |
|---|---|
| **Connexion démo** | Choisir **Samy Benzeguir** (administrateur) ; n'importe quel mot de passe fonctionne en mode démo. |
| **Scénario guidé** | [`docs/demo/SCRIPT_3MIN.md`](docs/demo/SCRIPT_3MIN.md) |
| **Arrêter** | <kbd>Ctrl</kbd>+<kbd>C</kbd> dans le terminal. |

**Options utiles du lanceur**

| Commande | Effet |
|---|---|
| `demo.cmd --reset` / `sh demo.sh --reset` | Réinitialise la base de démo et le portail Dell local |
| `demo.cmd advance` / `sh demo.sh advance` | Fait avancer le dossier Dell local jusqu'à « Résolu » |
| `--skip-setup` | Ignore l'installation et les migrations après un premier lancement réussi |
| `--no-browser` | N'ouvre pas automatiquement le navigateur |

<details>
<summary><b>En cas de souci</b></summary>

- **Port occupé** (`8001`, `5173`, `2525` ou `8100`) : arrêtez le processus existant. Ne lancez pas `make dev` en parallèle de `demo.sh`.
- **Logs** : en cas d'erreur, consultez `runtime/logs/`.
- **Bibliothèques Chromium sous Linux** : `uv run --project backend playwright install-deps chromium`.
- **OCR local** : sans `tesseract-ocr` (`fra` + `eng`) ni `MISTRAL_API_KEY`, les factures scannées restent en état `pending_extraction` (voir [`backend/app/ingestion/README.md`](backend/app/ingestion/README.md)).

</details>

---

## Utiliser Warranty en entreprise

Warranty dispose d'un mode production (`WP_MODE=production`, base vide sans données Appelia, comptes réels) déployable de trois façons :

- **Serveur VPS (OVH, Hetzner, Scaleway)** : `docker compose up -d --build` avec HTTPS automatique via Caddy et sauvegardes quotidiennes.
- **Hébergeur managé** : fichiers prêts à l'emploi [`fly.toml`](fly.toml) (Fly.io) et [`render.yaml`](render.yaml) (Render).
- **Installation locale sur PC ou serveur interne** : [`install.ps1`](install.ps1) (Windows) ou [`install.sh`](install.sh) (Linux / macOS).

Consultez le **[guide de déploiement complet](docs/DEPLOY.md)** et la **[procédure d'espace production](docs/PRODUCTION_WORKSPACE.md)**.

---

## Architecture

```mermaid
flowchart LR
    UI["Interface Web<br/>React 19 · Vite<br/>:5173"] -->|/api| API["API Backend<br/>FastAPI · SQLite<br/>:8001"]
    API --> OCR["Ingestion<br/>Factur-X · Tesseract · Mistral"]
    API --> MAIL["Messagerie<br/>SMTP local :2525<br/>ou Gmail / MS / IMAP"]
    API -->|Playwright| DELL["Portail Dell<br/>reproduction démo<br/>:8100"]
```

### Stack technique

| Couche | Technologies |
|---|---|
| **Frontend** | React 19, TypeScript, Vite 6, Tailwind CSS v4, TanStack Query, React Router 7, Radix UI, i18next (FR/EN), cmdk, Motion, Sonner, lucide-react |
| **Backend** | Python 3.12, FastAPI, SQLAlchemy 2, Pydantic v2, Alembic, SQLite, Argon2, Cryptography |
| **Documents & import** | `factur-x`, `pdfplumber`, `pypdf`, `pypdfium2`, `pytesseract` (Tesseract `fra+eng`), `openpyxl` (XLSX), `mistralai` (facultatif) |
| **IA & navigateur (facultatif)** | Mistral AI ou Ollama local (chat/classification), Playwright Chromium (+ H Company Holo / `browser_use` sur portail reproduit) |
| **Tests & qualité** | `pytest`, `mypy --strict`, `ruff`, `Vitest`, `Playwright` (E2E), GitHub Actions |
| **Déploiement** | Docker, Caddy (HTTPS), Fly.io (`fly.toml`), Render (`render.yaml`), `install.sh` / `install.ps1` |

<details>
<summary><b>Structure du dépôt</b></summary>

```text
backend/                 API FastAPI, règles, ingestion, actions, suivi
  app/api/               routeurs FastAPI, authentification, sécurité
  app/core/              orchestrateur, politique d'envoi, journal HMAC, workspaces
  app/ingestion/         Factur-X, PDF texte, OCR Tesseract/Mistral, import CSV/XLSX
  app/rules/             moteur déterministe et catalogue YAML (15 fabricants B2B)
  app/actions/           e-mail (SMTP/IMAP/Gmail/Microsoft) et navigateur Playwright
  app/followup/          suivi des dossiers fabricant
  app/intake/            relevé de boîte mail et classification
  app/purchase_guard/    garde-fou d'achat
frontend/                interface React 19 (Bento), tests Vitest et E2E Playwright
repro/dell/              reproduction locale du portail Dell (démo et tests P0)
data/appelia/            jeu de données synthétique de démonstration
docker/                  configuration Docker / Caddy pour la production
scripts/                 lanceur de démo multiplateforme (demo.py)
docs/                    architecture, API, base de données, déploiement, sécurité, démo
install.sh / install.ps1 installateurs locaux Docker (Linux/macOS et Windows)
```

</details>

---

## Développement et tests

```sh
cp .env.example .env
uv python install 3.12
mkdir -p runtime
make setup
make dev          # API :8001, SMTP local :2525, interface :5173
```

Commandes de vérification :

```sh
make test            # tests unitaires et d'intégration backend (hors P0)
make p0              # lance la reproduction Dell locale + tests P0 end-to-end
make lint            # ruff check/format (backend) + eslint (frontend)
make typecheck       # mypy --strict (backend) + tsc --noEmit (frontend)
make frontend-build  # build de production Vite
make openapi         # régénère le schéma OpenAPI et les types TypeScript
cd frontend && npm test      # tests unitaires Vitest
cd frontend && npm run test:e2e  # tests E2E Playwright
```

> Remplacez `WP_JOURNAL_ANCHOR_KEY` et `WP_SECRET_KEY` dans `.env` avant tout usage réel. Ne committez jamais `.env`.

---

## État du projet et limites connues

La démo affiche un badge sur chaque source pour ne jamais masquer ce qui est simulé :

| Badge | Signification |
|---|---|
| **Réel** | Exécuté par le code sans simulation : lecture PDF/Factur-X/OCR, import CSV/XLSX, moteur de règles, catalogue B2B, validation humaine, journal HMAC, comptes production. |
| **Reproduction locale** | Exécuté réellement contre une cible locale de test en démo : serveur SMTP local (`:2525`) et copie locale du portail Dell (`:8100`). |
| **Simulé** | Données fictives de démonstration (*Appelia*, colis de remplacement). |

**Limites actuelles**

- **Envoi fabricant en production** : aucun dépôt automatique n'est effectué sur de vrais portails constructeurs ; les demandes fabricant et bailleur restent guidées/manuelles.
- **Vérification par numéro de série** : les appels API fabricant (Dell TechDirect, Lenovo eSupport) nécessitent vos propres identifiants API dans `.env` et sont déclenchés uniquement à la demande.
- **Messagerie en production** : l'envoi automatique vers un revendeur exige une configuration mail explicite (Gmail, Microsoft OAuth ou SMTP/IMAP) et une validation humaine.
- **Licence** : aucun fichier `LICENSE` n'est actuellement présent dans le dépôt.

---

## Documentation

| Document | Contenu |
|---|---|
| [Déploiement](docs/DEPLOY.md) · [Espace production](docs/PRODUCTION_WORKSPACE.md) | Installer Warranty en production (VPS, Fly.io, Render, local) |
| [Architecture](docs/ARCHITECTURE.md) | Composants et frontières de confiance |
| [API](docs/API_DOCUMENTATION.md) | Points d'entrée (Swagger sur `/docs`) |
| [Base de données](docs/DATABASE.md) | Schéma SQLite et migrations Alembic |
| [Sécurité](docs/SECURITY.md) · [Audit](docs/audit/AUDIT_SECURITE.md) | Modèle de menace et audit de sécurité |
| [Moteur de règles](backend/app/rules/README.md) · [Ingestion & OCR](backend/app/ingestion/README.md) | Détails techniques règles B2B et extraction documentaire |
| [Design system](docs/design/DESIGN_SYSTEM.md) | Composants de l'interface Bento |
| [Démo](docs/demo/SCRIPT_3MIN.md) · [Runbook](docs/demo/RUNBOOK.md) · [Pitch](docs/demo/PITCH.md) | Préparer une démonstration |
| [Contribuer](docs/CONTRIBUTING.md) · [Propriété](OWNERSHIP.md) · [Décisions](DECISIONS.md) · [Changelog](CHANGELOG.md) | Gouvernance et historique |

---

<div align="center">
<sub>Warranty · démonstration locale sur données fictives · mode production isolé</sub>
</div>

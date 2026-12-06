# Ingestion documentaire et import de données (Lot D)

- `fields.py` : noms canoniques des faits.
- `facturx.py` : extraction réelle du XML Factur-X embarqué, CII ou UBL ;
  analyse XML durcie, provenance structurée et recherche de signaux suspects.
- `text_invoice.py` : extraction locale déterministe des factures PDF texte libellées.
- `local_ocr.py` : OCR local réel via Tesseract (`pytesseract`, rendu PDF via `pypdfium2`,
  langues `fra+eng`) pour factures scannées (PDF image) et photos (`JPG`/`PNG`), avec
  provenance (page, zone `[zone:x,y,w,h]`, extrait) et score de confiance réel par mot.
  Enregistre le contrôle `ocr` dans le préflight (`/api/demo/preflight`).
- `mistral_client.py` et `pdf_llm.py` : OCR (PDF, JPG, PNG) puis extraction JSON avec le SDK
  Mistral lorsque `MISTRAL_API_KEY` est présente ; séparation des instructions et des données
  non fiables, validation des citations.
- `tabular.py` : import du parc (équipements) et des personnes depuis CSV et Excel (`.xlsx`),
  suggestion automatique des colonnes, aperçu avec validation ligne par ligne, dédoublonnage
  par numéro de série ou e-mail, et modèles CSV téléchargeables.
- `controls/` : plausibilité, dédoublonnage, signaux suspects et rapprochement
  avec l'inventaire, sans modifier les faits d'origine.

## Installation de l'OCR local (Tesseract `fra+eng`)

Sans `MISTRAL_API_KEY`, les factures scannées (PDF image) et photos (`JPG`/`PNG`) utilisent
Tesseract en local. Si ni Tesseract ni `MISTRAL_API_KEY` ne sont disponibles, les documents
scannés sont enregistrés en état `pending_extraction` (aucun faux succès).

### Linux (Debian / Ubuntu)

```bash
sudo apt-get update
sudo apt-get install -y tesseract-ocr tesseract-ocr-fra tesseract-ocr-eng
# Optionnel : pour pré-traiter des PDF scannés en ligne de commande
sudo apt-get install -y ocrmypdf
```

### macOS (Homebrew)

```bash
brew install tesseract tesseract-lang
# Optionnel :
brew install ocrmypdf
```

### Windows

1. Installer Tesseract depuis le paquet UB-Mannheim (`winget install UB-Mannheim.TesseractOCR`
   ou installateur officiel) en cochant le pack de langue **French (`fra`)** et **English (`eng`)**.
2. Ajouter `C:\Program Files\Tesseract-OCR` à la variable d'environnement `PATH`.
3. Vérifier dans un terminal : `tesseract --list-langs` (doit afficher `eng` et `fra`).

### Vérification dans Warranty

- Préflight : `GET /api/demo/preflight` (contrôle `ocr`).
- Statut OCR détaillé : `GET /api/import/ocr/status`.
- Pour utiliser Mistral OCR à la place de Tesseract local, définir `MISTRAL_API_KEY` dans `.env`.

## Signaux suspects

`SuspicionReport.suspicious` est destiné au paramètre `suspicious_signal` de
`app/core/policy.py`, qui empêche l'envoi automatique lorsqu'il est vrai.
Les extracteurs exposent les signaux via le fait `security.suspicious` ; le
passage à la politique reste à effectuer par l'appelant. Ces signaux sont des
heuristiques, pas une preuve de fraude. L'écart texte/OCR exige par défaut au
moins trois mots significatifs distincts manquants et 20 % des mots significatifs
distincts de la page ; ces deux seuils sont configurables.

# Lot L4b — adaptateur navigateur (`browser_portal`)

`BrowserPortalAdapter` implémente `ActionAdapter` pour `Channel.BROWSER_PORTAL` et dépose la
demande de réparation sur la **reproduction locale Dell** (`repro/dell`). Badge : `reproduction`.

- Liste blanche codée en dur : `127.0.0.1:8100` et `localhost:8100` uniquement (origines de test
  loopback acceptées seulement si `test_mode`). Toute navigation hors liste (redirection, clic,
  popup) arrête l'action : `failure`, `error="url_not_allowed"`. Chromium est en plus lancé avec
  `--host-resolver-rules` qui empêche de résoudre tout nom autre que le loopback.
- Moteurs (`BrowserDriver`) : `ScriptedPlaywrightDriver` (sélecteurs, CI), `HCompanyDriver`
  (boucle Holo via l'API Models H Company), `BrowserUseDriver` (Browser Use 1.0 via CDP).
  Réglage `WP_BROWSER_ENGINE` = `scripted|hcompany|browser_use` ; repli scripté si
  `WP_BROWSER_FALLBACK_TO_SCRIPTED=true` (défaut) après un échec propre au moteur IA, journalisé.
- Le numéro de dossier est toujours lu sur la page de confirmation, jamais sur la réponse d'un agent.
- Idempotence : registre SQLite local (rejoue la preuve) + `requestToken` dérivé de `case_id`
  (la reproduction déduplique une resoumission après timeout).
- Données : `payload["portal_claim"]` (voir `claim.py`) ; identifiants = compte de démo de la
  reproduction (`*@reproduction.local`), refus sinon.
- Preuve JSON : `case_number`, `url`, `screenshot_path` (PNG), `captured_at`, `engine`.
- Progression : `on_step(text, screenshot_path)` (sync ou async).

Playwright est une dépendance du backend. Installez le navigateur avec
`uv run playwright install chromium`. Localement :
`uv run --project backend pytest backend/tests/unit/actions/browser`.

## Holo : démo Dell et préparation ASUS

Le lanceur `demo.sh` garde le moteur scripté pour une démo reproductible. Pour essayer Holo,
préparez la démo (`make setup`, puis `uv run --project backend playwright install chromium`),
lancez `uv run --project repro/dell python -m dell_repro` dans un terminal, puis exportez
`HCOMPANY_API_KEY` et lancez `WP_BROWSER_ENGINE=hcompany make dev` dans un autre.
Après validation humaine du dossier, le backend se connecte localement au compte fictif : le
mot de passe ne part pas chez H Company. Holo remplit le formulaire ; le backend vérifie chaque
champ avant d'envoyer et lit le numéro sur la vraie page de confirmation de la reproduction.
Sans clé ou si l'API échoue, Holo est indisponible et le moteur scripté peut traiter la démo
(désactivez le repli avec `WP_BROWSER_FALLBACK_TO_SCRIPTED=false`). Si Holo ne termine pas
le formulaire dans son budget, il n'envoie rien : le journal garde la dernière capture et
le dossier passe en prise en main manuelle.

Pour préparer la première étape du [formulaire RMA ASUS](https://rma.asus.com/fr/info/sn)
référencé au catalogue, exportez la même clé et lancez, depuis `backend` :

```sh
uv run python -m app.actions.browser.prepare_asus --lang fr
```

Saisissez le numéro de série quand le terminal le demande. Le navigateur visite uniquement
l'origine ASUS RMA et se met hors ligne avant le remplissage. Holo reçoit une capture publique
et un marqueur, jamais le numéro de série. Le résultat est une capture locale ; aucune
demande ni vérification du numéro n'est envoyée. L'opérateur ouvre le portail ASUS lui-même
pour confirmer le numéro et poursuivre avec son compte si nécessaire. Ce mode ne change
pas le parcours manuel des dossiers de production.

Références H Company : [Chat Completions](https://hub.hcompany.ai/models-api/chat-completions),
[Function calling](https://hub.hcompany.ai/models-api/build-an-agent/function-calling) et
[Core concepts](https://hub.hcompany.ai/models-api/build-an-agent/core-concepts).
`holo4-27b` utilise l'API Models à `https://api.hcompany.ai/v1/chat/completions` avec un jeton
Bearer, les outils natifs et des captures PNG encodées en data URI. Le service accepte jusqu'à
5 images par requête (3 conservées selon la recommandation) ; les coordonnées sont normalisées
sur 1000 et le pilote plafonne la réponse à 4096 jetons (maximum du modèle : 16 384).

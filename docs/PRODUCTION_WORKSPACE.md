# Créer un espace Warranty en production

Warranty ouvre un espace pour une seule entreprise par installation. Ne
réutilisez pas la base ni les dossiers de la démo : par défaut, la production
utilise `runtime/production/` et démarre sans données Appelia.

Depuis la racine du dépôt, générez trois secrets distincts et conservez-les dans
votre gestionnaire de secrets. Adaptez le nom d'hôte à votre installation :

```sh
export WP_MODE=production
export WP_ENV=production
export WP_JOURNAL_ANCHOR_KEY="$(openssl rand -hex 32)"
export WP_SETUP_KEY="$(openssl rand -hex 32)"
# Chiffre les mots de passe des boîtes e-mail ; sans elle, la messagerie est désactivée.
export WP_SECRET_KEY="$(openssl rand -hex 32)"
export WP_TRUSTED_HOSTS='["warranty.votre-domaine.fr"]'
export WP_CORS_ORIGINS='["https://warranty.votre-domaine.fr"]'
# Facultatif au démarrage ; l'expéditeur de production vient du contact ou de la boîte configurée.
export WP_EMAIL_SENDER='warranty@votre-domaine.fr'
mkdir -p runtime/production
uv sync --project backend --locked
uv run --project backend alembic -c backend/alembic.ini upgrade head
uv run --project backend uvicorn app.api.main:app --host 127.0.0.1 --port 8001
```

Construisez le frontend avec `npm ci && npm run build` dans `frontend/`. Servez
`frontend/dist` via votre proxy HTTPS sur le nom d'hôte indiqué, avec repli sur
`index.html` pour les pages et transfert de `/api/` vers le port 8001. Conservez
l'en-tête `Host` externe et n'exposez pas le port de l'API sur Internet.
Les cookies de session de production exigent HTTPS.

Ouvrez l'URL HTTPS et renseignez le nom de l'entreprise, son domaine de messagerie,
le SIREN facultatif, le premier administrateur et `WP_SETUP_KEY`. Seul le premier
accès utilise la clé d'installation : retirez-la de l'environnement après la
création, mais conservez la clé du journal pour les redémarrages. N'exécutez
pas `make seed` ni `demo.sh` sur cette installation.

Dans **Mon compte**, un administrateur peut créer un compte (sans invitation
par e-mail), changer son rôle ou le désactiver. Transmettez le mot de passe
initial séparément par un canal sûr. Un changement de mot de passe, de rôle
ou d'état ferme les sessions concernées.

Le relevé des e-mails lit un vrai Maildir configuré avec `WP_INTAKE_MAILDIR`
(par défaut `runtime/production/inbox`). Configurez votre serveur de messagerie
pour y déposer les messages, avec vérification des expéditeurs en amont ;
le filtre Warranty vérifie le domaine déclaré, pas l'authenticité du message.
Le téléversement de documents fonctionne sans messagerie.

Les demandes fabricant et bailleur sont manuelles : le portail Dell et le SMTP
de démonstration ne sont pas lancés. L'envoi au revendeur nécessite les variables
`WP_GMAIL_CLIENT_ID`, `WP_GMAIL_CLIENT_SECRET`, `WP_GMAIL_REFRESH_TOKEN`,
`WP_GMAIL_LABEL_ID` et `WP_EMAIL_SENDER`, un revendeur lié à l'équipement et
un destinataire autorisé dans les réglages. Sans canal configuré, aucun dépôt
n'est simulé. Tout envoi en production est soumis à validation humaine.

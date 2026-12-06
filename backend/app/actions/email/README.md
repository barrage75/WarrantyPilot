# Boîte e-mail de Warranty

Par défaut, la démo Appelia conserve SMTP local et Maildir. Dans **Réglages →
Boîte e-mail**, un administrateur peut configurer deux connexions chiffrées
(STARTTLS ou SSL/TLS), tester séparément leur authentification et leur accès au
dossier IMAP, puis lancer une relève. Le test ne transmet aucun e-mail.

Pour une utilisation réelle, configurez `WP_MODE=production`, un
`WP_SECRET_KEY` aléatoire d'au moins 32 caractères et l'espace entreprise.
Utilisez HTTPS hors développement. La clé publique
par défaut est admise uniquement pour la démo en développement. Changer la clé
nécessite de saisir de nouveau les deux mots de passe enregistrés.

Configurez l'expéditeur autorisé par le serveur, les adresses réelles des
fournisseurs liés aux équipements et la liste blanche d'e-mails. Pour les
canaux fabricant et bailleur, configurez respectivement
`WP_EMAIL_MANUFACTURER_RECIPIENTS` (objet JSON, clés de marque minuscules) et
`WP_EMAIL_LESSOR_RECIPIENT`. En mode `WP_MODE=production`, la signature provient
de l'espace entreprise. Son adresse de contact est l'expéditeur par défaut ;
une adresse SMTP explicitement configurée doit appartenir au même domaine.
L'opérateur doit valider chaque envoi réel. Les factures liées (ou les contrats
liés pour le bailleur) sont jointes
seulement si les fichiers sont disponibles, non mis en quarantaine et conformes
à leur empreinte. Une tentative dont l'issue SMTP est inconnue est bloquée
pour vérification humaine, jamais renvoyée à l'aveugle.

## Variables d'environnement

Les réglages enregistrés dans l'interface priment sur `WP_MAIL_CONFIG`, qui
peut contenir un objet JSON ou des variables imbriquées :

| Paramètre | Exemple sans identifiants |
| --- | --- |
| `WP_MAIL_CONFIG__SMTP__HOST` / `__PORT` / `__SECURITY` | `smtp.gmail.com` / `587` / `starttls` |
| `WP_MAIL_CONFIG__IMAP__HOST` / `__PORT` / `__SECURITY` | `imap.gmail.com` / `993` / `ssl` |
| `WP_MAIL_CONFIG__SMTP__USERNAME`, `WP_MAIL_CONFIG__IMAP__USERNAME` | Adresse de la boîte |
| `WP_MAIL_CONFIG__SMTP_PASSWORD`, `WP_MAIL_CONFIG__IMAP_PASSWORD` | Mots de passe d'application si le fournisseur les exige |
| `WP_MAIL_CONFIG__SENDER`, `WP_MAIL_CONFIG__FOLDER`, `WP_MAIL_CONFIG__INTERVAL_SECONDS` | Expéditeur, `INBOX`, `300` (ou `0` pour désactiver la relève périodique) |

Pour Microsoft 365 / Outlook quand l'authentification par mot de passe est
désactivée, provisionnez un jeton de renouvellement délégué avec
`offline_access`, `SMTP.Send` et `IMAP.AccessAsUser.All`, puis renseignez
`WP_MAIL_MICROSOFT__TENANT`, `WP_MAIL_MICROSOFT__CLIENT_ID`,
`WP_MAIL_MICROSOFT__REFRESH_TOKEN` et, pour une application confidentielle,
`WP_MAIL_MICROSOFT__CLIENT_SECRET`. Activez SMTP AUTH et IMAP sur la boîte.
Cette configuration OAuth se gère dans l'environnement, pas dans le formulaire
de mots de passe. Les paramètres existants `WP_GMAIL_CLIENT_ID`,
`WP_GMAIL_CLIENT_SECRET`, `WP_GMAIL_REFRESH_TOKEN` et `WP_GMAIL_LABEL_ID`
restent pris en charge si SMTP/IMAP n'est pas configuré.

Utilisez un dossier dédié avec une règle de routage et le filtrage de votre
fournisseur. Warranty lit par lots de 25 messages de moins de 16 Mio. Les
messages sont marqués après enregistrement durable : mot-clé
`WarrantyPilotProcessed` si possible, sinon `\\Seen` (seuls les non-lus
sont alors relevés). Le journal existant dédoublonne par `Message-ID`.
Une réponse doit référencer un envoi et provenir du domaine de son destinataire.
Hors démo, un signalement doit provenir de l'adresse enregistrée d'un employé du
domaine de l'espace entreprise. Un
échec SPF, DKIM ou DMARC dans `Authentication-Results` entraîne un rejet.
Ces contrôles ne prouvent pas l'identité : configurez le serveur de réception
pour vérifier ces protocoles et supprimer les en-têtes d'authentification
externes non fiables. Sans verdict du serveur, seul le contrôle de domaine
s'applique.

Pour essayer en local : `./demo.sh`, puis **Réglages → Boîte e-mail**.
Sans compte configuré, aucun e-mail réel n'est envoyé. Pour les tests réseau :
`cd backend && uv run pytest tests/integration/test_real_mail.py`.

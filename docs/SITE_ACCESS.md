# Comptes du cockpit par établissement

Les instances créées avec `create_app(live=store, site_root=directory)` exigent désormais un compte, y compris pour la santé du service. Provisionner les comptes et adapter la supervision avant la mise à jour. Sans compte, aucun accès métier. Aucun compte par défaut.

| Profil | Droits |
|---|---|
| reader | Consulter l’unité, le journal, les observations et les prévisions archivées. |
| operator | Droits de lecture, calculs, simulations, enregistrement des épisodes et décisions. |
| integration | Transmettre les observations réalisées et résultats, lire le reçu de résultat et l’état du service. Aucun droit de décision. |

Les droits couvrent tout l’établissement. Un administrateur système gère les comptes hors du cockpit. Utiliser une identité distincte par personne ou connecteur.

## Mise en service

Depuis la racine, avec les dépendances Python du projet, choisir le même répertoire et le même identifiant que le serveur.

```sh
export PYTHONPATH=src:.
python -m services.api.site_access create --root /srv/hospitalos --site demo-a --login alice --name "Alice Martin" --role operator
python -m services.api.site_access create --root /srv/hospitalos --site demo-a --login bob --name "Bob Martin" --role reader
```

Chaque commande affiche une seule fois un secret aléatoire. Utiliser un terminal privé et un gestionnaire de mots de passe. Le registre conserve une empreinte du secret. Servir le cockpit et son API sous une même origine HTTPS dédiée. Transmettre l’en-tête Authorization au seul service du site. Ne pas journaliser cet en-tête. Restreindre les droits du répertoire de comptes à l’administration et à la lecture par le service.

Le navigateur demande le nom de connexion et le secret via HTTP Basic. Le journal reprend le nom et le rôle vérifiés. Les anciennes signatures déclaratives restent historiques. Les comptes sont relus à chaque requête.

```sh
python -m services.api.site_access rotate --root /srv/hospitalos --site demo-a --login alice --name "Alice Martin" --role reader
python -m services.api.site_access revoke --root /srv/hospitalos --site demo-a --login bob
```

La rotation change le secret et conserve l’identité pour une même personne. Pour réattribuer un identifiant, révoquer puis recréer le compte. Sérialiser les opérations administratives. Une révocation s’applique aux requêtes suivantes. Elle n’efface pas les données déjà affichées ou exportées. Après restauration, réconcilier les comptes avec les révocations avant réouverture.

## Limites du prototype

HTTP Basic peut rester en mémoire dans le navigateur. Réserver cette version à des profils de navigateur individuels et fermer entièrement le profil après usage. Il manque une déconnexion applicative, l’expiration de session, le SSO hospitalier, le MFA et les droits par unité. Ne pas utiliser sur un poste partagé en soins.

Les démonstrations sans site, l’atelier Computer Use, les autres API et la release Nantes historique restent séparés. Ne pas les publier sous l’origine du site. L’option explicite `--synthetic-site-demo` désactive les comptes pour les essais fictifs locaux. Toujours utiliser un répertoire de démonstration distinct.

## Vérification Chromium sur données fictives

Utiliser un répertoire temporaire neuf. Avec les dépendances du projet, Playwright, Chromium et les dépendances web installées, lancer ces commandes dans trois terminaux depuis la racine. Remplacer le chemin par le même répertoire temporaire dans les deux commandes Python.

```sh
PYTHONPATH=src:. python web/dev/serve_demo_api.py --site test-access --site-root /tmp/test-access --port 8219
(cd web && HOSPITALOS_SITE_PORT=8219 npm run dev -- --port 5219 --strictPort)
TEST_SITE_ROOT=/tmp/test-access TEST_COCKPIT_URL=http://localhost:5219 PYTHONPATH=src:. python web/dev/check_site_access.py
```

Le test crée deux comptes temporaires, ouvre la page de connexion puis vérifie qu’une décision validée par Alice apparaît dans le journal de Bob en lecture seule. Les comptes sont supprimés à la fin. Le journal reste dans le répertoire de test. La variable CHROMIUM_PATH permet de choisir le navigateur.

Le bouton **Se connecter** ouvre la demande d’identification du navigateur. Le proxy doit transmettre `/api/login` à `/login` et servir le cockpit à la racine. Les appels directs à l’API doivent envoyer leur authentification dès la première requête.

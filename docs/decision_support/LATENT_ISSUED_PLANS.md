# Évaluer la décision livrée par le cockpit

Protocole du 29 novembre 2026. Les sites 2300 à 2331 reproduisent les 256 gardes de la revue. Les sites 2700 à 2731 forment une deuxième cohorte de 256 gardes synthétiques. La règle et les mesures ci-dessous sont fixées avant l’évaluation de cette deuxième cohorte.

## Décision évaluée

Pour chaque plan et chaque unité, intégrer la file sur l’horizon, en minutes-patients, puis soustraire le maintien dans le même futur simulé. Le plan passe en arbitrage si le surcroît moyen dépasse la tolérance de l’unité ou si la fréquence de dépassement excède la probabilité qu’elle accepte. Une égalité avec le seuil est admissible. En l’absence de tolérance déclarée, la marge et la probabilité acceptée valent zéro. Ces valeurs sont un choix conservateur du prototype. Une unité peut déclarer ses deux limites dans ses seuils avec `max_added_wait_patient_minutes` et `max_wait_exceedance_probability`.

À l’émission, retirer tout plan dont une action a déjà commencé. Parmi les plans encore exécutables qui respectent les limites de toutes les unités, retenir l’attente totale prévue la plus basse. Le maintien départage les ex æquo en sa faveur. Si un plan exécutable offre un gain strictement supérieur et exige un arbitrage, le cockpit présente ses effets et identifie séparément le plan applicable en attendant la décision humaine. Une émission dont tout l’horizon est écoulé reste consultable pour analyse.

## Mesures

Pour chaque garde, envoyer deux paquets à la route live, à la même heure, sans plans imposés, avec le générateur du cockpit actif. Un paquet fournit l’inventaire de bionettoyage. L’autre utilise le chemin historique de disponibilité immédiate. Les deux appliquent les mêmes limites par unité. L’horloge avance d’une seconde entre la décision et l’émission. Relire la réponse archivée par son identifiant. Seul le champ `selected_plan` de cette archive désigne le plan à évaluer. Un plan proposé pour arbitrage ne compte pas comme exécuté.

Chaque moteur dispose de 32 futurs prévisionnels. Comparer ses décisions au maintien avec quatre futurs d’évaluation appariés, sous le même état physique de bionettoyage pour les trois politiques. L’indicateur principal est le gain en minutes-patients par garde du menu avec inventaire face au menu automatique à disponibilité immédiate. Calculer aussi le gain face au maintien, le nombre d’actions, les arbitrages, les hausses d’attente réalisées par unité et les violations des limites prévisionnelles ou des horaires d’émission. Calculer les intervalles à 95 % par 3 000 rééchantillonnages des sites entiers, graine 9155. Publier les deux cohortes séparément. Aucun ajustement des poids ou des seuils à partir de ces résultats.

Un plan automatique sélectionné hors délai ou qui dépasse une limite prévisionnelle constitue un échec fonctionnel. Les effets dans les futurs d’évaluation sont rapportés indépendamment. Un avantage opérationnel synthétique exige que la borne basse de l’intervalle du gain soit positive sur la deuxième cohorte. Le résultat en établissement demande des observations prospectives.

## Reproduction

```bash
export PYTHONPATH=src:.
export OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 MKL_NUM_THREADS=1
python -m scripts.evaluate_latent_world --prepare-cockpit
python -m scripts.evaluate_latent_issued_plans --workers 4 --output /tmp/issued-plans.json --archive-dir /tmp/hospitalos-archives
```

L’option `--archive-dir` conserve les bases SQLite des émissions dans un nouveau sous-dossier. Les essais historiques d’ablation du modèle conservent leur menu fixé au temps de décision.

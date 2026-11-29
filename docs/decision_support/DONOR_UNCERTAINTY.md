# Incertitude de charge du donneur et prêt d’une IDE mobile

Le moteur réseau de `POST /hybrid/dynamics/shadow` évite en moyenne **55,17 minutes de charge non couverte** par rapport au maintien du renfort dans l’unité donneuse. Sur les douze sites synthétiques réservés au test, le gain est de **10,40 minutes** par rapport au choix fondé sur le seul receveur (IC à 95 % de 7,19 à 13,52). L’écart avec une règle simple tenant compte de la marge du donneur est de **2,55 minutes** (−0,53 à 5,41). Cette dernière comparaison laisse ouverte la question de la supériorité du modèle réseau.

| Politique | Gain réseau moyen par origine H4 (IC 95 %), minutes | Prêts | Prêts à perte nette | Minutes supplémentaires non couvertes chez le donneur par origine |
|---|---:|---:|---:|---:|
| Maintien dans l’unité donneuse | 0 | 0 | sans objet | 0 |
| Receveur seul | 44,78 (37,35 à 52,50) | 168 | 42/168 (25,0 %) | 62,75 |
| Marge donneur réglée en validation | 52,62 (47,50 à 57,87) | 88 | 2/88 (2,3 %) | 5,00 |
| Moteur réseau | 55,17 (48,74 à 61,60) | 120 | 10/120 (8,3 %) | 25,40 |
| Moteur réseau avec filtre de risque à 25 % | 54,45 (48,87 à 60,11) | 107 | 6/107 (5,6 %) | 17,42 |

Le déficit de couverture du donneur augmente lors de 42 des 120 prêts du moteur réseau. Dix de ces prêts augmentent également la charge non couverte de l’ensemble des unités. Le filtre limite la probabilité estimée d’une perte **nette sur les trois unités**. L’écart de gain moyen entre la variante filtrée et le moteur réseau vaut −0,72 minute par origine (−2,64 à 1,24). Le nombre de prêts baisse de 13. Sur les 192 origines, la perte nette survient dans 5,2 % des décisions réseau, contre 3,1 % des décisions avec filtre et 1,0 % des décisions avec la règle de marge.

## Expérience reproductible

Les trois ensembles ont des identités et des années distinctes. Le développement comprend 4 sites et 64 origines, la validation 6 sites et 96 origines, le test 12 sites et 192 origines. Chaque origine décrit quatre heures diurnes, trois unités, une IDE mobile confirmée et un receveur avec un patient en attente. Une réservation de bionettoyage à durée exacte détermine quand l’unique lit compatible peut se libérer. Les deux destinations B et C sont toujours proposées. Les temps de parcours sont compris entre zéro et une heure selon l’origine. La disponibilité de l’IDE est tirée une fois pour le service.

Chaque site bénéficie de 32 journées historiques locales, terminées avant la première origine. Le moteur sélectionne huit blocs synchrones quand les flux sont complets. Chaque site teste les seize combinaisons de quatre niveaux de tension, deux dispersions et deux unités receveuses. Les grilles de tension diffèrent entre développement, validation et test. En contexte volatil, un occupant initial de plus change la clé d’appariement publique du donneur. Le total de soins prescrits reste identique entre les deux dispersions. Le bruit de charge IDE vaut ±3 ou ±18 minutes avec équiprobabilité autour de la même moyenne. Cette expérience teste une dispersion apprenable à partir du recensement et de l’historique local. Sa portée concerne les sites déjà dotés d’un historique.

La règle du receveur utilise le gain marginal de son unité, calculé par l’API. La règle de marge reprend ce choix si la capacité horaire résiduelle du donneur dépasse ou atteint le seuil. Elle retranche aux minutes IDE stationnaires les soins connus et la plus élevée des quatre moyennes horaires de charge historique hors cohorte. La capacité stationnaire exclut l’IDE mobile par son identité. Six seuils étaient candidats. La validation a retenu −30 minutes en maximisant le gain réseau moyen. La politique de maintien conserve l’IDE dans son unité d’origine. Les trois scénarios partagent les mêmes engagements, présences et demandes futures pour une origine donnée.

Le compteur physique mesure, pour chaque unité et chaque métier, les minutes non couvertes, y compris l’attente et le travail d’admission. Il additionne les trois unités. Le coût est calculé **après** le choix de toutes les politiques, avec un flux aléatoire indépendant de l’historique. Les gains et intervalles incluent les 24 origines où l’on a masqué l’assiduité historique. Les politiques dépendantes d’une prévision y appliquent le maintien. La fréquence de ce défaut est imposée par le protocole. Les intervalles sont les quantiles 2,5 % et 97,5 % de 4 000 rééchantillonnages des douze sites, en conservant les données appariées au sein de chaque site. Ils portent sur ces scénarios synthétiques.

La probabilité de perte nette a été évaluée sur les deux destinations admissibles dans chacune des 168 origines renseignées. Sur 168 prévisions en régime calme, le Brier vaut 0,117. La fréquence de perte observée est de 31,55 % pour un risque moyen prévu de 34,15 %. Sur les 168 prévisions du régime volatil, les chiffres correspondants sont 0,136, 38,69 % et 40,63 %. Ces moyennes masquent les différences entre les deux destinations et le site. Le protocole n’établit ni une calibration en hôpital réel, ni la valeur ajoutée de la seule modélisation de la variance par rapport à une version qui ignorerait cet indice.

## Traçabilité

Le script appelle l’API shadow du moteur livré dans la révision `e043f6d`. Le premier passage a été effectué sur une copie isolée de cette révision. La revue a trouvé un défaut de diagnostic du moteur en cas d’absence du seul historique de présence du mobile. La révision de départ signalait alors un manque d’historique de charge dans six séries pourtant présentes. La campagne a été rejouée sur la version intégrée. Les champs de diagnostic des 24 replis identifient désormais le flux d’assiduité manquant. Une comparaison champ par champ confirme l’égalité des choix, coûts, risques et intervalles entre les deux exécutions. Le JSON contient les choix, les coûts de chaque plan par unité et les probabilités de perte pour chaque origine.

```bash
PYTHONPATH=src:. python -m pytest -q tests/decision_support/test_donor_uncertainty.py tests/decision_support/test_joint_history.py tests/decision_support/test_occupied_staffing_evaluation.py
PYTHONPATH=src:. python scripts/evaluate_donor_uncertainty.py --workers 3 --out docs/decision_support/DONOR_UNCERTAINTY_HOLDOUT.json
```

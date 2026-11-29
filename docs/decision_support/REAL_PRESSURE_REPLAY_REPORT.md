# HospitalOS · Rejeu de tensions sur données hospitalières réelles

**29 novembre 2026. Le modèle latent du cockpit reste à valider sur des gardes hospitalières réelles.** Nous avons pu exécuter un contrôle distinct sur le débordement horaire de 107 urgences québécoises. Nous avons aussi testé le programme qui exécutera le modèle HospitalOS sur site et séparera les prévisions des résultats observés.

## Résultats réellement mesurés

Du 8 au 27 novembre 2026, pour chacune des 20 dates, nous avons demandé si chaque urgence allait franchir le seuil de 100 % d’occupation sur civière dans les quatre heures suivantes. Un épisode commence quand deux relevés successifs passent de 100 % ou moins à strictement plus de 100 %. Un service déjà en débordement peut connaître un nouvel épisode après être repassé sous ce seuil ou à 100 %. La durée d’une fenêtre d’évaluation est de quatre heures.

| Mesure | Résultat |
|---|---:|
| Fenêtres possibles sur les 120 urgences répertoriées | 2 400 |
| Prévisions émises à partir de relevés exploitables | 2 140 |
| Fenêtres avec prévision et suivi complet | **2 122** |
| Nouveaux débordements / fenêtres entièrement sans débordement | **216 / 993** |
| Score de Brier du repère conditionnel / fréquence historique propre à l’urgence | **0,08094 / 0,08649** |
| Écart de Brier, intervalle descriptif à 95 % | **−0,00555** [−0,00773 à −0,00333] |
| Alertes émises avec un seuil à 50 % | **1 vraie, 0 fausse, 215 épisodes manqués** |
| Délai de l’unique alerte vraie jusqu’au relevé positif | **1 heure** |
| Première urgence correctement désignée dans une région avec incident | **57/143 (39,9 %)** |
| Première urgence et heure du premier relevé positif toutes deux exactes | **19/143 (13,3 %)** |

Les 1 906 fenêtres sans nouveau franchissement incluent les 993 fenêtres entièrement calmes. L’absence de fausse alerte doit être lue avec le rappel de **0,46 %**. La résolution horaire signifie qu’un franchissement peut avoir eu lieu entre deux relevés. Les vingt décisions par établissement sont concentrées autour des heures de publication de l’archive. La précision d’une alerte nocturne ou à une demi-heure particulière n’est pas établie.

**Deux épisodes illustrent le seuil d’alerte.** À Amos, le 14 novembre à 11 h, le repère estime à 52,1 % le risque de nouveau débordement sur quatre heures. Le relevé de midi franchit le seuil. À Gaspé, le 8 novembre à midi, le risque estimé est de 47,6 %. Aucune alerte n’est émise, et le relevé de 14 h montre un débordement. Heures locales selon l’horloge de l’archive.

## Comment le rejeu évite d’utiliser le futur

L’apprentissage utilise 145 358 fenêtres étiquetées des mêmes installations, dans la version du 31 octobre. La période de test est ultérieure. Il s’agit d’une généralisation dans le temps sur des sites déjà observés. Le protocole, les tranches d’occupation, les comparateurs, le seuil d’alerte et les dates ont été fixés au commit `f4c055f` avant le calcul.

Pour chaque date d’essai, le programme utilise **les octets de la version historique du jour**. Le registre public des mises en ligne confirme que chacune des 20 versions était déjà publiée à l’heure simulée de décision. Cette vérification établit la disponibilité de la copie publique. L’heure de saisie interne dans chaque urgence reste inconnue. Dans 1 903 des 2 122 fenêtres évaluées, le dernier relevé exploitable remontait à deux heures. Dans les autres fenêtres, 214 relevés remontaient à une heure et 5 à trois heures. Les prédicteurs et le choix régional sont calculés avant de lire les résultats de la version finale du 28 novembre. Les données manquantes restent manquantes.

Le repère statistique apprend la fréquence de cinq issues possibles selon l’installation, l’heure, l’occupation antérieure et l’ancienneté du relevé. Dans chaque région il propose à titre de diagnostic le couple urgence–heure de probabilité la plus élevée, même quand celle-ci reste faible. Les ex æquo observés sont admis. Sur 265 fenêtres régionales intégralement suivies avec au moins deux urgences candidates, 143 présentent un incident. Seize fenêtres incomplètes et 19 à un seul candidat sont exclues de cette comparaison. L’intervalle d’écart de Brier rééchantillonne des blocs de deux dates entières. Les 2 122 fenêtres ne sont pas traitées comme indépendantes. Le seuil d’alerte n’a pas été réajusté sur ces résultats.

Sources publiques : [description ministérielle du relevé horaire](https://www.donneesquebec.ca/recherche/dataset/d4541afe-9391-44bf-a78f-dae3c9cf1217/resource/968af2e2-8c0f-43d4-9f34-100bd8d295a7/download/listevariables_notesmetho_relevehoraireurgence_20230202.pdf), [archive publique versionnée](https://github.com/Arephan/quebec-er-wait-times/tree/5627c1c5119faacb2f6c094dedf148c7d5c3013c), [activité du dépôt source](https://github.com/Arephan/quebec-er-wait-times/activity). Attribution des données source au ministère de la Santé et des Services sociaux du Québec et à la Console provinciale des urgences. Le paquet inclut les identifiants et dates de publication utilisés.

## Ce qui bloque le test du cockpit

Le moteur gelé au commit `00b7edb` demande six observations à la demi-heure par unité d’un même hôpital, un recensement cohérent des séjours, les capacités et effectifs, la charge infirmière, les arrivées, les engagements datés et le bulletin disponible à l’origine. Le pourcentage des **civières des urgences** peut dépasser 100 % et la file publique compte les personnes en attente de première prise en charge médicale. Transformer ces deux grandeurs en lits d’hospitalisation et en patients attendant un lit changerait la cible. Le fichier québécois n’autorise donc **aucune prévision évaluable du modèle complet**. Le reçu de qualification Nantes et le cahier d’extraction consultés décrivent des spécifications. Aucun lot de gardes réelles satisfaisant ce contrat n’a été trouvé parmi les sources du projet examinées.

La revue du code a aussi identifié une contrainte temporelle concrète : la dernière observation doit avoir une heure de mesure égale à l’origine et être déjà reçue à cette même heure. Un lot hospitalier dont le relevé de 10 h arrive à 10 h 07 sera rejeté pour la prévision de 10 h. Le test couvre ce cas. Le pilote doit conserver ce retard et compter les origines inéligibles. Si ce cas domine, il faudra évaluer une version du modèle prenant en charge l’ancienneté du dernier relevé disponible.

## Exécution sur site

Le programme fonctionne localement dans le dépôt HospitalOS. Les poids et coefficients sont ceux du cockpit initial. Les propositions et l’apprentissage continu sont désactivés pour cet essai figé. La référence conserve les engagements existants. Le lot des origines contient une requête `ScenarioRequest` par ligne, en ordre temporel par établissement, avec des origines distantes d’au moins quatre heures. Renseigner les valeurs dont l’absence est connue explicitement, notamment les engagements réellement absents. Une valeur inconnue ne peut pas devenir un zéro par défaut dans la préparation du lot. Inclure dans le bilan de constitution les gardes écartées et leur motif.

1. **Prédire.** Fournir uniquement les entrées connues à l’émission, avec des identifiants de séjour pseudonymisés localement. La première commande écrit les probabilités, l’origine, les seuils et les empreintes du modèle et de l’entrée. Elle refuse d’écraser un fichier de prévisions existant.
2. **Évaluer.** Préparer à part un suivi factuel par origine, avec l’identifiant de l’établissement, `origin_at`, huit `frames` complètes (`at`, `available_at`, `wards`) et `new_action_during_followup` valant vrai, faux ou inconnu. Chaque unité fournit `waiting`, `occupied` et `nursing_backlog_minutes`. Les dates de connaissance des cibles peuvent être ultérieures. Une origine sans suivi complet peut être omise du fichier et est comptée comme non évaluée. Les doublons, dates incohérentes, suivis partiels déclarés complets et unités non concordantes sont rejetés. La seconde commande produit uniquement des compteurs et des scores agrégés.
3. **Interpréter.** Lire ensemble la localisation exacte, le nombre d’incidents, le nombre d’alertes manquées, le délai jusqu’au relevé positif, les fausses alertes et la couverture. Les résultats hospitaliers portent sur la trajectoire factuelle, y compris les actions réellement décidées après l’origine. Aucune efficacité causale des recommandations ne peut être déduite de ce rejeu.

```bash
PYTHONPATH=src:. python -m scripts.replay_latent_shifts predict origines.jsonl previsions.jsonl
PYTHONPATH=src:. python -m scripts.replay_latent_shifts score previsions.jsonl suivis.jsonl bilan.json
```

Un exemple synthétique fournit les deux fichiers d’entrée et les sorties attendues. Un test contrôle que les probabilités de la première passe sont identiques à celles de `POST /hybrid/latent/scenarios` sur le même cas et les mêmes poids. Un autre test modifie les données futures du contrôle québécois et vérifie que ses prévisions restent identiques.

Pour reproduire le résultat public depuis le dépôt HospitalOS :

```bash
git clone https://github.com/Arephan/quebec-er-wait-times.git /tmp/quebec-replay
python -m scripts.replay_quebec_overflow /tmp/quebec-replay /tmp/quebec-resultats.json --predictions /tmp/quebec-previsions.jsonl
PYTHONPATH=src:. python -m pytest -q tests/hybrid/test_real_shift_replay.py
```

**Décision.** Le repère public améliore le score probabiliste et détecte très peu de débordements au seuil choisi. Le résultat à 41 % d’exactitude du cockpit demeure exclusivement synthétique. Le résultat décisif sur le moteur HospitalOS dépend d’un lot hospitalier constitué sur site avec les entrées et suivis ci-dessus. Les données individuelles peuvent rester dans l’établissement.

# Extension du world model · Protocole synthétique

À partir de c381a2a, horizon de tension de 4 h par pas de 30 minutes et durée de séjour en heures. Une prévision utilise le recensement et les facteurs connus à son origine. Le contexte futur est un bulletin disponible à cette origine. Aucun événement réalisé ultérieurement ne figure dans les entrées.

- Évaluer sur des établissements, épisodes et tirages séparés de l'entraînement. Mesurer l'affluence par unité et demi-heure face au taux habituel et à une ablation réentraînée avec les seules informations internes.
- Affecter les tensions à une unité, une ressource et un créneau. Mesurer le score de Brier, les performances d'alerte et la localisation du premier épisode. Inclure les gardes sans tension. Les seuils sont des paramètres de la simulation et de l'utilisateur.
- Estimer la distribution de la durée totale à l'admission puis du temps restant conditionnel à l'ancienneté observée. Ajuster sur les événements et suivis censurés. Mesurer MAE médiane, couverture de l'intervalle de 80 % et probabilité de sortie à 24 h sur des réalisations synthétiques indépendantes. Comparer à un modèle de survie sans les caractéristiques du séjour.
- Échantillonner des futurs appariés, avec conservation des patients, lits et mouvements IDE. Choisir le meilleur des plans admissibles fournis pour les patients-minutes d'attente anticipée. Mesurer le regret réalisé face au maintien, avec les mêmes événements exogènes. Aucun optimum global présumé.
- Recalculer avec un bulletin, une observation ou une action modifiée. Vérifier les identités physiques, le temps de calcul, le rejet d'informations indisponibles, la reproductibilité et le fonctionnement réel de l'API depuis le cockpit.

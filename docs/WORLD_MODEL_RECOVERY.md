# Reprise du World Model H4

## Décider après une interruption

| Situation | Comportement | Action opérateur |
|---|---|---|
| Réponse perdue ou délai réseau dépassé | Le cockpit renvoie une seule fois la simulation identifiée, après une seconde, avec la même clé et le même contenu. | Conserver le formulaire ouvert. Une actualisation complète de la page peut perdre la clé. |
| Registre SQLite occupé | L’API répond 503 avec `Retry-After: 1`. Le cockpit applique la même limite de deux tentatives au total. | Si le verrou persiste, vérifier le stockage avant de reprendre. |
| Même clé, données différentes | L’API répond 409 et conserve la première demande. | Corriger la saisie et utiliser une nouvelle clé pour une nouvelle simulation. |
| Modèle absent au démarrage | Les scénarios déjà publiés et les reçus restent consultables si le registre est lisible. Les nouveaux calculs sont suspendus. | Restaurer les fichiers correspondant au modèle initial du site. |
| Incohérence détectée dans une archive ou un composant | L’opération concernée s’arrête avec un statut 503. | Conserver le registre, vérifier la sauvegarde du même site et restaurer une version cohérente. |
| Interruption pendant l’apprentissage | SQLite valide ensemble la mise à jour et le reçu. | Consulter le reçu puis, si nécessaire, soumettre le même résultat avec le même identifiant de prévision. |

## Limites

La reprise automatique concerne uniquement les simulations avec clé de livraison. Elle couvre aussi les réponses de passerelle 502 et 504. Elle ne déclenche aucune nouvelle approbation Computer Use. Deux calculs peuvent se chevaucher si le premier continue après la perte de connexion. La transaction de publication ne conserve qu’un résultat pour la clé et le site.

La lecture d’une archive restitue la prévision initiale avec ses dates d’origine. Le plan de garde utilise l’heure de réception de la tentative aboutie pour vérifier les échéances. Une archive peut être consultée même lorsque le calcul est indisponible. Sa lecture ne valide ni la fraîcheur de la situation ni la précision du modèle.

Les contrôles portent notamment sur l’identité de la prévision, les poids du graphe et les composants réutilisés à la publication. Ils ne remplacent pas les sauvegardes. Après remplacement de composants déjà chargés en mémoire, redémarrer l’instance du site. Ne jamais supprimer le registre pour forcer une réinitialisation.

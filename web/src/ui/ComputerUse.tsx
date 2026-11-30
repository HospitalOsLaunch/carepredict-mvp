import { useEffect, useState } from "react";
import { api, ApiError } from "../api/client";
import type { ComputerUseTask } from "../api/types";

const labels: Record<string, string> = {
  withheld: "Action retenue par les garde-fous",
  proposed: "En attente de votre approbation",
  approved: "Approuvée, en attente du worker Qwen",
  running: "Qwen contrôle le poste fictif",
  review: "Revue humaine requise",
  verified: "Demande enregistrée et relue",
};

export function ComputerUse({ initial }: { initial: ComputerUseTask }) {
  const [task, setTask] = useState(initial);
  const [error, setError] = useState("");
  const active = task.phase === "approved" || task.phase === "running";

  useEffect(() => {
    if (!active) return;
    const timer = window.setInterval(() => {
      void api.computerUseTask(task.episode).then(setTask).catch(() => undefined);
    }, 1500);
    return () => window.clearInterval(timer);
  }, [active, task.episode]);

  async function approve() {
    setError("");
    try {
      setTask(await api.approveComputerUse(task.episode, task.digest));
    } catch (reason) {
      setError(
        reason instanceof ApiError
          ? "Approbation refusée : la proposition ou son créneau a changé."
          : "Le bac à sable Computer Use n’est pas disponible.",
      );
    }
  }

  return <section className="panel ds-primary" aria-label="Computer Use">
    <div className="panel__body ds-stack">
      <p><strong>Computer Use · poste fictif</strong></p>
      <h3>{labels[task.phase] ?? task.phase}</h3>
      {task.intent ? <>
        <p>Qwen 27B pourra demander la priorité de bionettoyage à <strong>{task.intent.unit}</strong>.
          L’unité, le créneau et l’identifiant viennent de l’archive, pas du modèle.</p>
        <p className="num">Empreinte à approuver : {task.digest}</p>
      </> : <p>Les conditions archivées ne permettent pas de proposer une écriture.</p>}
      {task.can_approve ? <button className="btn btn--primary" type="button" onClick={() => void approve()}>
        Approuver cette demande exacte
      </button> : null}
      {active ? <p role="status">Le worker séparé peut maintenant ouvrir le poste fictif. Aucun logiciel hospitalier réel n’est configuré.</p> : null}
      {task.receipt ? <p>Reçu relu : priorité {task.receipt.unit}, enregistrée le {new Date(task.receipt.registered_at).toLocaleString("fr-FR")}.</p> : null}
      {task.reason ? <p role="alert">Revue requise : {task.reason}</p> : null}
      {error ? <p role="alert">{error}</p> : null}
    </div>
  </section>;
}

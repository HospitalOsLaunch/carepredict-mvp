import { useEffect, useState } from "react";
import { api, ApiError } from "../api/client";
import type { ComputerUseTask } from "../api/types";
import { AgentPlayer, rememberPassage } from "./AgentPlayer";

const labels: Record<string, string> = {
  withheld: "Action retenue par les garde-fous",
  proposed: "En attente de votre approbation",
  approved: "Approuvée, en attente du worker Qwen",
  running: "Qwen contrôle le poste fictif",
  review: "Revue humaine requise",
  verified: "Demande enregistrée et relue",
};

export function ComputerUse({ initial, viewer, operator }: { initial: ComputerUseTask; viewer?: string; operator?: string }) {
  const [task, setTask] = useState(initial);
  const [error, setError] = useState("");
  const [watch, setWatch] = useState(false);
  const [approving, setApproving] = useState(false);
  const active = task.phase === "approved" || task.phase === "running";
  useEffect(() => {
    if (viewer && initial.intent) rememberPassage({episode: initial.episode, viewer});
  }, [initial, viewer]);

  useEffect(() => {
    if (!active) return;
    let disposed = false;
    let timer: ReturnType<typeof setTimeout>;
    const poll = async () => {
      try { const next = await api.computerUseTask(task.episode); if (!disposed) setTask(next); }
      catch { /* The player independently reports its own observation gaps. */ }
      if (!disposed) timer = setTimeout(() => void poll(), 1500);
    };
    timer = setTimeout(() => void poll(), 1500);
    return () => { disposed = true; clearTimeout(timer); };
  }, [active, task.episode]);

  async function approve() {
    setError(""); setApproving(true);
    try {
      setTask(await api.approveComputerUse(task.episode, task.digest, operator));
    } catch (reason) {
      setError(
        reason instanceof ApiError
          ? "Approbation refusée : la proposition ou son créneau a changé."
          : "Le bac à sable Computer Use n’est pas disponible.",
      );
    } finally { setApproving(false); }
  }

  return <section className="panel ds-primary" aria-label="Computer Use">
    <div className="panel__body ds-stack">
      <p><strong>Computer Use · poste fictif</strong></p>
      <h3>{labels[task.phase] ?? task.phase}</h3>
      {task.intent ? <>
        {task.intent.action === "request_cleaning_priority" ? <p>Qwen 27B pourra demander la priorité de bionettoyage à <strong>{task.intent.unit}</strong>.
          L’unité, le créneau et l’identifiant viennent de l’archive, pas du modèle.</p> : <>
          <p><strong>{task.intent.title}</strong> · scénario choisi par l’opérateur.</p>
          <p>Avant : {task.intent.before_label}<br />Résultat attendu : {task.intent.after_label}</p>
        </>}
        <p>Créneau de l’exercice : {new Date(task.intent.start).toLocaleString("fr-FR", {timeZone: "Europe/Paris"})}
          {" → "}{new Date(task.intent.end).toLocaleTimeString("fr-FR", {timeZone: "Europe/Paris"})} (Paris).</p>
        <p className="num">Empreinte à approuver : {task.digest}</p>
      </> : <p>Les conditions archivées ne permettent pas de proposer une écriture.</p>}
      {task.can_approve && operator ? <button className="btn btn--primary" type="button" disabled={approving} onClick={() => void approve()}>
        Approuver cette demande exacte
      </button> : null}
      {active ? <p role="status">Le worker séparé peut maintenant ouvrir le poste fictif. Aucun logiciel hospitalier réel n’est configuré.</p> : null}
      {task.receipt ? <p>{task.phase === "verified" ? "Résultat relu et vérifié" : "Écriture enregistrée, vérification en attente"}
        {" : "}{task.receipt.after_label ?? `priorité ${task.receipt.unit}`} · {new Date(task.receipt.registered_at).toLocaleString("fr-FR")}.</p> : null}
      {task.reason ? <p role="alert">Revue requise : {task.reason}</p> : null}
      {error ? <p role="alert">{error}</p> : null}
      {viewer && task.intent && <button className="btn btn--quiet" type="button" aria-expanded={watch}
        onClick={() => setWatch(v => !v)}>{watch ? "Fermer le lecteur" : active
          ? "Suivre l’agent en direct" : "Ouvrir le lecteur de l’agent"}</button>}
      {viewer && watch && <AgentPlayer key={task.episode} episode={task.episode} viewer={viewer} refreshKey={task.phase} />}
    </div>
  </section>;
}

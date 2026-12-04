import { useEffect, useState } from "react";
import { api, ApiError } from "../api/client";
import type { ComputerUseTask } from "../api/types";
import { AgentPlayer, rememberPassage } from "./AgentPlayer";
import { DecisionJourney, DecisionRecord } from "./DecisionJourney";

const labels: Record<string, string> = {
  withheld: "Aucune action à approuver",
  proposed: "En attente de votre approbation",
  approved: "Approuvée, en attente du worker Qwen",
  readback_queued: "Relecture du reçu en attente, sans nouvelle saisie",
  reading: "Relecture du reçu en cours, sans nouvelle saisie",
  running: "Qwen contrôle le poste fictif",
  closed_uncertain: "Envoi clôturé sans confirmation",
  review: "Revue humaine requise",
  rejected: "Action refusée par le poste",
  verified: "Demande enregistrée et relue",
};
const outcomes = {verified:"Réussite vérifiée par relecture",not_written:"Échec avant écriture",
  rejected:"Refus confirmé par le poste : aucune écriture",
  unverified_write:"Écriture enregistrée, résultat non vérifié",indeterminate:"Envoi incertain : ne pas répéter"};

export function ComputerUse({ initial, viewer, operator }: { initial: ComputerUseTask; viewer?: string; operator?: string }) {
  const [task, setTask] = useState(initial);
  const [error, setError] = useState("");
  const [disconnected, setDisconnected] = useState(false);
  const [watch, setWatch] = useState(false);
  const [approving, setApproving] = useState(false);
  const [confirmClose, setConfirmClose] = useState(false);
  const active = ["approved", "running", "readback_queued", "reading"].includes(task.phase);
  const uncertain = task.can_close_uncertain || task.phase === "closed_uncertain";
  const phaseLabel = task.phase === "proposed" && !task.can_approve ? "Proposition non admissible en l’état" : labels[task.phase] ?? task.phase;
  const readbackOnly = !!task.receipt && task.receipt.episode === task.episode && task.receipt.digest === task.digest;
  const bound = Boolean(task.decision && task.intent && task.decision_sha256 &&
    task.intent.decision_sha256 === task.decision_sha256 && task.intent.arm === task.decision.selected &&
    task.decision.episode === task.episode);
  useEffect(() => {
    if (viewer && initial.intent) rememberPassage({episode: initial.episode, viewer});
  }, [initial, viewer]);

  useEffect(() => {
    if (!active || !viewer) return;
    let disposed = false;
    let timer: ReturnType<typeof setTimeout>;
    const poll = async () => {
      try {
        const next = await api.computerUseTask(task.episode, viewer);
        if (next.episode !== task.episode) throw new Error("Épisode différent");
        if (!disposed) { setTask(next); setDisconnected(false); }
      } catch { if (!disposed) setDisconnected(true); }
      if (!disposed) timer = setTimeout(() => void poll(), 1500);
    };
    timer = setTimeout(() => void poll(), 1500);
    return () => { disposed = true; clearTimeout(timer); };
  }, [active, task.episode, viewer]);

  async function refresh() {
    if (!viewer) return;
    setApproving(true); setError(""); setConfirmClose(false);
    try {
      const next = await api.computerUseTask(task.episode, viewer);
      if (next.episode !== task.episode) throw new Error();
      setTask(next); setDisconnected(false);
    } catch {
      setError("Actualisation impossible. Le dernier état connu reste affiché.");
    } finally { setApproving(false); }
  }

  async function submit(action: "approve" | "close") {
    setError(""); setApproving(true);
    try {
      const request = action === "close" ? api.closeUncertainComputerUse
        : readbackOnly ? api.resumeComputerUseReadback : api.approveComputerUse;
      setTask(await request(task.episode, task.digest, operator));
    } catch (reason) {
      setError(
        reason instanceof ApiError
          ? `${action === "close" ? "Clôture refusée" : readbackOnly ? "Relecture refusée" : "Approbation refusée"} : ${reason.detail}`
          : "Le bac à sable Computer Use n’est pas disponible.",
      );
      if (viewer) {
        try { setTask(await api.computerUseTask(task.episode, viewer)); }
        catch { setDisconnected(true); }
      }
    } finally { setApproving(false); setConfirmClose(false); }
  }

  return <section className="panel ds-primary" aria-label="Computer Use">
    <div className="panel__body ds-stack">
      <p><strong>Computer Use · poste fictif</strong></p>
      {task.decision && <DecisionJourney decision={task.decision} />}
      <h3>4 · Agir</h3><p><strong>{active && (!viewer || disconnected) ? "Dernier état connu : " : ""}{phaseLabel}</strong></p>
      {task.intent ? <>
        {task.intent.action === "request_cleaning_priority" ? <p>{uncertain ? "Demande de priorité de bionettoyage à" : "Qwen 27B pourra demander la priorité de bionettoyage à"} <strong>{task.intent.unit}</strong>.
          L’unité, le créneau et l’identifiant viennent de l’archive, pas du modèle.</p> : <>
          <p><strong>{task.intent.title}</strong> · ordre limité à la cible <code>{task.intent.target}</code>.</p>
          <p>Avant : {task.intent.before_label}<br />Résultat attendu : {task.intent.after_label}</p>
        </>}
        {task.intent.write_before && <p>Dernier délai pour écrire (exclu) : {new Date(task.intent.write_before).toLocaleString("fr-FR", {timeZone: "Europe/Paris"})} (Paris).</p>}
        {!task.decision?.forecast && <p>Créneau de l’exercice :{" "}
          {new Date(task.intent.start).toLocaleString("fr-FR", {timeZone: "Europe/Paris"})}
          {" → "}{new Date(task.intent.end).toLocaleTimeString("fr-FR", {timeZone: "Europe/Paris"})} (Paris).</p>}
        <p className="num">{task.receipt ? "Empreinte de la demande enregistrée" : uncertain ? "Empreinte de la demande" : "Empreinte à approuver"} : {task.digest}</p>
      </> : <p>Les conditions archivées ne permettent pas de proposer une écriture.</p>}
      {(task.receipt ? task.can_resume_readback && readbackOnly : task.can_approve && bound) && operator ? <button className="btn btn--primary" type="button" disabled={approving} onClick={() => void submit("approve")}>
        {readbackOnly ? "Reprendre la relecture du reçu (sans nouvelle saisie)" : "Approuver cette demande exacte"}
      </button> : null}
      {viewer && ["review", "proposed"].includes(task.phase) && <button type="button" className="btn btn--quiet"
        disabled={approving} onClick={() => void refresh()}>Actualiser la demande</button>}
      {operator && task.phase === "review" && task.can_close_uncertain && !task.receipt && (
        confirmClose ? <div className="ds-stack">
          <p>Vérifiez le poste avant de clôturer. Cette clôture est définitive. Le résultat restera inconnu et aucun nouvel envoi ne sera effectué.</p>
          <button type="button" className="btn" disabled={approving} onClick={() => void submit("close")}>Confirmer la clôture sans nouvel envoi</button>
          <button type="button" className="btn btn--quiet" disabled={approving} onClick={() => setConfirmClose(false)}>Annuler</button>
        </div> : <button type="button" className="btn btn--quiet" disabled={approving}
          onClick={() => setConfirmClose(true)}>Clôturer sans confirmation du résultat</button>
      )}
      {active ? <p role="status">{!viewer || disconnected ? "Suivi interrompu : le résultat actuel n’est pas vérifié." : "Le worker séparé peut maintenant ouvrir le poste fictif. Aucun logiciel hospitalier réel n’est configuré."}</p> : null}
      {task.receipt ? <p>{task.phase === "verified" ? "Résultat relu et vérifié" : "Écriture enregistrée, vérification en attente"}
        {" : "}{task.receipt.after_label ?? `priorité ${task.receipt.unit}`} · {new Date(task.receipt.registered_at).toLocaleString("fr-FR")}.</p> : null}
      {!!task.attempts?.length && <section><h3>5 · Résultat de la tâche</h3>
        <ol>{task.attempts.map(a=><li key={a.seq}><strong>{outcomes[a.status]}</strong>
          {" · "}{a.detail} · {new Date(a.at).toLocaleTimeString("fr-FR",{timeZone:"Europe/Paris"})} (Paris)</li>)}</ol>
        <p>Effet sur la tension : non mesuré. Le reçu prouve l’opération sur le poste, pas une amélioration à l’hôpital.</p></section>}
      {task.reason ? <p role="alert">{task.phase !== "closed_uncertain" && "Revue requise : "}{task.reason}</p> : null}
      {error ? <p role="alert">{error}</p> : null}
      <DecisionRecord task={task} />
      {viewer && task.intent && <button className="btn btn--quiet" type="button" aria-expanded={watch}
        onClick={() => setWatch(v => !v)}>{watch ? "Fermer le lecteur" : active
          ? "Suivre l’agent en direct" : "Ouvrir le lecteur de l’agent"}</button>}
      {viewer && watch && <AgentPlayer key={task.episode} episode={task.episode} viewer={viewer}
        refreshKey={task.phase} events={task.events} />}
    </div>
  </section>;
}

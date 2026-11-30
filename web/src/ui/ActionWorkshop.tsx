import { useEffect, useRef, useState } from "react";
import { api } from "../api/client";
import type { AtelierAction, AtelierCase, ComputerUseExercise, ComputerUseTask } from "../api/types";
import { AgentPlayer, lastPassage } from "./AgentPlayer";
import { ComputerUse } from "./ComputerUse";

export function ActionWorkshop() {
  const [cases, setCases] = useState<AtelierCase[]>([]);
  const [pending, setPending] = useState(false);
  const [error, setError] = useState("");
  const [retry, setRetry] = useState(0);
  const [task, setTask] = useState<ComputerUseTask | null>(null);
  const [prior, setPrior] = useState(lastPassage);
  const [watchPrior, setWatchPrior] = useState(false);
  const attempt = useRef<{action: AtelierAction; exercise: ComputerUseExercise} | null>(null);
  const preparing = useRef(false);
  useEffect(() => {
    let active = true;
    void api.computerUseCases().then(list => {
      if (active) { setCases(list); setError(""); }
    }).catch(() => {
      if (active) setError("Atelier indisponible. Vérifiez que l’API locale du bac à sable est démarrée.");
    });
    return () => { active = false; };
  }, [retry]);
  async function prepare(action: AtelierAction) {
    if (preparing.current) return;
    preparing.current = true; setPending(true); setError(""); setWatchPrior(false);
    try {
      const ex = attempt.current?.action === action ? attempt.current.exercise : await api.createComputerUseExercise();
      attempt.current = {action, exercise: ex};
      if (!ex.operator_token || !ex.viewer_token) throw new Error("Version de l’API incompatible.");
      setTask(await api.stageComputerUse(ex.key, action, ex.operator_token));
    } catch { setError("Préparation impossible. Aucune action n’a été approuvée."); }
    finally { preparing.current = false; setPending(false); }
  }
  return <section className="section ds-page ds-stack" aria-labelledby="atelier-title">
    <header className="page-head"><p>COMPUTER USE · BAC À SABLE LOCAL</p>
      <h1 id="atelier-title">Atelier d’actions</h1>
      <p>Choisissez une opération, vérifiez le changement proposé, puis regardez l’agent sur le poste fictif.
        Aucun logiciel tiers ni dossier patient réel n’est connecté.</p></header>
    {!task ? <div className="cu-cases">{cases.map(c => <article key={c.action} className="cu-case">
      <small>{c.system}</small><h2>{c.title}</h2><p>{c.before}</p><p><strong>Résultat attendu</strong><br />{c.after}</p>
      <button type="button" className="btn btn--quiet" disabled={pending}
        aria-label={`Préparer : ${c.title}`} onClick={() => void prepare(c.action)}>Préparer cet exercice</button>
    </article>)}</div> : <>
      <ComputerUse key={task.episode} initial={task} viewer={attempt.current?.exercise.viewer_token}
        operator={attempt.current?.exercise.operator_token} />
      <button className="btn btn--quiet" type="button" onClick={() => {
        setPrior(lastPassage()); attempt.current = null; setTask(null);
      }}>Choisir un autre exercice</button>
    </>}
    {error && <p role="alert">{error} {!cases.length && <button className="btn btn--quiet"
      type="button" onClick={() => setRetry(i => i + 1)}>Réessayer</button>}</p>}
    {!cases.length && !error && <p role="status">Chargement des postes fictifs…</p>}
    {!task && prior && <><button type="button" className="btn btn--quiet" aria-expanded={watchPrior}
      onClick={() => setWatchPrior(v => !v)}>{watchPrior ? "Fermer le lecteur" : "Revoir le dernier passage de cet onglet"}</button>
      {watchPrior && <AgentPlayer key={prior.episode} {...prior} />}</>}
    <p>Le parcours de bionettoyage issu d’une comparaison H4 reste dans le <a href="#/garde">plan de garde</a>.
      Les exercices de cet atelier sont choisis par une personne, pas recommandés par le modèle de prévision.</p>
  </section>;
}

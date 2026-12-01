import { useEffect, useRef, useState } from "react";
import { api } from "../api/client";
import type { DeskSituation, ComputerUseExercise, ComputerUseTask } from "../api/types";
import { AgentPlayer, lastPassage } from "./AgentPlayer";
import { ComputerUse } from "./ComputerUse";
import { PressurePoint } from "./PressurePoint";

export function ActionWorkshop() {
  const [cases, setCases] = useState<DeskSituation[]>([]);
  const [pending, setPending] = useState(false);
  const [error, setError] = useState("");
  const [retry, setRetry] = useState(0);
  const [task, setTask] = useState<ComputerUseTask | null>(null);
  const [prior, setPrior] = useState(lastPassage);
  const [watchPrior, setWatchPrior] = useState(false);
  const attempt = useRef<{situation: string; exercise: ComputerUseExercise} | null>(null);
  const preparing = useRef(false);
  useEffect(() => {
    let active = true;
    void api.computerUseSituations().then(list => {
      if (active) { setCases(list); setError(""); }
    }).catch(() => {
      if (active) setError("Atelier indisponible. Vérifiez que l’API locale du bac à sable est démarrée.");
    });
    return () => { active = false; };
  }, [retry]);
  async function compare(situation: string) {
    if (preparing.current) return;
    preparing.current = true; setPending(true); setError(""); setWatchPrior(false);
    try {
      const ex = attempt.current?.situation === situation ? attempt.current.exercise : await api.createComputerUseExercise();
      attempt.current = {situation, exercise: ex};
      if (!ex.operator_token || !ex.viewer_token) throw new Error("Version de l’API incompatible.");
      setTask(await api.compareComputerUse(ex.key, situation, ex.operator_token));
    } catch { setError("Préparation impossible. Aucune action n’a été approuvée."); }
    finally { preparing.current = false; setPending(false); }
  }
  return <section className="section ds-page ds-stack" aria-labelledby="atelier-title">
    <header className="page-head"><p>COMPUTER USE · BAC À SABLE LOCAL</p>
      <h1 id="atelier-title">Atelier d’actions</h1>
      <p>Faites le point sur la relève fictive. Le cockpit relie la tension prévue aux opérations possibles,
        explique son choix ou s’abstient. Aucun logiciel tiers ni dossier patient réel n’est connecté.</p></header>
    {!task && <PressurePoint onResult={(exercise,t)=>{attempt.current={situation:"point-h4",exercise};setTask(t);setError("");}}/>}
    {!task && <h2>Exercices métier sans prévision</h2>}
    {!task ? <div className="cu-cases">{cases.map(c => <article key={c.id} className="cu-case">
      <small>SITUATION SYNTHÉTIQUE</small><h2>{c.title}</h2><p>{c.description}</p>
      <button type="button" className="btn btn--quiet" disabled={pending}
        aria-label={`Comparer : ${c.title}`} onClick={() => void compare(c.id)}>Simuler et comparer</button>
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
    <p>Ces simulations comparent des effets métier immédiats par règles. Pour la comparaison
      probabiliste de bionettoyage à quatre heures, ouvrir le <a href="#/garde">plan de garde H4</a>.</p>
  </section>;
}

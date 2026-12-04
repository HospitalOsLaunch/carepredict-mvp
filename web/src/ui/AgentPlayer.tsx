import { useEffect, useRef, useState } from "react";
import { api, ApiError } from "../api/client";
import type { AgentFeed, AgentStep, ComputerUseTask } from "../api/types";
import "../styles/agent-player.css";

export interface Passage { episode: string; viewer: string }
const slot = "hospitalos:synthetic-player:v1";
export function rememberPassage(p: Passage) {
  try { sessionStorage.setItem(slot, JSON.stringify(p)); } catch { /* private tab */ }
}
export function lastPassage(): Passage | null {
  try {
    const p = JSON.parse(sessionStorage.getItem(slot) ?? "null") as Passage | null;
    return p && typeof p.episode === "string" && /^[a-f0-9]{64}$/.test(p.viewer) ? p : null;
  } catch { return null; }
}

const targets: Record<string, string> = {
  "priority-U0": "Priorité U0", "priority-U1": "Priorité U1", submit: "confirmation",
  "slot-IDE07": "poste P07 vers U1", "mission-R04": "mission IDE R04",
  "dossier-D17": "dossier D17 vers SMR A", "bed-U104": "lit U1-04 pour le transfert T04",
  "job-B04":"ordre de bionettoyage B04", "queue-A02":"file d’accueil A02",
  "move-T07":"demande de transport T07", "arrival-A12":"entrée administrative A12",
  "exit-S11":"sortie administrative S11",
};
function caption(s: AgentStep) {
  const target = targets[s.target ?? ""] ?? "contrôle";
  switch (s.kind) {
    case "start": return "Le worker prend en charge l’action approuvée.";
    case "resume": return "Reprise : relire le résultat sans répéter la saisie.";
    case "navigate": return "L’agent consulte le répertoire des postes fictifs.";
    case "inspect": return s.target === "submit" ? "L’agent vérifie l’écran avant de confirmer la demande."
      : `Lecture de l’écran avant la sélection : ${target}.`;
    case "click": return `Clic effectué : ${target}.`;
    case "receipt": return "Le worker relit le résultat sur le poste fictif.";
    case "verified": return "Le registre confirme que le résultat correspond à la demande.";
    case "review": return "Le worker s’est arrêté. Une revue humaine est nécessaire.";
    case "rejected": return "Le poste confirme le refus de l’opération. Aucune écriture.";
  }
}
const ongoing = (phase: AgentFeed["phase"]) => ["proposed", "approved", "running", "readback_queued", "reading"].includes(phase);
const clock = (at: string) => new Date(at).toLocaleTimeString("fr-FR");

function Capture({passage, step}: {passage: Passage; step?: AgentStep}) {
  const id = step?.frame ?? null;
  const [image, setImage] = useState<{id: number; url: string} | null>(null);
  const [failed, setFailed] = useState<number | null>(null);
  const {episode, viewer} = passage;
  useEffect(() => {
    if (id === null) return;
    const controller = new AbortController();
    let url = "";
    setImage(null);
    setFailed(null);
    void api.computerUseFrame(episode, viewer, id, controller.signal).then(blob => {
      if (controller.signal.aborted) return;
      url = URL.createObjectURL(blob);
      setImage({id, url});
    }).catch(() => { if (!controller.signal.aborted) setFailed(id); });
    return () => { controller.abort(); if (url) URL.revokeObjectURL(url); };
  }, [episode, viewer, id]);
  const visible = id !== null && image?.id === id && failed !== id;
  return <div className="cu-viewport">
    {visible ? <div className="cu-frame" key={image.id}>
      <img src={image.url} alt="Capture du poste synthétique à cette étape" />
      {step?.kind === "click" && step.px !== null && step.py !== null &&
        <span className="cu-pointer" aria-hidden="true"
          style={{left: `${step.px * 100}%`, top: `${step.py * 100}%`}} />}
    </div> : <p>{id === null ? "Pas de capture pour cette étape."
      : failed === id ? "Capture indisponible." : "Chargement de la capture…"}</p>}
  </div>;
}

type PlayerProps = Passage & {refreshKey?: string; events?: ComputerUseTask["events"]};

// The audit journal and visual recording have independent sequences. This summary
// describes the whole passage, including when the viewer seeks to an earlier frame.
function NavigationMemory({events}: {events: ComputerUseTask["events"]}) {
  let goal = "";
  let system = "";
  const history: Array<{seq: number; text: string}> = [];
  for (const {seq, event, detail} of events) {
    if (!["navigation_step", "navigation_ready", "navigation_resumed"].includes(event)) continue;
    let data: {goal?: unknown; system?: unknown; link?: unknown} | null;
    try { data = JSON.parse(detail); } catch { continue; }
    if (!data || typeof data.goal !== "string" || !data.goal.trim()) continue;
    const desk = typeof data.system === "string" ? data.system.trim() : "";
    let text: string;
    if (event === "navigation_step") {
      if (typeof data.link !== "string" || !data.link.trim()) continue;
      text = `Lien suivi · ${data.link.trim()}`;
    } else if (event === "navigation_ready") {
      if (!desk) continue;
      text = `Poste atteint · ${desk}`;
    } else {
      text = desk ? `Reprise du parcours · ${desk}` : "Reprise du parcours";
    }
    goal ||= data.goal.trim();
    if (desk) system = desk;
    history.push({seq, text});
  }
  if (!goal) return null;
  return <div className="cu-memory">
    <dl>
      <div><dt>Consigne du passage</dt><dd>{goal}</dd></div>
      {system && <div><dt>Poste mémorisé</dt><dd>{system}</dd></div>}
    </dl>
    <details><summary>Parcours enregistré</summary>
      <ol>{history.map(item => <li key={item.seq}>{item.text}</li>)}</ol>
    </details>
  </div>;
}

export function AgentPlayer(props: PlayerProps) {
  return <ScopedPlayer key={props.episode + ":" + props.viewer} {...props} />;
}

function ScopedPlayer({episode, viewer, refreshKey, events}: PlayerProps) {
  const [steps, setSteps] = useState<AgentStep[]>([]);
  const [savedEvents, setSavedEvents] = useState<ComputerUseTask["events"]>([]);
  const [phase, setPhase] = useState<AgentFeed["phase"] | null>(null);
  const [limit, setLimit] = useState(false);
  const [error, setError] = useState("");
  const [retry, setRetry] = useState(0);
  const [index, setIndex] = useState(0);
  const [follow, setFollow] = useState(true);
  const [playing, setPlaying] = useState(false);
  const [speed, setSpeed] = useState(1);
  const root = useRef<HTMLElement>(null);
  const cursor = useRef(0);
  const followRef = useRef(true);
  const first = useRef(true);
  const step = steps[index];
  const isLive = phase !== null && ongoing(phase);

  useEffect(() => {
    let stopped = false;
    let timer: ReturnType<typeof setTimeout>;
    async function poll() {
      try {
        const feed = await api.computerUseReplay(episode, viewer, cursor.current);
        if (stopped) return;
        if (feed.episode !== episode) throw new Error("Épisode différent");
        setError(""); setLimit(feed.at_limit); setPhase(feed.phase);
        const added = feed.steps.filter(s => s.seq > cursor.current);
        if (added.length) {
          cursor.current = added[added.length - 1]!.seq;
          setSteps(old => [...old, ...added]);
        }
        if (first.current && !ongoing(feed.phase)) {
          followRef.current = false; setFollow(false);
          setIndex(Math.max(0, added.findIndex(s => s.frame !== null)));
        }
        first.current = false;
        if (ongoing(feed.phase)) timer = setTimeout(() => void poll(), 1000);
      } catch (e) {
        if (stopped) return;
        if (e instanceof ApiError && e.status === 404) {
          setSteps([]); setIndex(0); setPhase(null); setLimit(false);
          cursor.current = 0; first.current = true;
        }
        setPlaying(false); setError(e instanceof ApiError && e.status === 404
          ? "Passage expiré ou non accessible depuis cet onglet."
          : "Suivi interrompu : impossible de vérifier la suite du passage.");
      }
    }
    void poll();
    return () => { stopped = true; clearTimeout(timer); };
  }, [episode, viewer, retry, refreshKey]);

  // The workshop already polls its task. A reopened recording only has a viewer grant.
  const hasNavigation = steps.some(s => s.kind === "navigate");
  useEffect(() => {
    if (events || error || !hasNavigation) {
      setSavedEvents([]);
      return;
    }
    let disposed = false;
    void api.computerUseTask(episode, viewer).then(task => {
      if (!disposed) setSavedEvents(task.episode === episode ? task.events ?? [] : []);
    }).catch(() => { if (!disposed) setSavedEvents([]); });
    return () => { disposed = true; };
  }, [episode, viewer, events, error, hasNavigation, steps.length, phase]);

  useEffect(() => {
    if (follow && followRef.current && steps.length) setIndex(steps.length - 1);
  }, [follow, steps.length]);
  useEffect(() => {
    if (!playing || !step) return;
    const next = steps[index + 1];
    if (!next) { setPlaying(false); return; }
    const delay = Math.min(3000, Math.max(650, Date.parse(next.at) - Date.parse(step.at))) / speed;
    const t = setTimeout(() => setIndex(i => i + 1), delay);
    return () => clearTimeout(t);
  }, [playing, index, step, steps, speed]);
  function seek(i: number) {
    followRef.current = false; setFollow(false); setPlaying(false);
    setIndex(Math.max(0, Math.min(steps.length - 1, i)));
  }
  function toggle() {
    if (!steps.length) return;
    if (playing) { setPlaying(false); return; }
    if (follow && isLive) { seek(index); return; }
    followRef.current = false; setFollow(false);
    if (index >= steps.length - 1) setIndex(0);
    setPlaying(true);
  }
  return <section className="cu-player" data-cu-player="" ref={root} aria-label="Lecteur du passage" tabIndex={0}
    onKeyDown={e => {
      if (e.target !== e.currentTarget || !steps.length) return;
      if (e.key === "ArrowRight") seek(index + 1);
      else if (e.key === "ArrowLeft") seek(index - 1);
      else if (e.key === " ") toggle(); else return;
      e.preventDefault(); e.stopPropagation();
    }}>
    <header className="cu-header"><div><small>POSTE SYNTHÉTIQUE · LECTURE SEULE</small>
      <h3>Écran de l’agent</h3></div>
      <span className="cu-badge">{error ? "Suivi interrompu" : !phase ? "Connexion…"
        : phase === "verified" ? "Résultat vérifié" : phase === "rejected" ? "Refus confirmé"
        : phase === "closed_uncertain" ? "Clôturé sans confirmation"
        : phase === "review" ? "Revue requise"
        : phase === "readback_queued" ? "Relecture en attente" : phase === "reading" ? "Relecture en cours"
        : phase === "lease_expired" ? "Bail expiré" : phase === "running" ? "Worker actif"
        : phase === "withheld" ? "Action retenue" : "En attente"}</span>
    </header>
    {error && <p role="alert">{error} <button type="button" className="btn btn--quiet"
      onClick={() => setRetry(n => n + 1)}>Réessayer la lecture</button></p>}
    {steps.length === 0 ? <p>{!phase ? "Recherche des étapes enregistrées…"
      : isLive ? "Aucun geste enregistré. Le lecteur ne lance pas l’agent."
      : "Aucune étape disponible pour ce passage."}</p> : <>
      {!error && <NavigationMemory events={events ?? savedEvents} />}
      <Capture passage={{episode, viewer}} step={step} />
      <p className="cu-caption"><strong>{index + 1} / {steps.length}</strong> · {step && caption(step)}</p>
      <input type="range" min={0} max={steps.length - 1} value={index} aria-label="Position dans le passage"
        aria-valuetext={step ? caption(step) : ""} onChange={e => seek(Number(e.target.value))} />
      <div className="cu-controls">
        <button type="button" disabled={!index} onClick={() => seek(index - 1)}>Précédent</button>
        <button type="button" onClick={toggle}>{playing || (follow && isLive) ? "Pause" : "Lecture"}</button>
        <button type="button" disabled={index >= steps.length - 1} onClick={() => seek(index + 1)}>Suivant</button>
        <label>Vitesse <select value={speed} onChange={e => setSpeed(Number(e.target.value))}>
          {[1, 2, 4].map(v => <option key={v} value={v}>{v}×</option>)}</select></label>
        {isLive && <button type="button" aria-pressed={follow} onClick={() => {
          followRef.current = true; setFollow(true); setPlaying(false);
        }}>Suivre en direct</button>}
        {document.fullscreenEnabled && <button type="button" onClick={() => {
          const change = document.fullscreenElement ? document.exitFullscreen() : root.current?.requestFullscreen();
          void change?.catch(() => undefined);
        }}>Plein écran</button>}
      </div>
      <details><summary>Transcription · {steps.length} étapes</summary><ol className="cu-transcript">
        {steps.map((s, i) => <li key={s.seq}><button type="button" aria-current={i === index ? "step" : undefined}
          onClick={() => seek(i)}><time dateTime={s.at}>{clock(s.at)}</time> · {caption(s)}</button></li>)}
      </ol></details>
    </>}
    {limit && <p>Limite d’enregistrement atteinte ; la fin du journal visuel peut manquer.</p>}
  </section>;
}

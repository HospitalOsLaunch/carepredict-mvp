import "../styles/latent-delays.css";
import { journal } from "../data/journal";
import { useEffect, useState } from "react";
import { api, ApiError } from "../api/client";
import { clock, clockPlus } from "../domain/view";
import { ResourceForecast } from "./ResourceForecast";
import { sharedExample, resourceExample } from "../fixtures/latent-shared";
import { delayExample } from "../fixtures/latent-delays";
import type { LearnedDelays, FactualReceipt, OperationalScenarios, StayForecast } from "../api/types";
import origin from "../fixtures/latent-origin.json";
import operations from "../fixtures/latent-operations.json";
import bedTurnover from "../fixtures/latent-bed-turnover.json";
import { ShiftPlanResult } from "./ShiftPlan";

const num = new Intl.NumberFormat("fr-FR", { maximumFractionDigits: 1 });
const signed = new Intl.NumberFormat("fr-FR", { maximumFractionDigits: 1, signDisplay: "exceptZero" });
const pct = new Intl.NumberFormat("fr-FR", { style: "percent", maximumFractionDigits: 0 });

const dateTime = new Intl.DateTimeFormat("fr-FR", {
  day: "numeric", month: "short", year: "numeric", hour: "2-digit", minute: "2-digit", timeZone: "Europe/Paris",
});
const names: Record<string, string> = {
  waiting: "File d’attente", beds: "Lits occupés", nursing_backlog: "Charge IDE",
};
const flowNames: Record<NonNullable<OperationalScenarios["flow_readout"]>, string> = {
  legacy_work_only: "charge de soins, réglage historique", work_only: "charge de soins",
  full_state: "file, occupation et charge", no_latent: "flux sans graphe",
  action_state: "effets des actions avec le graphe", action_observed: "effets des actions sans le graphe",
};

const edge = operations.plans[0]!.moves[0]!;

function minutesAfter(stamp: string, minutes: number) {
  return new Date(Date.parse(stamp) + minutes * 60_000);
}

function planName(plan: OperationalScenarios["plans"][number], decisionAt: string) {
  const actions = plan.moves.map(move => {
    const start = clockPlus(decisionAt, move.start_min);
    const end = clockPlus(decisionAt, move.end_min);
    return `${move.source} → ${move.target} · ${num.format(60 * move.fte)} min/h de ${start} à ${end}`;
  });
  if (plan.dispatch?.priority_unit) actions.push(`Priorité de sortie à ${plan.dispatch.priority_unit}`);
  const p = plan.cleaning_priority;
  if (p) actions.push(`Bionettoyage prioritaire en ${p.unit_id} de ${clockPlus(decisionAt, p.start_min)} à ${clockPlus(decisionAt, p.end_min)}`);
  for (const offer of plan.departure_offers ?? []) {
    actions.push(`${offer.resource === "smr" ? "Place SMR" : "Transport"} pour le séjour ${offer.stay_id} · confirmer à ${clock(offer.accept_at)} pour ${clock(offer.slot_at)}`);
  }
  return actions.length ? actions.join(" · ") : "Maintenir les affectations";
}

function stateSummary(values: number[]) {
  const [waiting, occupied, nursing] = values.map(value => num.format(value));
  return `${waiting} en attente, ${occupied} lits occupés, ${nursing} min de soins en attente.`;
}

/** Re-window the demo's dated 30-minute bulletin at the decision, with neutral activity beyond H4. */
function bulletinAtDecision(values: number[], delay: number, variation: number) {
  return values.map((_, i) => {
    const start = i + delay / 30;
    const slot = Math.floor(start);
    const next = start - slot;
    const average = (values[slot] ?? 0) * (1 - next) + (values[slot + 1] ?? 0) * next;
    return Math.max(-3, Math.min(3, average + variation));
  });
}

function SyntheticShift() {
  const [delay, setDelay] = useState(0);
  const [dose, setDose] = useState(20);
  const [duration, setDuration] = useState(120);
  const [gathering, setGathering] = useState(0);
  const [weather, setWeather] = useState(0);
  const [activity, setActivity] = useState(0);
  const [horizon, setHorizon] = useState(4);
  const [dynamic, setDynamic] = useState(false);
  const [demand, setDemand] = useState(1);
  const [busyAge, setBusyAge] = useState(30);
  const [shared, setShared] = useState(false);
  const [teams, setTeams] = useState(1);
  const [beds, setBeds] = useState(2);
  const [learnDelays, setLearnDelays] = useState(false);
  const [elapsed, setElapsed] = useState(45);
  const [cleaning, setCleaning] = useState(true);
  const [verified, setVerified] = useState(false);
  const [departure, setDeparture] = useState("");
  const [readout, setReadout] = useState("default");
  const [cleanUnit, setCleanUnit] = useState("");
  const [result, setResult] = useState<OperationalScenarios | null>(null);
  const [failed, setFailed] = useState(false);
  const [pending, setPending] = useState(true);
  useEffect(() => {
    let active = true;
    setFailed(false);
    setPending(true);
    if (__DEMO_ONLY__) return;
    const decision = minutesAfter(origin.at, delay).toISOString();
    const history = origin.history.map((frame, i) =>
      i === origin.history.length - 1 ? { ...frame, available_at: decision } : frame,
    );
    const series = (values: number[], variation: number) => bulletinAtDecision(
      horizon === 8 ? [...values, ...Array<number>(8).fill(0)] : values, delay, variation);
    const context = Object.fromEntries(Object.entries(operations.context).map(([id, b]) => [id, {
      ...b,
      ...(id === edge.target && (gathering || activity || weather) ? {
        issued_at: decision, source: "synthetic-what-if",
      } : {}),
      gathering_activity: series(b.gathering_activity, id === edge.target ? gathering : 0),
      programmed_activity: series(b.programmed_activity, id === edge.target ? activity : 0),
      weather_anomaly: series(b.weather_anomaly, id === edge.target ? weather : 0),
    }]));
    const custom = dose ? [{ id: "custom", moves: [{ ...edge, fte: dose / 60, end_min: duration }] }] : [];
    const cleanPlan = cleaning && cleanUnit ? [{ id: "custom-clean", cleaning_priority: {
      unit_id: cleanUnit, start_min: 0, end_min: 120,
    } }] : [];
    const booked = operations.stays[0]!;
    const atMinute = (m: number) => minutesAfter(decision, m).toISOString();
    const departureBookings = horizon === 8 && departure ? [{
      stay_id: booked.id, ready_at: origin.at, available_at: decision,
      transport_at: atMinute(departure === "transport" ? 435 : 330),
      smr_at: atMinute(departure === "smr" ? 435 : 330), handoff_median_minutes: 15,
      offers: ["transport", "smr"].map(resource => ({
        id: resource, resource, available_at: decision, accept_at: atMinute(255), slot_at: atMinute(300),
      })),
    }] : [];
    const learnedPool = shared && dynamic ? resourceExample(decision, teams, beds, demand, busyAge) : null;
    const pool = learnedPool ?? (shared ? sharedExample(decision, teams, beds) : null);
    const example = learnDelays ? delayExample(cleaning, elapsed, decision) : null;
    const timer = setTimeout(() => {
      void api.replayLatentScenarios({
        ...operations, origin: { ...origin, at: decision, history }, context,
        horizon_hours: horizon, bed_turnover: example ? example.turnover : cleaning ? bedTurnover : null,
        ...(example && {delay_learning: example.learning}),
        ...(pool && {shared_resources: pool.inventory}),
        ...(learnedPool && {resource_learning: learnedPool.learning}),
        planning_policy: verified ? "verified_short_actions" : "standard",
        departure_bookings: [...departureBookings, ...(example ? [example.booking] : []), ...(pool?.bookings ?? [])],
        flow_readout: readout === "default" ? null : readout,
        generate_plans: true, plans: [...operations.plans, ...custom, ...cleanPlan,
          ...(example ? [{id:"secure-both", departure_offer_ids:["early-transport", "early-smr"]}] : [])],
      }).then(
        r => { if (active) { setResult(r); setPending(false); } },
        () => { if (active) { setFailed(true); setPending(false); } },
      );
    }, 100);
    return () => { active = false; clearTimeout(timer); };
  }, [delay, dose, duration, gathering, weather, activity, horizon, cleaning, readout, cleanUnit, verified, departure, learnDelays, elapsed, shared, teams, beds, dynamic, demand, busyAge]);

  return <>
    <p>Garde synthétique · {origin.wards.length} unités · {operations.samples} futurs simulés par plan · heures de Paris</p>
    <div className="delay-controls">
      <label><input type="checkbox" checked={shared} onChange={e => setShared(e.target.checked)} /> Partager les transports et les places en SMR entre unités</label>
      {shared && <>
        <label><input type="checkbox" checked={dynamic} onChange={e => setDynamic(e.target.checked)} /> Apprendre les occupations et les nouvelles demandes</label>
        {dynamic ? <>
          <p>Dans cette garde fictive, T1 est en mission et SMR1 est occupée depuis 12 heures. Les autres équipes éventuelles sont réservées pendant la première heure. Trois séjours du relevé partagent ces ressources avec des demandes extérieures aux unités suivies.</p>
          <label>Temps déjà passé en mission par T1 <select value={busyAge} onChange={e => setBusyAge(Number(e.target.value))}>
            {[10,30,90,150].map(m => <option key={m} value={m}>{m} min</option>)}
          </select></label>
          <label>Demandes extérieures <select value={demand} onChange={e => setDemand(Number(e.target.value))}>
            <option value={0}>Sans nouvelles demandes</option><option value={1}>Historique fictif habituel</option><option value={2}>Historique fictif chargé</option>
            <option value={3}>Suspension annoncée pendant 24 h</option>
          </select></label>
        </> : <p>Trois séjours attendent les mêmes ressources. Les équipes sont déjà réservées pendant la première heure. Chaque départ mobilise ensuite une équipe pendant une heure et une place pendant 24 heures.</p>}
        <label>Équipes de transport <select value={teams} onChange={e => setTeams(Number(e.target.value))}>{[1,2,3].map(n => <option key={n}>{n}</option>)}</select></label>
        <label>Places en SMR <select value={beds} onChange={e => setBeds(Number(e.target.value))}>{[1,2,3].map(n => <option key={n}>{n}</option>)}</select></label>
      </>}
    </div>
    <div className="delay-controls">
    <label><input type="checkbox" checked={learnDelays} onChange={e => setLearnDelays(e.target.checked)} /> Apprendre les délais restants sur un historique fictif</label>
    {learnDelays && <>
      <p>Le séjour {operations.stays[1]!.id} attend un transport et une place en SMR. Comparez le maintien avec la réservation d’un ou des deux créneaux proposés.
        {cleaning && " Dans cette garde, l’heure de fin du nettoyage en cours est inconnue."}</p>
      <label>Ancienneté des deux demandes au relevé <select value={elapsed} onChange={e => setElapsed(Number(e.target.value))}>
        {[0,45,120,240].map(m => <option key={m} value={m}>{m} min</option>)}
      </select></label>
    </>}
    </div>
    <label><input type="checkbox" checked={verified} onChange={e => setVerified(e.target.checked)} /> Comparer aussi les actions courtes{shared ? " (comparaison seule, sans seconde simulation)" : " avec une seconde simulation indépendante"}</label>
    {horizon === 8 && <label>Sortie avec créneaux dédiés <select value={departure} onChange={e => setDeparture(e.target.value)}>
      <option value="">Aucune</option><option value="transport">Le transport retarde la sortie</option>
      <option value="smr">La place en SMR retarde la sortie</option>
    </select></label>}
    <label>Horizon des scénarios <select value={horizon} onChange={e => setHorizon(Number(e.target.value))}>
      <option value={4}>4 heures</option><option value={8}>8 heures · expérimental</option>
    </select></label>
    {horizon === 8 && <p>De la quatrième à la huitième heure, le bulletin synthétique de référence suppose une activité ordinaire.</p>}
    <label><input type="checkbox" checked={cleaning} onChange={e => setCleaning(e.target.checked)} /> Tenir compte du bionettoyage</label>
    {cleaning && <p>Une équipe partagée termine le lit en cours avant de passer au suivant. Une priorité d’unité change l’ordre des tâches en attente.</p>}
    {cleaning && <label>Priorité de bionettoyage à comparer <select value={cleanUnit} onChange={e => setCleanUnit(e.target.value)}>
      <option value="">Plans proposés par le moteur</option>
      {origin.wards.map(w => <option value={w.id} key={w.id}>{w.id} pendant deux heures</option>)}
    </select></label>}
    <label>Sorties du réseau utilisées pour les flux <select value={readout} onChange={e => setReadout(e.target.value)}>
      <option value="default">Réglage du moteur</option><option value="full_state">File, occupation et charge · expérimental</option>
      <option value="action_state">Effets des actions avec le graphe · expérimental</option>
      <option value="action_observed">Effets des actions sans le graphe · comparaison</option>
      <option value="work_only">Charge seule</option><option value="no_latent">Aucune · comparaison</option>
    </select></label>
    <label>Réception du dernier relevé <select value={delay} onChange={e => setDelay(Number(e.target.value))}>
      <option value={0}>Immédiate</option><option value={7}>Après 7 min</option><option value={35}>Après 35 min</option>
    </select></label>
    <h2>Simuler un changement pour {edge.target}</h2>
    <label>Prêt depuis {edge.source} <input type="range" min="0" max="60" value={dose}
      onChange={e => setDose(Number(e.target.value))} /> <output>{dose} min/h</output></label>{" "}
    <label>Durée <select value={duration} onChange={e => setDuration(Number(e.target.value))}>
      {[30,60,90,120,180,240].map(n => <option key={n} value={n}>{n} min</option>)}</select></label>
    <div>{([
      ["Programme interne", activity, setActivity], ["Anomalie météo", weather, setWeather],
      ["Rassemblement local", gathering, setGathering],
    ] as const).map(([name, value, update]) =>
      <label key={name}>{name} <select value={value} onChange={e => update(Number(e.target.value))}>
        <option value={0}>Bulletin initial</option><option value={1}>Indice +1</option><option value={-1}>Indice −1</option>
      </select>{" "}</label>)}</div>
    {delay > 0 && <p>Au-delà du bulletin initial, les indices de référence valent zéro. Les variations choisies s’appliquent à l’horizon simulé.</p>}
    {failed || __DEMO_ONLY__ ? <p role="status">Le rejeu nécessite l’API locale du world model.</p>
      : pending && <p role="status">Calcul des trajectoires…</p>}
    {result && <div hidden={pending || failed}><ScenarioResult result={result} preferredUnit={edge.target} /></div>}
  </>;
}

function FactualFollowup({result}: {result: OperationalScenarios}) {
  const [file, setFile] = useState<File | null>(null);
  const [receipt, setReceipt] = useState<FactualReceipt | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  useEffect(() => {
    let active = true;
    void api.scenarioOutcome(result.forecast_id).then(r => { if (active && r) setReceipt(r); },
      () => { if (active) setError("Le reçu de suivi n’a pas pu être relu."); });
    return () => { active = false; };
  }, [result.forecast_id]);

  async function submit() {
    if (!file) return;
    setBusy(true);
    setError("");
    try {
      const data = JSON.parse(await file.text());
      if (data.forecast_id !== result.forecast_id || data.hospital_id !== result.hospital_id)
        throw new Error("Le fichier doit identifier cette prévision et cet établissement.");
      if (data.bundle_id != null && data.bundle_id !== result.bundle_id)
        throw new Error("La version du modèle dans le suivi diffère de celle de la prévision.");
      if (!Array.isArray(data.frames) || data.frames.length !== result.target_times.length)
        throw new Error(`Le fichier doit contenir ${result.target_times.length} relevés horodatés.`);
      setReceipt(await api.submitScenarioOutcome(data));
    } catch (e) { setError(e instanceof Error ? e.message : "Suivi refusé."); }
    finally { setBusy(false); }
  }

  return <details><summary>Suivi du plan exécuté</summary>
    {result.bundle_id && <p>Empreinte du modèle émis (<code>bundle_id</code>) <code style={{ overflowWrap: "anywhere" }}>{result.bundle_id}</code></p>}
    {receipt ? <p role="status">Suivi enregistré pour {receipt.horizon_hours} h ·
      {receipt.issued_model_version != null && <> version à l’émission {receipt.issued_model_version} ·</>} version après suivi {receipt.model_version}.
      {" "}{receipt.graph_updated ? "Transition mise à jour." : "Exposition enregistrée."}
      {" "}{receipt.intervals_updated && "Erreurs de prévision ajoutées à la calibration."}</p>
    : journal.authenticated ? <p>Le compte d’intégration transmet le suivi de cette prévision.</p>
    : <><p>Le fichier JSON contient les identifiants de cette prévision et de l’établissement, le plan effectivement exécuté
      (<code>executed_plan_id</code>) ou ses actions réelles (<code>executed_exposure</code>), les relevés par unité
      (<code>frames</code>) et leur date de disponibilité (<code>available_at</code>).</p>
      {result.shift_plan && <p>Déclarer <code>no_op</code> pour le plan consigné ou <code>shift-change</code> pour la priorité modifiée.</p>}
      <label>Suivi observé <input type="file" accept=".json,application/json" onChange={e => setFile(e.target.files?.[0] ?? null)} /></label>
      <button type="button" disabled={busy || !file} onClick={() => void submit()}>Enregistrer le suivi</button></>}
    {error && <p role="alert">{error}</p>}
  </details>;
}

function ArchivedForecast({ id }: { id: string }) {
  const [result, setResult] = useState<OperationalScenarios | null>(null);
  const [error, setError] = useState("");
  useEffect(() => {
    let active = true;
    if (!__DEMO_ONLY__) {
      void api.archivedLatentScenarios(id).then(
        r => { if (active) setResult(r); },
        e => {
          if (active) setError(e instanceof ApiError && e.status === 404
            ? "Cette prévision archivée est introuvable."
            : "L’API locale n’a pas pu restituer la prévision archivée.");
        },
      );
    }
    return () => { active = false; };
  }, [id]);
  return <>
    <p>{result?.shift_plan ? <a href="#/garde">Retour au plan de garde</a> : <a href="#/latent">Ouvrir la garde synthétique</a>}</p>
    {__DEMO_ONLY__ ? <p role="status">La lecture des archives nécessite l’API locale du world model.</p>
      : error ? <p role="alert">{error}</p>
      : result ? <><p>{result.mode === "replay" ? "Rejeu archivé" : "Prévision archivée"} · enregistré le {dateTime.format(new Date(result.recorded_at))} · heures de Paris</p>
          {result.shift_plan ? <><ShiftPlanResult review={result.shift_plan} archived /><a className="btn" href={`#/garde/comparer/${encodeURIComponent(result.forecast_id)}`}>Comparer les effets par unité</a></> : <ScenarioResult result={result} archived />}
          {result.mode === "live" && result.hospital_id && <FactualFollowup key={result.forecast_id} result={result}/>}</>
      : <p role="status">Lecture de la prévision archivée…</p>}
  </>;
}

function duration(hours: number) {
  const minutes = Math.round(hours * 60);
  if (minutes < 60) return `${minutes} min`;
  return `${Math.floor(minutes / 60)} h ${String(minutes % 60).padStart(2, "0")}`;
}

const exitPct = new Intl.NumberFormat("fr-FR", { style: "percent", maximumFractionDigits: 2 });

function exitProbability(p: number) {
  if (p > 0 && p < 0.0001) return "< 0,01 %";
  if (p > 0.9999) return "> 99,99 %";
  return exitPct.format(p);
}

function exampleExit(stay: StayForecast, sample: number, result: OperationalScenarios) {
  const step = stay.example_exit_steps?.[sample];
  if (step === undefined) return "Indisponible";
  if (step === null) return "Encore présent à l’horizon";
  if (step < 0) return "Déjà sorti à la décision";
  const start = step === 0 ? result.decision_at : result.target_times[step - 1]!;
  return `${clock(start)} – ${clock(result.target_times[step]!)}`;
}

function DispatchPanel({result, plan, sample}: {
  result:OperationalScenarios; plan:OperationalScenarios["plans"][number]; sample:number;
}) {
  const dispatch = plan.dispatch;
  if (!dispatch || !result.shared_resources) return null;
  const assets = result.shared_resources.inventory.assets;
  const total = dispatch.effects.reduce((sum,e) => sum + e.added_minutes, 0);
  const time = (m:number) => dateTime.format(minutesAfter(result.observed_at,m));
  const trace = dispatch.examples[Math.max(0,sample)] ?? [];
  const requests = [...new Set(trace.flatMap(x => x.request_id ? [x.request_id] : []))];
  return <section className="delay-panel" aria-label="Concurrence entre unités">
    <h2>Effet sur les sorties des unités en concurrence</h2>
    <p>Transport · {assets.filter(a => a.kind==="transport").length} au total. Capacité SMR · {assets.filter(a => a.kind==="smr").length}.
      Une priorité départage les demandes réalisables au même instant. Les réservations restent protégées.</p>
    <p>Les écarts comparent le plan affiché au maintien sur tous les futurs simulés, jusqu’au départ des séjours concernés, même après l’horizon. Une valeur positive indique un retard.</p>
    <div className="delay-grid">{dispatch.effects.map(e => <article key={e.unit_id}>
      <h3>{e.unit_id} · {e.requests} {e.requests === 1 ? "demande" : "demandes"}</h3>
      <p>Sorties attendues à H{result.horizon_hours} · {num.format(e.expected_exits)} contre {num.format(e.reference_exits)} au maintien</p>
      <strong>{signed.format(e.added_minutes)} min</strong>
      <p>Variation moyenne du délai cumulé de sortie</p>
      <p>{pct.format(e.probability_later)} de risque de retard cumulé</p>
      <p>{num.format(e.mean_wait_minutes)} min d’attente moyenne cumulée avant affectation</p>
    </article>)}</div>
    <p><b>Variation totale pour les séjours du relevé · {signed.format(total)} patients·min</b></p>
    {result.resource_learning && dispatch.resource_steps && <ResourceForecast
      model={result.resource_learning} steps={dispatch.resource_steps} times={result.target_times} samples={result.stay_draws}/>}
    <details><summary>Affectations du futur {Math.max(0,sample)+1} et engagements protégés · horaires à la minute</summary>
      <ul>{assets.flatMap(a => a.blocks.map(b => <li key={a.id+b.start_at}>{a.id} · {b.reason==="confirmed"?"réservation confirmée":"indisponible"} du {dateTime.format(new Date(b.start_at))} au {dateTime.format(new Date(b.end_at))}</li>))}
      {trace.map((x,i) => <li key={i}>{x.asset_id} · {x.source==="active" ? "occupation déjà en cours" :
        x.source==="external" ? `demande extérieure ${x.inherited ? "déjà en attente " : ""}(${x.stream_id}, n° ${requests.indexOf(x.request_id!)+1})` : x.stay_id} du {time(x.start_min)} au {time(x.end_min)}</li>)}</ul>
    </details>
  </section>;
}

function DelayPanel({ model, offers, observedAt }: {
  observedAt: string;
  model: LearnedDelays; offers: OperationalScenarios["plans"][number]["departure_offers"];
}) {
  const labels = {transport:"Transport", smr:"Place en SMR", cleaning:"Bionettoyage"};
  return <section className="delay-panel" aria-label="Délais restants">
    <h2>Délais restants au dernier relevé</h2>
    <p>Rejeu expérimental · Les délais du plan affiché sont comptés à partir du relevé de {clock(observedAt)}. P10 et P90 délimitent l’intervalle central estimé à 80 %.</p>
    <div className="delay-grid">
      {model.estimates_at_census.map(row => {
        const [low, median, high] = row.remaining_p10_p50_p90_minutes;
        const offer = offers?.find(o => o.stay_id === row.subject_id && o.resource === row.resource);
        const fixed = offer && (Date.parse(offer.slot_at) - Date.parse(observedAt)) / 60_000;
        return <article key={[row.resource,row.unit_id,row.subject_id].join("/")}>
          <h3>{labels[row.resource]}</h3>
          <p>{row.unit_id} · {row.subject_id} · {num.format(row.elapsed_minutes)} min écoulées</p>
          <p><strong>{num.format(fixed ?? median!)} min</strong> {offer ? "jusqu’au créneau" : "en médiane"}</p>
          {offer ? <>
            <p>Créneau de remplacement à {clock(offer.slot_at)}</p>
            <p>Sans remplacement, médiane de {num.format(median!)} min.</p>
          </> : <>
            <p>P10 à P90 · {num.format(low!)} à {num.format(high!)} min</p>
            {row.earliest_at && <p>Disponibilité estimée, au plus tôt le {dateTime.format(new Date(row.earliest_at))}.</p>}
            {row.extrapolates && <p>Estimation en partie au-delà du suivi observé.</p>}
          </>}
        </article>;
      })}
    </div>
    <p>{model.estimates_at_census.some(r => r.resource !== "cleaning") &&
      "Pour une sortie, le moteur attend la dernière disponibilité requise, puis ajoute le transfert final. "}
      {model.resources.cleaning && "Pour les lits, il simule séparément l’attente d’une équipe et la durée du nettoyage. Les heures de fin déjà renseignées restent fixes."}</p>
    <details><summary>Historique utilisé pour les délais</summary>
      <p>Dernière réception le {dateTime.format(new Date(model.latest_receipt))}. Le modèle de Weibull tient compte du temps observé pour les opérations encore inachevées.</p>
      <ul>{Object.entries(model.resources).map(([key, fit]) => <li key={key}>{labels[key as keyof typeof labels]} · {fit.completed} opérations terminées et {fit.right_censored} encore en cours au dernier suivi.</li>)}</ul>
    </details>
  </section>;
}

function StayTable({ result, unit, sample, stays, legacy }: {
  result: OperationalScenarios; unit: string; sample: number; stays: StayForecast[]; legacy: boolean;
}) {
  const gap = Date.parse(result.observed_at) < Date.parse(result.decision_at);
  return <details>
    <summary>Durées de séjour · {unit}{legacy ? " · maintien uniquement" : " · plan affiché"}</summary>
    {legacy
      ? <p>Cette prévision conserve uniquement les durées du maintien. Les effets des autres plans sur chaque séjour sont indisponibles.</p>
      : result.shared_resources ? <p>Pour les demandes partagées, les probabilités et durées proviennent directement des {result.stay_draws} futurs du plan affiché.</p>
      : <p>Les probabilités sont calculées pour le plan affiché. La fréquence des sorties sur les {result.stay_draws} futurs simulés peut varier autour de ces valeurs.</p>}
    {gap && <p>Ces séjours étaient confirmés au dernier relevé. Les durées et probabilités de sortie supposent que le patient est encore présent à la décision.</p>}
    <div className="table-wrap">
      <table className="table" aria-label={legacy ? "Séjours du maintien" : "Séjours du plan affiché"}>
        <thead><tr>
          <th>Séjour</th><th>Restant médian</th>
          {!legacy && <th>Sortie sous {result.horizon_hours ?? 4} h</th>}
          {!legacy && sample >= 0 && <th>Sortie dans le futur {sample + 1}</th>}
          {gap && <th>Présence estimée à la décision</th>}
          <th>Intervalle restant à 80 %</th><th>Déjà écoulé</th><th>Total médian</th><th>Sortie sous 24 h</th>
        </tr></thead>
        <tbody>{stays.map(s => <tr key={s.id}>
          <th>{s.id}</th>
          <td>{duration(s.remaining_p10_p50_p90_hours[1]!)}</td>
          {!legacy && <td>{s.exit_within_horizon == null ? "—" : exitProbability(s.exit_within_horizon)}</td>}
          {!legacy && sample >= 0 && <td>{exampleExit(s, sample, result)}</td>}
          {gap && <td>{s.probability_still_present === 1 ? "100 %" : exitProbability(s.probability_still_present)}</td>}
          <td>{s.remaining_interval80_hours.map(duration).join(" – ")}</td>
          <td>{duration(s.elapsed_hours)}</td>
          <td>{duration(s.total_p10_p50_p90_hours[1]!)}</td>
          <td>{exitProbability(s.exit_within_24h)}</td>
        </tr>)}</tbody>
      </table>
    </div>
  </details>;
}

function ScenarioResult({ result, preferredUnit, archived = false }: {
  result: OperationalScenarios; preferredUnit?: string; archived?: boolean;
}) {
  const [unit, setUnit] = useState(preferredUnit && result.unit_ids.includes(preferredUnit) ? preferredUnit : result.unit_ids[0]!);
  const [choice, setChoice] = useState("");
  const [sample, setSample] = useState(-1);
  const i = result.unit_ids.indexOf(unit);
  const limits = result.thresholds[unit];
  const selected = result.plans.find(p => p.id === result.selected_plan)!;
  const review = result.plans.find(p => p.id === result.review_plan_id);
  const shown = result.plans.find(p => p.id === choice) ?? selected;
  const path = sample >= 0 ? shown.examples[sample]! : shown.mean;
  const cell = shown.first_incident_mass.flatMap((rows, h) =>
    rows.flatMap((wards, w) => wards.map((p, k) => ({ h, w, k, p })))).sort((a, b) => b.p - a.p)[0];
  const confirmed = result.observed_tensions.filter(t => t.unit_id === unit);
  const observed = result.observed_state[i]!;
  const estimated = result.decision_state_mean[i]!;
  const gap = Date.parse(result.observed_at) < Date.parse(result.decision_at);
  const legacyStays = shown.stay_overrides === undefined;
  const overrides = new Map(shown.stay_overrides?.map(s => [s.id, s]));
  const stays = result.stays.filter(s => s.unit_id === unit).map(s => overrides.get(s.id) ?? s);
  const canSplitExits = !legacyStays && !!result.stay_draws && stays.every(s =>
    s.exit_draws_by_step?.length === path.length && (sample < 0 || s.example_exit_steps?.[sample] !== undefined));
  const censusExits = (h: number) => sample < 0
    ? stays.reduce((sum, s) => sum + s.exit_draws_by_step![h]!, 0) / result.stay_draws!
    : stays.filter(s => s.example_exit_steps![sample] === h).length;
  const elapsedHorizon = result.recommendation_status === "elapsed_horizon";
  const issued = Date.parse(result.issued_at);
  const delayedDelivery = issued > Date.parse(result.decision_at);
  const eligible = result.plans.filter(p => p.available_to_recommend).length;
  const olderArchive = archived && !selected.unit_wait_effects;
  const planHeading = result.delay_learning ? "Plan retenu dans le rejeu expérimental" : olderArchive ? "Choix archivé" : "Plan recommandé";
  const scope = selected.unit_wait_effects ? "exécutables à l’émission qui respectent les tolérances de chaque unité" : "encore réalisables à l’émission";
  const onlyPlan = selected.unit_wait_effects ? " est le seul plan exécutable à l’émission qui respecte les tolérances de chaque unité." : " est le seul plan réalisable à l’émission.";
  return <>
    <p>Mesure le <time dateTime={result.observed_at}>{dateTime.format(new Date(result.observed_at))}</time>
      {" · reçue le "}<time dateTime={result.observations_available_at}>{dateTime.format(new Date(result.observations_available_at))}</time>
      {" · décision le "}<time dateTime={result.decision_at}>{dateTime.format(new Date(result.decision_at))}</time>
      {result.mode === "live" && <>{" · prévision émise le "}<time dateTime={result.issued_at}>{dateTime.format(new Date(result.issued_at))}</time></>}.
      {" "}{!archived && <a href={`#/latent/${encodeURIComponent(result.forecast_id)}`}>Ouvrir cette prévision archivée</a>}</p>
    <p><a className="btn" href={`#/garde/comparer/${encodeURIComponent(result.forecast_id)}`}>Comparer les plans entre unités</a></p>
    <label>Unité <select value={unit} onChange={e => setUnit(e.target.value)}>{result.unit_ids.map(u => <option key={u}>{u}</option>)}</select></label>
    <h2>État de l’unité {unit}</h2>
    {archived && result.flow_readout && <p>Prévision archivée sur {result.horizon_hours ?? 4} h avec le réglage « {flowNames[result.flow_readout]} ».</p>}
    <p>Dernier relevé confirmé · {stateSummary(observed)}</p>
    {result.bed_availability === "immediate_after_discharge" && <p>Sans inventaire de bionettoyage, la simulation compte chaque lit libéré comme immédiatement prêt.</p>}
    {result.observed_bed_availability?.[unit] && <p>Au relevé, {result.observed_bed_availability[unit]!.unavailable} lits à nettoyer ou en cours et {result.observed_bed_availability[unit]!.ready} lits prêts.</p>}
    <p>{confirmed.length ? `Seuils atteints au relevé : ${confirmed.map(t => names[t.resource] ?? t.resource).join(", ")}.` : "Aucun seuil atteint au dernier relevé."}</p>
    {gap && <>
      <p>Estimation à la décision · {stateSummary(estimated)}</p>
      <p>La période sans relevé est simulée à partir des arrivées récentes, avec des indices d’activité, de météo et de rassemblement neutres.</p>
      {result.retrospective.length > 1 && <details><summary>Estimations entre le relevé et la décision</summary>
        <ul>{result.retrospective.map(point => <li key={point.at}><time dateTime={point.at}>{clock(point.at)}</time>
          {" · "}{stateSummary(point.mean[i]!)}</li>)}</ul>
      </details>}
    </>}
    {result.shared_resources ? <><h2>Comparaison expérimentale</h2><p>Choisissez une priorité de sortie pour voir les effets sur les autres unités. Aucun plan opérationnel recommandé.</p></> : elapsedHorizon
      ? <><h2>Recommandation indisponible</h2><p>L’horizon simulé était écoulé à l’émission de la prévision.</p></>
      : <>{review && <section aria-label="Arbitrage entre unités">
        <h2>Plan à arbitrer</h2>
        <p><strong>{planName(review, result.action_reference_at)}</strong> réduirait davantage l’attente totale dans la première simulation.
          {review.requires_unit_review && " Le plan dépasse la tolérance des unités suivantes."}
          {review.benefit_unconfirmed && " La seconde simulation ne confirme pas un gain positif."}</p>
        <ul>{Object.entries(review.verification?.unit_wait_effects ?? review.unit_wait_effects ?? {}).filter(([, effect]) => effect.requires_review).map(([uid, effect]) =>
          <li key={uid}>{uid} · {signed.format(effect.expected_added_patient_minutes)} patients·min en moyenne · dépassement dans {pct.format(effect.probability_above_limit)} des futurs simulés.</li>
        )}</ul>
        <button type="button" onClick={() => setChoice(review.id)}>Comparer le plan à arbitrer</button>
      </section>}
        <h2>{review && !result.delay_learning ? "Plan applicable en attendant l’arbitrage" : planHeading}</h2><p>
          <strong>{planName(selected, result.action_reference_at)}</strong>
          {eligible === 1 ? onlyPlan : ` minimise l’attente moyenne parmi les ${eligible} plans ${scope}.`}
          {" "}{result.plans.length} {result.plans.length === 1 ? "plan simulé." : "plans simulés."}
        </p></>}
    {olderArchive && <p>Cette émission a été archivée avant l’introduction du contrôle d’attente par unité.</p>}
    <label className="latent-plan-choice">Plan affiché <select value={result.plans.some(p => p.id === choice) ? choice : ""}
      onChange={e => setChoice(e.target.value)}>
      <option value="">{result.shared_resources ? "Maintenir les affectations" : elapsedHorizon ? "Référence" : result.delay_learning ? "Choix simulé" : review ? "Plan applicable" : olderArchive ? "Choix archivé" : "Recommandation"}</option>
      {result.plans.map(p => <option key={p.id} value={p.id}>{planName(p, result.action_reference_at)}</option>)}
    </select></label>
    <DispatchPanel result={result} plan={shown} sample={sample}/>
    {result.delay_learning && <DelayPanel observedAt={result.observed_at} model={result.delay_learning} offers={shown.departure_offers} />}
    {!elapsedHorizon && !(shown.executable_at_issue ?? shown.available_to_recommend) && <p>
      Le début de ce plan précède l’émission. Son gain correspond à une hypothèse rétrospective.
    </p>}
    {shown.executable_at_issue && shown.requires_unit_review && <p>Ce plan nécessite un arbitrage entre unités avant son application.</p>}
    <p>{num.format(shown.expected_wait_patient_minutes)} patients·min d’attente simulée sur l’horizon · gain de {num.format(shown.gain_vs_no_op)} patients·min face au maintien · risque d’aggraver l’attente {pct.format(shown.probability_worse)}.</p>
    {result.stays.filter(s => overrides.has(s.id)).map(before => {
      const after = overrides.get(before.id)!;
      const from = before.remaining_p10_p50_p90_hours[1]!;
      const to = after.remaining_p10_p50_p90_hours[1]!;
      const change = Math.round((to - from) * 60);
      return <p key={before.id}><strong>{before.id} · {before.unit_id}</strong> · Sortie médiane dans {duration(to)}
        {change === 0 ? " · inchangée face au maintien à la minute près" :
          ` au lieu de ${duration(from)} avec le maintien (${signed.format(change)} min)`}.
        {unit !== before.unit_id && <>{" "}<button type="button" onClick={() => setUnit(before.unit_id)}>Voir l’unité {before.unit_id}</button></>}
      </p>;
    })}
    {shown.verification && <p>Vérification sur {shown.verification.samples} futurs supplémentaires · borne inférieure estimée du gain moyen à 95 % : {signed.format(shown.verification.gain_lower_95)} patients·min.</p>}
    {shown.unit_wait_effects && <div className="table-wrap"><table className="table">
      <caption>Effet du plan affiché sur l’attente de chaque unité face au maintien{shown.verification ? " · seconde simulation" : ""}</caption>
      <thead><tr><th>Unité</th><th>Écart moyen (patients·min)</th><th>Risque de hausse</th><th>Tolérance (patients·min)</th><th>Risque de dépassement</th><th>Risque toléré</th><th>Décision</th></tr></thead>
      <tbody>{Object.entries(shown.verification?.unit_wait_effects ?? shown.unit_wait_effects).map(([uid, effect]) => {
        const limit = result.thresholds[uid];
        return <tr key={uid}><th scope="row">{uid}</th><td>{signed.format(effect.expected_added_patient_minutes)}</td><td>{pct.format(effect.probability_worse)}</td>
          <td>{limit?.max_added_wait_patient_minutes == null ? "—" : num.format(limit.max_added_wait_patient_minutes)}</td><td>{pct.format(effect.probability_above_limit)}</td>
          <td>{limit?.max_wait_exceedance_probability == null ? "—" : pct.format(limit.max_wait_exceedance_probability)}</td><td>{effect.requires_review ? "Arbitrage requis" : "Dans la tolérance"}</td></tr>;
      })}</tbody>
    </table></div>}
    <h2>{delayedDelivery ? "Premier franchissement dans l’horizon simulé" : "Premier franchissement futur"}</h2>
    {cell && cell.p > 0 && <p>{names[result.risk_resources[cell.k]!] ?? result.risk_resources[cell.k]} · unité {result.unit_ids[cell.w]} · créneau se terminant à <time dateTime={result.target_times[cell.h]}>{clock(result.target_times[cell.h]!)}</time> · {pct.format(cell.p)} des futurs pour cette première localisation.</p>}
    <p>Probabilité de traverser l’horizon de {result.horizon_hours ?? 4} h sans nouveau franchissement : {pct.format(shown.no_new_incident_probability)}.</p>
    <h2>Trajectoire {delayedDelivery ? "simulée" : "future"} de {unit}</h2>
    {shown.cleaning_block_probability && <p>Sur l’horizon, la probabilité maximale par demi-heure d’avoir des patients en attente, des lits à nettoyer et aucun lit prêt atteint {pct.format(Math.max(...shown.cleaning_block_probability.map(row => row[i]!)))} pour {unit}.</p>}
    <label>Trajectoire <select value={sample} onChange={e => setSample(Number(e.target.value))}><option value={-1}>Moyenne</option>{shown.examples.map((_,j) => <option key={j} value={j}>Futur {j+1}</option>)}</select></label>
    {limits && <p>Seuils de tension pour {unit} : {limits.queue_patients} patients en attente, {pct.format(limits.occupied_fraction)} de lits occupés ou {num.format(limits.outstanding_nursing_minutes)} minutes de soins IDE en attente.</p>}
    {canSplitExits && <p>Les sorties incluent les séjours du dernier relevé et les admissions ultérieures. Chaque ligne couvre 30 minutes.</p>}
    <div className="table-wrap">
      <table className="table">
        <thead><tr>
          <th>Fin du créneau</th>{delayedDelivery && <th>Créneau à l’émission</th>}<th>Arrivées / 30 min</th><th>Sorties</th>{canSplitExits && <th>Dont séjours du dernier relevé</th>}<th>En attente</th>
          <th>Lits occupés</th>{result.bed_availability === "clean_after_discharge" && <><th>Lits à nettoyer ou en cours</th><th>Lits prêts</th></>}<th>Soins en attente</th><th>Risque file / lits / IDE</th>
        </tr></thead>
        <tbody>{path.map((units, h) => {
          const row = units[i]!;
          const target = result.target_times[h]!;
          const start = h === 0 ? result.decision_at : result.target_times[h - 1]!;
          return <tr key={target}>
            <th><time dateTime={target}>{clock(target)}</time></th>
            {delayedDelivery && <td>{Date.parse(target) <= issued ? "Échu" : Date.parse(start) < issued ? "Entamé" : "À venir"}</td>}
            <td>{num.format(row[3]!)}</td>
            <td>{num.format(row[5]!)}</td>
            {canSplitExits && <td>{num.format(censusExits(h))}</td>}
            <td>{num.format(row[0]!)}</td>
            <td>{num.format(row[1]!)}</td>
            {result.bed_availability === "clean_after_discharge" && <><td>{num.format(row[6]!)}</td><td>{num.format(row[7]!)}</td></>}
            <td>{num.format(row[2]!)} min</td>
            <td>{shown.risks[h]![i]!.map(x => pct.format(x)).join(" / ")}</td>
          </tr>;
        })}</tbody>
      </table>
    </div>
    {shown.lower90 && shown.upper90 && <details><summary>Intervalles à 90 % · {unit}</summary>
      <p>{result.interval_source === "local_factual_residuals" ? "Calibration sur les erreurs observées dans cet établissement." : "Intervalles issus des futurs simulés."}</p>
      <div className="table-wrap"><table className="table"><thead><tr><th>Échéance</th><th>File</th><th>Occupation</th><th>Charge IDE (min)</th><th>Gardes de calibration</th></tr></thead>
        <tbody>{shown.lower90.map((units,h) => <tr key={result.target_times[h]}><th>{clock(result.target_times[h]!)}</th>
          {units[i]!.map((lo,k) => <td key={k}>{num.format(lo)} – {num.format(shown.upper90![h]![i]![k]!)}</td>)}
          <td>{shown.calibration_origins_by_lead?.[h] ?? 0}</td></tr>)}</tbody></table></div>
    </details>}
    <StayTable result={result} unit={unit} sample={sample} stays={stays} legacy={legacyStays} />
  </>;
}

export function LatentForecast({ archiveId = null }: { archiveId?: string | null }) {
  return <section className="section" aria-labelledby="latent-title">
    <header className="page-head"><h1 id="latent-title">Tensions et trajectoires</h1></header>
    {archiveId ? <ArchivedForecast key={archiveId} id={archiveId} /> : <><p><a href="#/garde">Tester mon plan de garde</a> · <a href="#/garde/comparer">Comparer les plans sur une garde fictive</a></p><SyntheticShift /></>}
  </section>;
}

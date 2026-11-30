import { useEffect, useRef, useState } from "react";
import { api, ApiError } from "../api/client";
import type {
  ComputerUseExercise,
  ComputerUseTask,
  ShiftEvidence,
  ShiftPlanInput,
  ShiftPlanReview,
} from "../api/types";
import { ComputerUse } from "./ComputerUse";
import demo from "../fixtures/shift-plan-demo.json";
import { clock } from "../domain/view";
import "../styles/decision.css";

const number = new Intl.NumberFormat("fr-FR", { maximumFractionDigits: 1 });
const percent = new Intl.NumberFormat("fr-FR", { style: "percent", maximumFractionDigits: 0 });
const stamp = new Intl.DateTimeFormat("fr-FR", {
  dateStyle: "medium", timeStyle: "short", timeZone: "Europe/Paris",
});
const referenceName = (unit: string | null) => unit ? `Priorité à ${unit}` : "Ordre de passage en vigueur";

interface Packet {
  origin: {at: string; hospital_id: string; wards: Array<{id: string}>};
  bed_turnover: {teams: number};
  departure_bookings?: Array<{stay_id: string; transport_at: string; smr_at: string}>;
  shift_plan: ShiftPlanInput;
}

function isTimestamp(value: unknown): boolean {
  return typeof value === "string" && Number.isFinite(Date.parse(value));
}

function shiftTimestamps<T>(value: T, milliseconds: number): T {
  if (typeof value === "string" && /^\d{4}-\d{2}-\d{2}T/.test(value) && isTimestamp(value)) {
    return new Date(Date.parse(value) + milliseconds).toISOString() as T;
  }
  if (Array.isArray(value)) return value.map(item => shiftTimestamps(item, milliseconds)) as T;
  if (value && typeof value === "object") {
    return Object.fromEntries(
      Object.entries(value).map(([key, item]) => [key, shiftTimestamps(item, milliseconds)]),
    ) as T;
  }
  return value;
}

function readPacket(value: unknown): Packet {
  const p = value as Partial<Packet> | null;
  const plan = p?.shift_plan;
  const wards = p?.origin?.wards;
  if (!p?.origin || typeof p.origin.hospital_id !== "string" || !plan ||
      !Number.isInteger(p.bed_turnover?.teams) || !Array.isArray(wards) ||
      wards.length !== 2 || !wards.every(w => typeof w?.id === "string")) {
    throw new Error("Le point lits doit contenir deux unités, leur inventaire de bionettoyage et le plan consigné.");
  }
  const units = new Set(wards.map(w => w.id));
  if (units.size !== 2 || !units.has(plan.alternative_unit_id) ||
      plan.planned_unit_id === plan.alternative_unit_id ||
      (plan.planned_unit_id !== null && !units.has(plan.planned_unit_id))) {
    throw new Error("Les deux priorités de bionettoyage doivent correspondre aux unités du point lits.");
  }
  if (![p.origin.at, plan.recorded_at, plan.start_at, plan.end_at].every(isTimestamp)) {
    throw new Error("Vérifiez les dates du point lits et du créneau de garde.");
  }
  if (p.departure_bookings != null && (!Array.isArray(p.departure_bookings) ||
      !p.departure_bookings.every(b => typeof b?.stay_id === "string" &&
        isTimestamp(b.transport_at) && isTimestamp(b.smr_at)))) {
    throw new Error("Chaque réservation doit préciser le séjour, l’heure du transport et celle de la place d’aval.");
  }
  return p as Packet;
}

function Effects({ evidence, limits }: { evidence: ShiftEvidence; limits: ShiftPlanReview["limits"] }) {
  return <div className="table-wrap"><table className="table">
    <caption>Effet du changement face au plan consigné sur quatre heures</caption>
    <thead><tr><th>Unité</th><th>Attente cumulée estimée</th><th>Tolérance de hausse</th><th>Risque de dépassement / accepté</th></tr></thead>
    <tbody>{Object.entries(evidence.unit_wait_effects).map(([unit, e]) => {
      const delta = e.expected_added_patient_minutes;
      return <tr key={unit}><th scope="row">{unit}</th>
        <td>{delta === 0 ? "Identique" : `${number.format(Math.abs(delta))} min-patients ${delta > 0 ? "en plus" : "en moins"}`}</td>
        <td>{number.format(limits[unit]!.added_minutes)} min-patients</td>
        <td>{percent.format(e.probability_above_limit)} / {percent.format(limits[unit]!.exceedance_probability)}
          {e.requires_review && " · limite dépassée dans au moins une simulation"}</td>
      </tr>;
    })}</tbody>
  </table></div>;
}

const reasons: Record<ShiftPlanReview["status"], string> = {
  window_closed: "Le créneau avait commencé à l’émission de la comparaison.",
  keep_unit_limit: "Le changement dépasse la tolérance d’au moins une unité.",
  keep_unconfirmed: "Les simulations ne confirment pas un gain d’attente pour les deux unités prises ensemble.",
  keep_unresolved: "Le choix dépend de l’horaire du transport et le délai de confirmation ne permet plus de trancher à temps.",
  confirm_transport: "Le choix entre les deux priorités dépend de l’horaire de ce transport.",
  change_supported: "Le gain est confirmé dans les tirages supplémentaires et les deux unités restent dans leurs tolérances simulées.",
};

interface ReceiptClock {
  serverTime: number;
  requestStarted: number;
  wallStarted: number;
}

function currentTime(clock?: ReceiptClock): number {
  if (!clock) return Date.now();
  // Include time spent in transit and computing. Wall elapsed also covers a sleeping tab.
  return clock.serverTime + Math.max(performance.now() - clock.requestStarted, Date.now() - clock.wallStarted);
}

export function ShiftPlanResult({ review, archiveId, archived = false, receiptClock }: {
  review: ShiftPlanReview; archiveId?: string; archived?: boolean; receiptClock?: ReceiptClock;
}) {
  const { nominal, delayed, transport_check: check } = review;
  const historical = archived || Boolean(review.live_record && !receiptClock);
  const deadline = !historical && review.live_record
    ? (review.status === "confirm_transport" ? check?.answer_by : review.status === "change_supported" ? review.start_at : undefined)
    : undefined;
  const [now, setNow] = useState(() => currentTime(receiptClock));
  useEffect(() => {
    if (!deadline) return;
    const expires = Date.parse(deadline);
    let timer: number;
    const refresh = () => {
      window.clearTimeout(timer);
      const current = currentTime(receiptClock);
      setNow(current);
      if (current < expires) timer = window.setTimeout(refresh, Math.ceil(expires - current));
    };
    refresh();
    window.addEventListener("focus", refresh);
    document.addEventListener("visibilitychange", refresh);
    return () => {
      window.clearTimeout(timer);
      window.removeEventListener("focus", refresh);
      document.removeEventListener("visibilitychange", refresh);
    };
  }, [deadline, receiptClock]);
  const status = deadline && now >= Date.parse(deadline)
    ? (review.status === "confirm_transport" ? "keep_unresolved" : "window_closed") : review.status;
  let headline = "Conserver le plan consigné";
  if (status === "change_supported") headline = historical
    ? `Priorité à ${review.alternative_unit_id} proposée à l’émission` : `Examiner la priorité à ${review.alternative_unit_id}`;
  if (status === "confirm_transport") headline = historical
    ? "Confirmation du transport demandée à l’émission" : "Vérifier le transport avant de modifier le plan";
  return <section className="panel ds-primary" aria-label="Comparaison du plan de garde">
    <div className="panel__body ds-stack">
      <h2 className="ds-h2">{headline}</h2><p>{status === "window_closed" && review.status !== "window_closed"
        ? "L’heure prévue pour modifier la priorité est passée." : reasons[status]}</p>
      <p><strong>{referenceName(review.planned_unit_id)}</strong> consignée le {stamp.format(new Date(review.recorded_at))}.
        {" "}La variante donne la priorité à {review.alternative_unit_id} de {clock(review.start_at)} à {clock(review.end_at)}.</p>
      {review.live_record && <p>Plan initial reçu avant calcul le {stamp.format(new Date(review.live_record.received_at))}.</p>}
      {status === "confirm_transport" && check && (historical
        ? <p>La réponse pour le transport {check.stay_id} était attendue avant {clock(check.answer_by)}.</p>
        : <p><strong>Confirmer l’horaire du transport {check.stay_id} avant {clock(check.answer_by)}.</strong>
          {" "}Conserver le plan en attendant la réponse.</p>)}
      <Effects evidence={nominal} limits={review.limits} />
      <details><summary>Transport, règle de comparaison et incertitude</summary>
        {review.bookings.map(b => <p key={b.stay_id}>{b.unit_id} · séjour {b.stay_id} · transport réservé à {clock(b.transport_at)} · place d’aval disponible à {clock(b.smr_at)}.</p>)}
        {delayed && check && <p>Avec le transport à {clock(check.delayed_transport_at)}, la simulation conduit à
          {" "}<strong>{delayed.supports_change ? `examiner la priorité à ${review.alternative_unit_id}` : "conserver le plan"}</strong>.
          {" "}Avec le créneau réservé, elle conduit à {nominal.supports_change ? "examiner le changement" : "conserver le plan"}.</p>}
        <p>La règle qui donne la priorité à l’unité du lit libéré en attente de nettoyage depuis le plus longtemps
          conduirait à {review.rule_plan_id === "shift-change" ? `prioriser ${review.alternative_unit_id}` : "conserver le plan"}.</p>
        <p>Le gain total estimé avec le créneau réservé est de {number.format(nominal.gain_patient_minutes)} min-patients.
          {" "}Sur les {review.samples} tirages appariés de vérification, sa borne inférieure à 95 % est de {number.format(nominal.gain_lower_95)} min-patients.</p>
      </details>
      {archiveId && <a href={`#/latent/${encodeURIComponent(archiveId)}`}>Relire cette comparaison archivée</a>}
    </div>
  </section>;
}

function ShiftEditor({ packet, synthetic }: { packet: Packet; synthetic: boolean }) {
  const input = packet.shift_plan;
  const units = packet.origin.wards.map(w => w.id);
  const [planned, setPlanned] = useState(input.planned_unit_id ?? "");
  const [editedAt, setEditedAt] = useState(input.recorded_at);
  const [other, setOther] = useState(input.alternative_unit_id);
  const [live, setLive] = useState(false);
  const [computerUse, setComputerUse] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [result, setResult] = useState<{
    review: ShiftPlanReview;
    archiveId?: string;
    receiptClock?: ReceiptClock;
    computerUse?: ComputerUseTask;
  } | null>(null);
  const delivery = useRef<{body: string; key: string} | null>(null);
  const exercise = useRef<ComputerUseExercise | null>(null);
  const alternate = planned ? units.find(id => id !== planned)! : other;

  async function compare() {
    setError("");
    setBusy(true);
    try {
      if (__DEMO_ONLY__) {
        const reviews = demo.reviews as Record<string, ShiftPlanReview>;
        setResult({ review: reviews[planned]! });
      } else {
        const recorded = (planned || null) === input.planned_unit_id ? input.recorded_at
          : live ? editedAt : packet.origin.at;
        let body = { ...packet, shift_plan: { ...input, planned_unit_id: planned || null,
          alternative_unit_id: alternate, recorded_at: recorded } };
        let sandbox: ComputerUseExercise | null = null;
        if (live && computerUse) {
          sandbox = exercise.current ?? await api.createComputerUseExercise();
          exercise.current = sandbox;
          const offset = Date.parse(sandbox.anchor) - Date.parse(packet.origin.at);
          body = shiftTimestamps(body, offset);
          body = {...body, origin: {...body.origin, hospital_id: sandbox.site}};
        }
        if (live) {
          const serialized = JSON.stringify(body);
          if (delivery.current?.body !== serialized) delivery.current = {body: serialized, key: crypto.randomUUID()};
        }
        let receiptClock: ReceiptClock | undefined;
        const requestStarted = performance.now();
        const wallStarted = Date.now();
        const response = live ? await api.latentScenarios(body, delivery.current!.key, at => {
          if (isTimestamp(at)) receiptClock = {serverTime: Date.parse(at), requestStarted, wallStarted};
        }) : await api.replayLatentScenarios(body);
        if (!response.shift_plan) throw new Error("Cette version de l’API ne prend pas en charge le plan de garde.");
        const task = live && sandbox
          ? await api.publishComputerUse(sandbox.key, response.forecast_id, sandbox.operator_token)
          : undefined;
        setResult({
          review: response.shift_plan,
          archiveId: response.forecast_id,
          receiptClock,
          computerUse: task,
        });
      }
    } catch (e) {
      setError(e instanceof ApiError && e.status === 409 && e.detail.includes("Idempotency key") ? "Cet envoi a déjà été associé à un autre point lits."
        : e instanceof ApiError && e.status === 409 ? "Un plan initial est déjà consigné pour ces unités et ce créneau."
        : e instanceof ApiError && e.status === 422 && e.detail.includes("shift window has already started") ? "Le créneau a déjà commencé. Le plan consigné reste la référence."
        : e instanceof ApiError && e.status === 422 ? "Point lits refusé. Vérifiez les horaires, les deux unités et la disponibilité des informations."
        : e instanceof ApiError || e instanceof TypeError ? "La comparaison nécessite l’API locale du world model et ses poids synthétiques."
        : e instanceof Error ? e.message : "La comparaison n’a pas abouti.");
    } finally { setBusy(false); }
  }

  return <>
    <p>{synthetic ? "Garde synthétique" : packet.origin.hospital_id} · {stamp.format(new Date(packet.origin.at))} · heures de Paris
      {" · "}{packet.bed_turnover.teams} équipe{packet.bed_turnover.teams > 1 ? "s" : ""} de bionettoyage</p>
    {result ? <>
      <ShiftPlanResult {...result} />
      {result.computerUse ? <ComputerUse key={result.computerUse.episode} initial={result.computerUse}
        viewer={exercise.current?.viewer_token} operator={exercise.current?.operator_token} /> : null}
      {!live && <button type="button" className="btn btn--quiet" onClick={() => setResult(null)}>Modifier le plan et rejouer</button>}
    </> : <form className="ds-form" onSubmit={e => { e.preventDefault(); if (!busy) void compare(); }}>
      <fieldset disabled={busy}><legend>Plan du point lits</legend>
        <label>Priorité de bionettoyage prévue<select className="select" value={planned}
          onChange={e => { setPlanned(e.target.value); setEditedAt(new Date().toISOString()); }}>
          {!synthetic && <option value="">Ordre de passage en vigueur</option>}
          {units.map(u => <option key={u} value={u}>{u}</option>)}
        </select></label>
        <p>Créneau de {clock(input.start_at)} à {clock(input.end_at)}.</p>
        {packet.departure_bookings?.map(b => <p key={b.stay_id}>Séjour {b.stay_id} · transport réservé à {clock(b.transport_at)} · place d’aval disponible à {clock(b.smr_at)}.</p>)}
        {planned ? <p>La variante donne la priorité à <strong>{alternate}</strong> sur ce même créneau.</p>
          : <label>Unité à prioriser dans la variante<select className="select" value={other} onChange={e => setOther(e.target.value)}>
            {units.map(u => <option key={u}>{u}</option>)}</select></label>}
        <label className="ds-check"><input type="checkbox" checked={live}
          onChange={e => {
            setLive(e.target.checked);
            if (!e.target.checked) setComputerUse(false);
          }} />
          {synthetic ? "Consigner cet exercice sur l’API locale" :
            "Consigner en observation à l’heure actuelle sur l’API locale"}</label>
        {synthetic && live && <label className="ds-check"><input type="checkbox"
          checked={computerUse} onChange={e => {
            setComputerUse(e.target.checked);
            delivery.current = null;
            exercise.current = null;
          }} />
          Préparer un exercice Computer Use sur un poste fictif</label>}
      </fieldset>
      <button className="btn btn--primary" type="submit" disabled={busy}>{busy ? "Comparaison en cours…" : live ? "Consigner et comparer" : "Tester ce plan sur quatre heures"}</button>
      {error && <p role="alert">{error}</p>}
    </form>}
  </>;
}

type PointLitsImport =
  | { state: "demo" }
  | { state: "reading"; name: string }
  | { state: "ready"; packet: Packet; revision: number }
  | { state: "invalid"; name: string; reason: string };

export function ShiftPlan() {
  const [source, setSource] = useState<PointLitsImport>({state: "demo"});
  const currentFile = useRef(0);

  async function load(file: File) {
    const revision = ++currentFile.current;
    setSource({state: "reading", name: file.name});
    try {
      const packet = readPacket(JSON.parse(await file.text()));
      if (revision === currentFile.current) setSource({state: "ready", packet, revision});
    } catch (e) {
      if (revision === currentFile.current) setSource({
        state: "invalid", name: file.name,
        reason: e instanceof Error && !(e instanceof SyntaxError) ? e.message : "Fichier JSON illisible.",
      });
    }
  }

  return <section className="section ds-page ds-stack" aria-labelledby="shift-title">
    <header className="page-head"><h1 id="shift-title">Tester mon plan de garde</h1>
      <p>À quel service donner la priorité pour le bionettoyage, et avec quel effet sur l’attente dans l’autre unité ?</p></header>
    {!__DEMO_ONLY__ && <p><a className="btn btn--quiet" href="#/atelier">Ouvrir l’atelier d’actions</a>
      {" "}Planning, missions, orientations, lits et flux sur postes fictifs.</p>}
    {source.state === "demo" && <ShiftEditor key="demo" packet={demo.packet} synthetic />}
    {source.state === "ready" && <ShiftEditor key={source.revision} packet={source.packet} synthetic={false} />}
    {!__DEMO_ONLY__ && <details><summary>Charger un point lits</summary>
      <p><a download="point-lits-synthetique.json" href={`data:application/json;charset=utf-8,${encodeURIComponent(JSON.stringify(demo.packet, null, 2))}`}>Télécharger le point lits d’exemple</a></p>
      <label>Fichier JSON du point lits <input type="file" accept=".json,application/json"
        onChange={e => { const f = e.target.files?.[0]; if (f) void load(f); e.target.value = ""; }} /></label>
      {source.state === "reading" && <p role="status">Lecture de {source.name}…</p>}
      {source.state === "invalid" && <p role="alert">{source.name} · {source.reason}</p>}
      {source.state !== "demo" && <button type="button" className="btn btn--quiet" onClick={() => {
        currentFile.current++;
        setSource({state: "demo"});
      }}>Revenir à la garde synthétique</button>}
    </details>}
  </section>;
}

import { useState } from "react";
import type { ResourceLearning, ResourceStep } from "../api/types";

const num = new Intl.NumberFormat("fr-FR",{maximumFractionDigits:1});
const pct = new Intl.NumberFormat("fr-FR",{style:"percent",maximumFractionDigits:1});
const signed = new Intl.NumberFormat("fr-FR",{signDisplay:"exceptZero",maximumFractionDigits:1});
const stamp = new Intl.DateTimeFormat("fr-FR",{
  timeZone:"Europe/Paris",day:"numeric",month:"short",hour:"2-digit",minute:"2-digit",
});
function duration(minutes:number) {
  if (minutes<120) return `${num.format(minutes)} min`;
  const rounded=Math.round(minutes);
  return `${Math.floor(rounded/60)} h` + (rounded%60 ? ` ${rounded%60} min` : "");
}
const name = (kind:string) => kind==="transport" ? "Transport" : "Places en SMR";

export function ResourceForecast({model,steps,times,samples}:{
  model:ResourceLearning; steps:ResourceStep[]; times:string[]; samples?:number;
}) {
  const [selected,setSelected] = useState(-1);
  const index = selected<0 || selected>=steps.length ? steps.length-1 : selected;
  const step = steps[index];
  if (!step) return null;
  const demand = Object.entries(model.model.demand);
  return <section className="resource-forecast" aria-label="Disponibilité future des ressources">
    <h3>Quand les ressources se libèrent-elles ?</h3>
    {model.active.length>0 && <>
      <p>Temps restant au relevé du parc du {stamp.format(new Date(model.observed_at))}. Une ressource libérée peut être réaffectée immédiatement.</p>
      <div className="delay-grid">{model.active.map(a => {
        const [low,median,high]=a.remaining_minutes;
        return <article key={a.asset_id}>
          <h4>{a.asset_id} · en cours depuis {duration(a.elapsed_minutes)}</h4>
          <strong>{duration(median!)}</strong> avant restitution en médiane
          <p>P10 à P90 · {duration(low!)} à {duration(high!)}</p>
          {a.extrapolates && <p>Estimation en partie au-delà du suivi observé.</p>}
        </article>;
      })}</div>
    </>}
    <label>Disponibilité du plan à <select value={index} onChange={e=>setSelected(Number(e.target.value))}>
      {times.map((t,i)=><option key={t} value={i}>{stamp.format(new Date(t))} · +{30*(i+1)} min</option>)}
    </select></label>
    <p>État juste avant l’heure choisie, sur {samples} futurs simulés. Une fréquence de 100 % reste incertaine.</p>
    <div className="delay-grid">{Object.entries(step.resources).map(([kind,r])=><article key={kind}>
      <h4>{name(kind)}</h4>
      <strong>{pct.format(r.probability_none_usable)}</strong> des futurs sans capacité mobilisable
      <p>Capacité libre · {num.format(r.mean_free)} · mobilisable · {num.format(r.mean_usable)}</p>
      <p>Depuis la décision · {num.format(r.mean_starts)} prises en charge et {num.format(r.mean_releases)} restitutions simulées, hors créneaux protégés.</p>
    </article>)}</div>
    <p>Pour une occupation de durée incertaine, une ressource libre devient mobilisable après son dernier engagement protégé. Il faut encore vérifier sa compatibilité avec chaque demande.</p>
    {demand.length ? <>
      <h4>Demandes extérieures aux unités suivies</h4>
      <p>Demandes déjà en attente au relevé du parc · {model.waiting_at_inventory}.</p>
      {model.suspensions.map(s=><p key={s.stream_id+s.start_at}>Nouvelles demandes suspendues pour {s.stream_id} du {stamp.format(new Date(s.start_at))} au {stamp.format(new Date(s.end_at))}. Les demandes en attente sont conservées.</p>)}
      <p>Depuis la décision, {num.format(step.external_arrivals)} nouvelles demandes en moyenne. À cette heure, {num.format(step.external_waiting)} attendent encore une affectation.</p>
      <p>Attente cumulée moyenne · {num.format(step.external_wait_minutes)} min pour l’ensemble des demandes
        {" "}({signed.format(step.external_added_wait_minutes)} min face au maintien).</p>
      <p>Ces demandes utilisent le parc sans ajouter de patients aux unités suivies. Les arrivées sont simulées jusqu’à H{model.model.arrival_hours}. Après cette limite, la file se vide sans nouvelle arrivée. Les délais tardifs peuvent être sous-estimés. Un changement de rythme imprévu peut aussi fausser les prévisions.</p>
    </> : <p>Aucune nouvelle demande extérieure simulée.</p>}
    <details><summary>Historique des occupations et des demandes</summary>
      <p>Dernière réception le {stamp.format(new Date(model.latest_history_receipt))}. Les durées vont de la mobilisation à la remise à disposition.</p>
      <ul>{Object.entries(model.model.service).map(([kind,s])=><li key={kind}>{name(kind)} · {s.completed} occupations terminées,
        {" "}{s.right_censored} inachevées au dernier suivi · durée totale médiane estimée de {duration(s.median_minutes)}.</li>)}
      {demand.map(([id,d])=><li key={id}>{id} · {d.requests} demandes sur {d.exposure_hours} heures observées. Le rythme estimé varie selon l’heure UTC.</li>)}</ul>
    </details>
  </section>;
}

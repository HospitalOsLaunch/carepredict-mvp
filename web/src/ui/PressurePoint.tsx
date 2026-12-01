import { useRef, useState } from "react";
import { api, ApiError } from "../api/client";
import type { ComputerUseExercise, ComputerUseTask, PressureFacts } from "../api/types";
import { shiftTimestamps } from "../domain/shiftClock";
import demo from "../fixtures/shift-plan-demo.json";

type Flag = Exclude<keyof PressureFacts, "ide_u0" | "ide_u1">;
const observations: Array<[string, Array<[Flag,string]>]> = [
  ["Personnel", [["roster_authorized","Poste IDE transférable et réaffectation autorisée"],
    ["relief_authorized","Mission de renfort autorisée"]]],
  ["Chambres et aval", [["room_released","Chambre libérée"],["cleaning_order_validated","Ordre de nettoyage validé"],
    ["orientation_validated","Dossier d’orientation validé"],["destination_confirmed","Destination confirmée"]]],
  ["Accueil, lits et transports", [["reception_staff_ready","Équipe et poste d’accueil mobilisables"],
    ["reception_authorized","Ouverture autorisée"],["transfer_validated","Mouvement validé"],
    ["bed_free_compatible","Lit libre et compatible"],["transport_available","Transport disponible"]]],
  ["Entrées et sorties", [["arrival_witnessed","Arrivée physiquement constatée"],["arrival_to_record","Entrée restant à saisir"],
    ["discharge_authorized","Sortie autorisée"],["departure_witnessed","Départ physiquement constaté"],
    ["departure_to_record","Sortie restant à saisir"]]],
];

export function PressurePoint({onResult}: {onResult:(ex:ComputerUseExercise,task:ComputerUseTask)=>void}) {
  const [facts,setFacts] = useState<PressureFacts>({});
  const [busy,setBusy] = useState(false);
  const [error,setError] = useState("");
  const lock=useRef(false);
  const retry=useRef<{facts:string; ex:ComputerUseExercise} | null>(null);
  function change(next:PressureFacts) {retry.current=null; setFacts(next); setError("");}
  async function analyse() {
    if(lock.current) return;
    lock.current=true; setBusy(true); setError("");
    try {
      const signature=JSON.stringify(facts);
      const ex=retry.current?.facts === signature ? retry.current.ex : await api.createComputerUseExercise();
      retry.current={facts:signature,ex};
      if (!ex.operator_token) throw new Error("Autorisation opérateur absente.");
      await api.recordHandover(ex.key,ex.operator_token,ex.anchor,facts);
      const packet=shiftTimestamps(demo.packet, Date.parse(ex.anchor)-Date.parse(demo.packet.origin.at));
      const issued=await api.latentScenarios({...packet,origin:{...packet.origin,hospital_id:ex.site},
        shift_plan:null, plans:[], generate_plans:false, flow_readout:null},ex.key);
      const task=await api.recommendForForecast(ex.key,issued.forecast_id,ex.operator_token);
      onResult(ex,task);
    } catch(e) {
      setError("Aucun ordre approuvé. " + (e instanceof ApiError ? e.detail :
        "Vérifiez que l’API hybride et le modèle H4 synthétique sont disponibles."));
    } finally {lock.current=false;setBusy(false);}
  }
  return <section className="panel ds-primary" aria-labelledby="pressure-title"><div className="panel__body ds-stack">
    <h2 id="pressure-title">Anticiper la tension des quatre prochaines heures</h2>
    <p>Relève fictive datée de maintenant. Le modèle prévoit l’attente, l’occupation et la charge soignante.
      Les arrivées attendues décrivent l’affluence. Les actions concernent U1, avec un contrôle de l’unité donneuse U0.</p>
    <p>Le bulletin synthétique alimente la prévision. Cette relève précise les opérations possibles ;
      elle ne recalibre pas le modèle. Une case vide n’autorise pas l’action associée.</p>
    <fieldset disabled={busy} className="cu-facts"><legend>Effectif IDE constaté · exercice</legend>
      {(["ide_u0","ide_u1"] as const).map((field,i)=><label key={field}>U{i}{" "}<select
        value={facts[field] ?? ""} onChange={e=>change({...facts,[field]:e.target.value==="" ? undefined : Number(e.target.value)})}>
        <option value="">Inconnu</option>{[0,1,2,3,4,5].map(n=><option key={n}>{n}</option>)}</select></label>)}
    </fieldset>
    {observations.map(([group,items])=><fieldset key={group} disabled={busy} className="cu-facts">
      <legend>{group}</legend>{items.map(([flag,name])=><label key={flag}><input type="checkbox"
        checked={facts[flag] ?? false} onChange={e=>change({...facts,[flag]:e.target.checked})}/>{" "}{name}</label>)}
    </fieldset>)}
    <button className="btn btn--primary" disabled={busy} onClick={()=>void analyse()}>
      {busy ? "Calcul du point H4…" : "Prévoir la tension et comparer les actions"}</button>
    {error && <div role="alert">{error} <button type="button" className="btn btn--quiet" onClick={()=>{
      retry.current=null;setError("");}}>Repartir d’un nouveau point</button></div>}
  </div></section>;
}

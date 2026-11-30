import type { ComputerUseTask, DecisionEvidence } from "../api/types";

const number = new Intl.NumberFormat("fr-FR", {maximumFractionDigits: 2});
function at(value: string) {
  return new Date(value).toLocaleString("fr-FR", {timeZone: "Europe/Paris"});
}

export function DecisionJourney({decision: d}: {decision: DecisionEvidence}) {
  const h4 = d.engine === "archived-latent-h4/v1" || d.engine === "archived-latent-h4/v2";
  const winner = d.arms.find(a => a.id === d.selected);
  return <div className="cu-journey">
    <section><h3>1 · Représenter</h3>
      <p>{h4 ? "Archive du modèle probabiliste H4" : "Photo du poste synthétique"}
        {d.as_of ? ` · informations connues au ${at(d.as_of)} (Paris).` : " · date de décision indisponible."}</p>
      {d.source?.effective_at && d.source.recorded_at && <p>État effectif : {at(d.source.effective_at)} ;
        {" "}enregistré : {at(d.source.recorded_at)} (Paris).</p>}
      {!!d.facts.length && <ul>{d.facts.map(f => <li key={f}>{f}</li>)}</ul>}
      {d.forecast && <div className="cu-table-wrap"><table>
        <caption>Prévision H4 sans action · {d.forecast.unit} · seuil de vigilance du bac à sable : {number.format(d.forecast.threshold*100)} %</caption>
        <thead><tr><th>Ressource</th><th>Pic de risque</th><th>Heure du pic (Paris)</th>
          <th>Moyenne prévue au pic / seuil</th></tr></thead>
        <tbody>{Object.entries(d.forecast.peaks).map(([key,p])=><tr key={key}><th scope="row">{p.label}</th>
          <td>{number.format(100*p.p)} %</td><td>{at(p.at)}</td><td>{number.format(p.mean)} / {number.format(p.limit)} {p.unit}</td></tr>)}</tbody>
      </table></div>}
    </section>
    <section><h3>2 · Simuler</h3>
      {d.arms.length ? <>
        <p>{h4 ? "Gain estimé relativement au plan conservé, pas un gain mesuré."
          : d.forecast ? "Chaque option est comparée à l’inaction sous la même prévision. Une étape réalisée n’est pas une baisse du risque."
          : d.metrics.length > 1 ? "Effets immédiats. Minimiser d’abord le nombre d’IDE manquantes, puis les demandes restant à publier."
          : "Effets immédiats. Un nombre plus bas réduit le travail en attente."}</p>
        <div className="cu-table-wrap"><table><caption>Alternatives issues du même état</caption>
          <thead><tr><th scope="col">Option</th>{d.metrics.map(m => <th scope="col" key={m}>{m}</th>)}
            <th scope="col">Interprétation</th></tr></thead>
          <tbody>{d.arms.map(a => <tr key={a.id}><th scope="row">{a.label}</th>
            {d.metrics.map((m, i) => <td key={m}>{typeof a.values?.[i] === "number"
              ? number.format(a.values[i]) : "—"}</td>)}
            <td>{a.resource && d.forecast?.peaks[a.resource] &&
              <span>{d.forecast.peaks[a.resource]!.label} · </span>}
              {!a.eligible && <strong>Non admissible. </strong>}{a.note}</td></tr>)}</tbody>
        </table></div></> : <p>Aucune comparaison exploitable. Aucun score n’a été inventé.</p>}
    </section>
    <section><h3>3 · Recommander</h3>
      <p><strong>{winner ? winner.label : "Ne pas agir"}</strong> · {d.reason}</p>
      <p>{d.limits}</p>
    </section>
  </div>;
}

export function DecisionRecord({task}: {task: ComputerUseTask}) {
  if (!task.decision) return null;
  const data = {format: "hospitalos-synthetic-decision/v1", episode: task.episode,
    decision_sha256: task.decision_sha256, decision: task.decision, command_sha256: task.digest,
    command: task.intent, phase: task.phase, receipt: task.receipt, attempts:task.attempts,
    effect_on_pressure:task.effect_on_pressure, events: task.events};
  return <details className="cu-proof"><summary>Consulter la trace de décision</summary>
    <p>Épisode : <code>{task.episode}</code><br />Preuve : <code>{task.decision_sha256}</code></p>
    {task.receipt && <p>Empreinte de décision dans le reçu : <code>{task.receipt.decision_sha256}</code></p>}
    <a className="btn btn--quiet" download={`decision-${task.episode}.json`}
      href={`data:application/json;charset=utf-8,${encodeURIComponent(JSON.stringify(data, null, 2))}`}>
      Exporter la décision et son journal (JSON)</a>
  </details>;
}

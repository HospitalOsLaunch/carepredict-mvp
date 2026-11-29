import { useEffect, useState } from "react";
import { api, ApiError } from "../api/client";
import type { ObservationOrigin, ObservedError } from "../api/types";

const stamp = new Intl.DateTimeFormat("fr-FR", {
  day: "2-digit", month: "2-digit", year: "numeric", hour: "2-digit", minute: "2-digit", second: "2-digit",
  timeZone: "Europe/Paris",
});

const modes: Record<string, string> = {
  prospective: "À l’origine", delayed_capture: "Après l’origine", retrospective: "Rejeu rétrospectif",
};
const targets: Record<string, [string, string]> = {
  arrivals: ["Arrivées", "patients"], workload: ["Charge de soins", "personnes-minutes"],
  transport: ["Transport", "min"], cleaning: ["Bionettoyage", "min"], downstream: ["Aval", "places"],
  reinforcement: ["Présence du renfort", ""], network_deficit: ["Déficit du réseau", "personnes-minutes"],
};

function scoreText(row: ObservedError) {
  if (row.status === "scored") {
    const scores: string[] = [];
    if (row.absolute_error !== null) {
      const number = row.absolute_error.toLocaleString("fr-FR", { maximumFractionDigits: 2 });
      scores.push(`Écart absolu de ${number} ${targets[row.target]?.[1] ?? ""}`.trim());
    }
    if (row.brier_score !== null) scores.push(`Score de Brier de ${row.brier_score.toLocaleString("fr-FR", { maximumFractionDigits: 3 })}`);
    return scores.join(" · ") || "Réalisation appariée";
  }
  const reasons: Record<string, string> = {
    awaiting_receipt: "Réalisation attendue", withdrawn: "Observation retirée",
    forecast_unavailable: "Prévision indisponible", retrospective: "Fenêtre déjà commencée à l’émission",
    censored: "Suivi interrompu avant la fin", awaiting_execution: "Plan exécuté attendu",
    awaiting_deficits: "Déficits des unités attendus", unmatched_execution: "Plan exécuté hors comparaison",
    awaiting_outcomes: "Mesures des unités attendues", unavailable: "Estimation indisponible",
    not_assessed: "Aucun plan évalué",
  };
  return reasons[row.status] ?? "Comparaison indisponible";
}

type View =
  | { status: "loading" | "disabled" | "error" }
  | { status: "ready"; origins: ObservationOrigin[]; scores: ObservedError[]; opened: string | null };

export function ObservationMonitor() {
  const [opened, setOpened] = useState<string | null>(null);
  const [view, setView] = useState<View>({ status: "loading" });
  useEffect(() => {
    if (__DEMO_ONLY__) { setView({status: "disabled"}); return; }
    let active = true;
    let timer: ReturnType<typeof setTimeout>;
    setView({status: "loading"});
    async function refresh() {
      try {
        const origins = await api.observationOrigins();
        const selected = origins.some(x => x.episode_id === opened) ? opened : null;
        const scores = selected ? await api.observationScores(selected) : [];
        if (active) setView({status: "ready", origins, scores, opened: selected});
      } catch (e) {
        if (active) setView({status: e instanceof ApiError && e.status === 404 ? "disabled" : "error"});
      } finally {
        if (active) timer = setTimeout(() => { void refresh(); }, 30_000);
      }
    }
    void refresh();
    return () => { active = false; clearTimeout(timer); };
  }, [opened]);

  return <section className="panel" aria-labelledby="network-observation-title">
    <header className="panel__head"><h2 className="panel__title" id="network-observation-title">Suivi des prévisions réseau</h2></header>
    {view.status === "ready" && view.origins.length > 0 ? <>
      <p className="panel__body">Collecte synthétique par établissement, en heure de Paris. Pour le déficit réseau, seules les heures complètes suivant l’enregistrement sont évaluées, après confirmation du plan exécuté.</p>
      <div className="table-wrap" role="region" aria-label="Origines enregistrées" tabIndex={0}><table className="table">
        <thead><tr><th>Établissement</th><th>Origine</th><th>Enregistrement</th><th>Faits reçus</th><th>Suivi</th></tr></thead>
        <tbody>{view.origins.map(item => <tr key={item.episode_id}>
          <td>{item.hospital_id}</td><td>{stamp.format(new Date(item.as_of))}</td>
          <td>{stamp.format(new Date(item.recorded_at))}<br/>{modes[item.mode] ?? "Horodatage à vérifier"}</td>
          <td>{item.receipt_count}</td>
          <td><button type="button" className="btn" aria-expanded={view.opened === item.episode_id}
            aria-label={`Écarts observés pour ${item.hospital_id} à ${stamp.format(new Date(item.as_of))}`}
            onClick={() => setOpened(view.opened === item.episode_id ? null : item.episode_id)}>Écarts observés</button></td>
        </tr>)}</tbody>
      </table></div>
      {view.opened && <div className="panel__body"><h3>Écarts observés · {view.origins.find(item => item.episode_id === view.opened)?.hospital_id}</h3>
        <ul>{view.scores.map(row => <li key={row.query_id}>
          {targets[row.target]?.[0] ?? row.target}{row.unit_id ? ` · ${row.unit_id}` : ""}{row.skill ? ` · ${row.skill}` : ""}
          {row.window_start ? ` · ${stamp.format(new Date(row.window_start))}` : ""}
          {row.window_end ? ` → ${stamp.format(new Date(row.window_end))}` : ""}
          {row.process_start ? ` · début du processus ${stamp.format(new Date(row.process_start))} · réf. ${row.query_id.slice(0,8)}` : ""}
          {" — "}{scoreText(row)}
        </li>)}</ul>
      </div>}
    </> : <p className="panel__body" role="status">{view.status === "ready" ? "Collecte activée. Première origine synthétique en attente."
      : view.status === "disabled" ? "La collecte réseau est désactivée pour cette instance."
      : view.status === "error" ? "Le service de suivi est injoignable. Nouvelle tentative automatique."
      : "Chargement des observations…"}</p>}
  </section>;
}

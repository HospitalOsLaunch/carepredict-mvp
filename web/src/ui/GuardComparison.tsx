import { useEffect, useState } from "react";
import { api, ApiError } from "../api/client";
import type { Comparison, Option } from "../api/guard";
import { localRisk, riskLabels, type RiskState } from "../domain/guardRisk";
import "../styles/guard.css";

const time = new Intl.DateTimeFormat("fr-FR", {
  timeZone: "Europe/Paris",
  hour: "2-digit",
  minute: "2-digit",
});
const date = new Intl.DateTimeFormat("fr-FR", {
  timeZone: "Europe/Paris",
  day: "numeric",
  month: "long",
  year: "numeric",
});
const clock = (at: string) => time.format(new Date(at));
const number = (n: number) => n.toLocaleString("fr-FR", { maximumFractionDigits: 1 });
const magnitude = (n: number) =>
  n && Math.abs(n) < 1 ? number(n < 0 ? -n : n) : Math.round(Math.abs(n)).toLocaleString("fr-FR");
const signed = (n: number) => (n > 0 ? "+" : n < 0 ? "−" : "") + magnitude(n);
const pct = (n: number) => number(n * 100) + " %";
const tone = (n: number) => (n > 0 ? "gc-cost" : n < 0 ? "gc-save" : "");
const previewNames = new Map([
  ["U0", "Médecine"],
  ["U1", "Chirurgie"],
  ["U2", "Gériatrie"],
]);
const link = (id: string) => "#/garde/comparer/" + encodeURIComponent(id);
type Name = (id: string) => string;

function actions(p: Option, name: Name, at: string) {
  const hour = (m: number) => time.format(Date.parse(at) + m * 60000);
  const slot = (w: { start_min: number; end_min: number }) => hour(w.start_min) + " – " + hour(w.end_min);
  const lines = p.moves.map((m) => ({
    label: "Renfort en " + name(m.target),
    detail: number(m.fte) + " ETP infirmier depuis " + name(m.source) + " · " + slot(m),
  }));
  if (p.cleaning)
    lines.push({
      label: "Bionettoyage en " + name(p.cleaning.unit_id),
      detail: "Priorité · " + slot(p.cleaning),
    });
  if (p.dispatch)
    lines.push({
      label: "Transferts en " + name(p.dispatch),
      detail: "Priorité sur les ressources partagées",
    });
  for (const o of p.offers)
    lines.push({
      label: (o.resource === "smr" ? "Place SMR " : "Transport ") + o.id,
      detail: "Accord à " + clock(o.accept_at) + " · créneau à " + clock(o.slot_at),
    });
  return lines;
}

function Signal({ data, name }: { data: Comparison; name: Name }) {
  const { level, readings } = data.signal;
  const misses = readings.filter((r) => r.at === data.observed_at && r.direction);
  const title = {
    missing: "Pas encore de prévision comparable",
    inside: "Files dans la plage prévue",
    watch: "Écart à surveiller",
    repeat: "Écart répété · revoir les hypothèses",
  }[level];
  return (
    <details className={"gc-signal " + (misses.length ? "gc-watch" : "")}>
      <summary>
        <strong>{title}</strong>{" "}
        {misses
          .map(
            (r) =>
              name(r.unit) +
              " · " +
              r.actual +
              " en attente, " +
              (Math.ceil(r.low) <= Math.floor(r.high)
                ? Math.ceil(r.low) + " à " + Math.floor(r.high)
                : number(r.low) + " à " + number(r.high)) +
              " prévus",
          )
          .join(" / ")}
      </summary>
      <p>
        Le repère est la plage à 90 % publiée pour la demi-heure suivante si le plan était maintenu. Deux
        écarts consécutifs dans le même sens pour une unité invitent à revoir la prévision. Une intervention
        peut aussi expliquer un écart. Ce signal reste indicatif.
      </p>
      {!readings.length && (
        <p>
          Il faut un bulletin antérieur comparable, émis avant le relevé et dont la première échéance tombe à
          cinq minutes au plus du relevé.
        </p>
      )}
      {readings.map((r) => (
        <p key={r.unit + r.at}>
          {clock(r.at)} · {name(r.unit)} · {r.actual} en attente
          {" · plage prévue à "}
          {clock(r.target)} de {number(r.low)} à {number(r.high)}
          {r.direction !== 0 && " · hors plage"}
        </p>
      ))}
    </details>
  );
}

// The API compares unrounded values. Never round a positive probability to zero.
const probability = (p: number) =>
  p > 0 && p < 0.0001
    ? "< 0,01 %"
    : p.toLocaleString("fr-FR", { style: "percent", maximumFractionDigits: 2 });
const riskFilters: RiskState[] = ["within", "uncertain", "exceeded", "unknown"];

function RiskByUnit({
  data,
  risk,
  name,
}: {
  data: Comparison;
  risk: ReturnType<typeof localRisk>;
  name: Name;
}) {
  if (risk.state === "reference")
    return (
      <p className="gc-reference">
        Le maintien est comparé à lui-même. L’écart est donc nul dans chaque unité, même si la file peut
        augmenter.
      </p>
    );
  const scope = data.risk_scope;
  return (
    <details className="gc-risk" open>
      <summary>Risque par unité face au maintien</summary>
      {scope && risk.units.some((u) => u.bound) ? (
        <p>
          La borne haute estime jusqu’où pourrait aller le risque de dépassement dans le modèle.
          Elle couvre les {scope.comparisons} comparaisons de ce bulletin avant filtrage avec un niveau de
          confiance de {pct(scope.confidence_level)}. Elle ne porte pas sur la moyenne.
        </p>
      ) : (
        <p>
          Borne indisponible pour ce bulletin. Seules les fréquences observées sont affichées.
          {data.risk_unavailable === "reused_verification_seed" &&
            " Les mêmes tirages ont déjà servi au choix initial."}
        </p>
      )}
      {risk.units.map(({ unit, effect, bound, meanHigh, frequencyHigh, within }) => (
        <div className="gc-risk-unit" key={unit.id}>
          <div className="gc-row">
            <strong>{name(unit.id)}</strong>
            <span className={frequencyHigh || meanHigh ? "gc-cost" : undefined}>
              {frequencyHigh
                ? "Fréquence au-dessus du seuil"
                : !bound
                  ? "Borne indisponible"
                  : within
                    ? "Borne dans la limite"
                    : "Précision insuffisante"}
            </span>
          </div>
          <p>
            {unit.limit === 0 ? "Hausse de l’attente" : `Hausse de plus de ${unit.limit.toLocaleString("fr-FR")} min`} ·{" "}
            <strong>
              {bound && `${bound.exceedances} sur ${bound.samples} (`}
              {probability(effect.probability_above_limit)}
              {bound && ")"}
            </strong>
          </p>
          <p>
            {bound && (
              <>
                Borne haute <strong>{probability(bound.upper_probability_bound)}</strong> ·{" "}
              </>
            )}
            Risque toléré {probability(unit.probability)}
          </p>
          <p>
            Écart moyen {signed(effect.expected_added_patient_minutes)} min
            {meanHigh && <strong className="gc-cost"> · Moyenne au-dessus de la limite</strong>}
          </p>
        </div>
      ))}
      {risk.units.some((u) => u.unit.probability === 0) && (
        <p>Même sans dépassement observé, un nombre fini de simulations ne peut pas établir un risque nul.</p>
      )}
      <p>Ces estimations ne garantissent ni le résultat réel ni le risque cumulé sur la garde.</p>
    </details>
  );
}

function Board({ data, demo }: { data: Comparison; demo: boolean }) {
  const name: Name = (id) => (demo ? (previewNames.get(id) ?? id) : id);
  const [showFilters, setShowFilters] = useState(false);
  const [chosen, choose] = useState<number | null>(null);
  const [filter, setFilter] = useState("all");
  const [riskFilter, setRiskFilter] = useState("");
  const [protect, setProtect] = useState("");
  const [reference, setReference] = useState<"base" | "engine">("base");
  const rows = data.options.map((p) => {
    const lines = actions(p, name, data.decision_at);
    const title =
      p.id === 0 ? "Maintenir le plan" : lines.map((a) => a.label).join(" + ") || "Sans intervention";
    return { p, lines, title, risk: localRisk(data, p), effect: p[reference] };
  });
  const engine = rows.find((r) => r.p.id === data.engine)!;
  const matchesWard = (r: typeof engine, id: string) =>
    !id || r.p.base.units[id]!.expected_added_patient_minutes <= 0;
  const matchesRisk = (r: typeof engine) => !riskFilter || r.risk.state === riskFilter;
  const filters = [
    { id: "all", label: "Tous", test: () => true },
    { id: "combined", label: "Combinés", test: (r: typeof engine) => r.lines.length > 1 && r.p.id !== 0 },
  ];
  // Keep active filters in force. Offer only combinations with at least one result.
  const byType = rows.filter(filters.find((f) => f.id === filter)!.test);
  const matches = byType.filter((r) => matchesWard(r, protect));
  const visible = matches.filter(matchesRisk);
  const selected = visible.find((r) => r.p.id === chosen) ?? visible[0]!;
  const { effect, lines, risk, p } = selected;
  const max = Math.max(
    1,
    ...data.units.map((u) => Math.abs(effect.units[u.id]!.expected_added_patient_minutes)),
  );
  const delta = effect.minutes;
  const worse = data.units.filter((u) => effect.units[u.id]!.expected_added_patient_minutes > 0);
  const against = reference === "base" ? "au maintien" : "au choix du moteur";
  const label = (row: typeof engine) => row.title + " · " + signed(row.effect.minutes) + " min";
  return (
    <>
      <section aria-label="Portée de la comparaison">
        <strong>Comparaison à cet instant</strong>
        <p>La politique suivie sur toute la garde reste à qualifier.</p>
      </section>
      <Signal data={data} name={name} />
      <div className="gc-layout">
        <section className="gc-menu" aria-label="Choix du plan">
          <div className="gc-row">
            <h2>Plans simulés</h2>
            <button
              className="gc-mobile"
              aria-expanded={showFilters}
              aria-controls="gc-filters"
              onClick={() => setShowFilters(!showFilters)}
            >
              Filtres{protect || riskFilter || filter !== "all" ? " actifs" : ""}
            </button>
            <span>
              {visible.length} sur {rows.length}
            </span>
          </div>
          <div id="gc-filters" className={"gc-filters" + (showFilters ? "" : " gc-fold")}>
            <div className="gc-switch" role="group" aria-label="Filtrer les plans">
              {filters.map((f) => (
                <button
                  key={f.id}
                  aria-pressed={filter === f.id}
                  disabled={!rows.some((r) => f.test(r) && matchesWard(r, protect) && matchesRisk(r))}
                  onClick={() => {
                    setFilter(f.id);
                    choose(null);
                  }}
                >
                  {f.label}
                </button>
              ))}
            </div>
            <label className="gc-protect">
              Risque par rapport au maintien
              <select
                value={riskFilter}
                onChange={(e) => {
                  setRiskFilter(e.target.value);
                  choose(null);
                }}
              >
                <option value="">Toutes les options</option>
                {riskFilters.map((state) => {
                  const count = matches.filter((r) => r.risk.state === state).length;
                  if (!count && state === "unknown") return null;
                  return (
                    <option key={state} value={state} disabled={!count}>
                      {riskLabels[state]} ({count})
                    </option>
                  );
                })}
              </select>
            </label>
            <label className="gc-protect">
              Éviter une hausse moyenne par rapport au maintien
              <select
                value={protect}
                onChange={(e) => {
                  setProtect(e.target.value);
                  choose(null);
                }}
              >
                <option value="">Toutes les options</option>
                {data.units.map((u) => (
                  <option
                    key={u.id}
                    value={u.id}
                    disabled={!byType.some((r) => matchesRisk(r) && matchesWard(r, u.id))}
                  >
                    Sans hausse moyenne en {name(u.id)}
                  </option>
                ))}
              </select>
            </label>
          </div>
          <label className="gc-mobile">
            <span className="visually-hidden">Plan à examiner</span>
            <select value={p.id} onChange={(e) => choose(Number(e.target.value))}>
              {visible.map((r) => (
                <option key={r.p.id} value={r.p.id}>
                  {[label(r), ...r.lines.map((a) => a.detail), riskLabels[r.risk.state]].join(" · ")}
                </option>
              ))}
            </select>
          </label>
          <div className="gc-list" role="group" aria-label="Plans à examiner">
            {visible.map((r) => (
              <button key={r.p.id} aria-pressed={r.p.id === p.id} onClick={() => choose(r.p.id)}>
                <span className="gc-choice">
                  <b>{r.title}</b>
                  <strong className={tone(r.effect.minutes)}>{signed(r.effect.minutes)} min</strong>
                </span>
                <small>{r.lines.map((a) => a.detail).join(" · ") || "Engagements conservés"}</small>
                <small className={r.risk.state === "exceeded" ? "gc-cost" : undefined}>
                  {riskLabels[r.risk.state]}
                </small>
              </button>
            ))}
          </div>
          <p className="gc-hint">
            Classement initial par attente totale. Les écarts affichés proviennent de la simulation de
            vérification.
          </p>
        </section>
        <section className="gc-card" aria-label="Effets du plan">
          <div className="gc-row">
            <span className="gc-kicker">Attente cumulée · {data.hours} h</span>
            <span
              className={"gc-tag " + (["within", "reference"].includes(risk.state) ? "" : "gc-warn")}
              role="status"
            >
              {riskLabels[risk.state]}
              {reference === "engine" && " · face au maintien"}
            </span>
          </div>
          <strong className="gc-mobile gc-title">{selected.title}</strong>
          <div aria-live="polite" aria-atomic="true">
            <h2 className="gc-total">
              <span className={tone(delta)}>{magnitude(delta)} min</span>{" "}
              {delta < 0 ? "d’attente en moins" : delta > 0 ? "d’attente en plus" : "de variation"}
            </h2>
            <p>
              En moyenne par rapport {against}, tous patients confondus.
              {worse.length > 0 && (
                <>
                  {" "}
                  Hausse en{" "}
                  <strong>{new Intl.ListFormat("fr-FR").format(worse.map((u) => name(u.id)))}</strong>.
                </>
              )}
            </p>
          </div>
          {data.engine !== 0 && (
            <label className="gc-ref">
              Comparer au
              <select value={reference} onChange={(e) => setReference(e.target.value as "base" | "engine")}>
                <option value="base">Maintien du plan</option>
                <option value="engine">Choix du moteur actuel</option>
              </select>
            </label>
          )}
          {delta !== 0 && (
            <p>
              {effect.worse === 0 ? (
                <>Aucune hausse de l’attente totale observée sur {data.samples} simulations.</>
              ) : (
                <>
                  Attente totale en hausse dans <strong>{pct(effect.worse)}</strong> des {data.samples}{" "}
                  simulations de vérification.
                </>
              )}
            </p>
          )}
          {p.estimate < 0 && p.base.minutes >= 0 && (
            <p className="gc-cost">Le gain initial face au maintien ne se confirme pas.</p>
          )}
          <p className="gc-current">
            Moteur actuel · {engine.title}
            {data.engine_status === "comparison_only" && " (comparaison seule)"}
          </p>
          <div className="gc-chart">
            <div className="gc-axis" aria-hidden="true">
              <span>Moins d’attente</span>
              <span>Plus d’attente</span>
            </div>
            {data.units.map((u) => {
              const n = effect.units[u.id]!.expected_added_patient_minutes;
              const width = (Math.abs(n) / max) * 50;
              return (
                <div className="gc-unit" key={u.id}>
                  <div>
                    <b>{name(u.id)}</b>
                    <small>
                      {u.waiting} en attente à {clock(data.observed_at)}
                    </small>
                  </div>
                  <div aria-hidden="true" className="gc-track">
                    <i
                      className={tone(n)}
                      style={{ width: width + "%", left: (n < 0 ? 50 - width : 50) + "%" }}
                    />
                  </div>
                  <strong className={tone(n)}>{signed(n)} min</strong>
                </div>
              );
            })}
          </div>
          <RiskByUnit key={p.id} data={data} risk={risk} name={name} />
          <div className="gc-actions">
            <h3>
              {p.id === 0 ? "Plan maintenu" : lines.length > 1 ? "Actions combinées" : "Action simulée"}
            </h3>
            {lines.length === 0 && <p>Les engagements déjà pris sont conservés.</p>}
            {lines.map((a, i) => (
              <div key={i}>
                <b>{a.label}</b>
                <span>{a.detail}</span>
              </div>
            ))}
          </div>
        </section>
      </div>
      <section className="gc-engine">
        <div>
          <h2>Moteur actuel</h2>
          <p>
            {engine.title}
            {data.engine_status === "comparison_only" && " · comparaison seule"}
            {data.engine_status === "review_required" && " · revue requise"}
            {data.engine_status === "elapsed_horizon" && " · horizon écoulé"}
          </p>
        </div>
        <button
          onClick={() => {
            setFilter("all");
            setProtect("");
            setRiskFilter("");
            choose(data.engine);
            document.querySelector<HTMLElement>(".gc-menu")?.scrollIntoView?.({ block: "start" });
          }}
        >
          Voir ce plan
        </button>
      </section>
      <details className="gc-method">
        <summary>Comment lire cette comparaison ?</summary>
        <p>
          Une minute représente une minute d’attente pour un patient. Les écarts se cumulent sur {data.hours}{" "}
          heures. Les arrondis par unité peuvent différer du total.
        </p>
        <p>
          Pour ce plan, l’attente totale augmente dans {pct(effect.worse)} des simulations par rapport{" "}
          {against}. Les 90 % centraux des écarts vont de {signed(effect.interval[0]!)} à{" "}
          {signed(effect.interval[1]!)} min.
        </p>
        <p>
          Les filtres de risque comparent chaque option au maintien, qui sert uniquement de référence.
          Une moyenne ou une fréquence au-dessus de la limite dans une seule unité suffit à signaler un
          dépassement. Sinon, toutes les bornes doivent respecter les tolérances pour que le plan figure
          parmi les options dans les limites. Le calcul utilise les valeurs avant arrondi.
        </p>
        {data.risk_scope && !data.risk_unavailable && (
          <p>
            Les bornes unilatérales de Clopper-Pearson supposent des futurs indépendants tirés du même
            modèle. La correction de Bonferroni tient compte de toutes les comparaisons du bulletin entre
            plans, unités et références. Changer de filtre ne modifie aucune borne.
          </p>
        )}
        <p>
          Le moteur repart du relevé de {clock(data.observed_at)} pour la décision de{" "}
          {clock(data.decision_at)}. Chaque plan rencontre les mêmes aléas. Une première série de{" "}
          {data.samples} simulations classe les options par attente moyenne. Une seconde série de{" "}
          {data.samples} simulations vérifie leurs effets. Ces fréquences restent expérimentales. Elles ne
          sont pas calibrées après des décisions successives.
        </p>
        <p>
          {data.tested ?? rows.length} plans examinés.{" "}
          {demo &&
            "Cette garde fictive présente une sélection de ces plans. Les noms des services sont illustratifs. "}
          {data.restricted &&
            "Les effets affichés utilisent les créneaux prévus. Pour les vérifications de retard, consultez le bulletin d’origine. "}
          {data.restricted
            ? "Le bulletin limite les interventions à celles déjà définies."
            : "La recherche explore un nombre limité de combinaisons."}{" "}
          Le plan du moteur reste inchangé. Aucun ordre n’est transmis.
        </p>
        <p>
          Dans le bulletin initial, le moteur estimait {number(data.original_minutes)} minutes d’attente
          cumulée pour son plan. Le classement initial donnait {signed(p.estimate)} min pour l’option affichée
          par rapport au maintien. Les horaires sont ceux de Paris à la date du bulletin. La disponibilité
          actuelle des équipes et des créneaux doit être vérifiée.
        </p>
      </details>
    </>
  );
}

export function GuardComparison({ id }: { id?: string }) {
  const [examples, setExamples] = useState<Comparison[]>([]);
  const [tick, setTick] = useState(4);
  const [remote, setRemote] = useState<Comparison>();
  const [follow, setFollow] = useState(false);
  const [retry, setRetry] = useState(0);
  const [error, setError] = useState("");
  const [now, setNow] = useState(Date.now);
  const data = id ? remote : examples[tick];
  useEffect(() => {
    let active = true;
    let timer: number | undefined;
    let known: string | undefined;
    async function load() {
      try {
        if (!id) {
          const points = (await import("../data/guard-example.json")).default as Comparison[];
          if (active) setExamples(points);
        } else {
          if (__DEMO_ONLY__) throw new Error("Archive hors ligne");
          const next = await api.guardComparison(id, follow, known);
          if (!active) return;
          if (!("unchanged" in next)) {
            if (next.comparison_only !== true || !next.options.length || (!follow && next.forecast_id !== id))
              throw new Error("Archive incompatible");
            known = next.forecast_id;
            setRemote(next);
          }
        }
        if (active) setError("");
      } catch (e) {
        if (active && e instanceof ApiError && [401, 403, 404].includes(e.status)) {
          known = undefined;
          setRemote(undefined);
          setFollow(false);
        }
        if (active)
          setError(
            e instanceof ApiError && e.status === 422
              ? e.detail
              : "Comparaison indisponible. Vérifiez la connexion et le bulletin d’origine.",
          );
      } finally {
        if (active && follow) timer = window.setTimeout(load, 60000);
      }
    }
    void load();
    const age = window.setInterval(() => setNow(Date.now()), 30000);
    return () => {
      active = false;
      window.clearTimeout(timer);
      window.clearInterval(age);
    };
  }, [id, follow, retry]);
  const times = id
    ? [...(data?.previous ?? []), ...(data ? [{ id: data.forecast_id, at: data.observed_at }] : [])]
    : examples.map((p) => ({ id: p.forecast_id, at: p.observed_at }));
  return (
    <section className="gc" aria-label="Comparaison des plans">
      <div className="gc-row">
        <a href={id ? "#/latent/" + encodeURIComponent(data?.forecast_id ?? id) : "#/garde"}>
          ← {id ? "Bulletin d’origine" : "Plan de garde"}
        </a>
        <span className="gc-tag">
          {!id ? "Garde fictive" : data?.mode === "live" ? "Bulletin du site" : "Archive"} · Simulation seule
        </span>
      </div>
      <header className="gc-row">
        <h1>Comparer les plans</h1>
        {data && (
          <span>
            {id && data.hospital + " · "}
            {date.format(new Date(data.observed_at))} · {data.hours} h de prévision
          </span>
        )}
      </header>
      {error && (
        <p role="alert">
          {error} {data && "Dernier calcul conservé."}{" "}
          <button onClick={() => setRetry((n) => n + 1)}>Réessayer</button>
        </p>
      )}
      {!data && !error && <p role="status">Calcul des effets par unité…</p>}
      {data && (
        <>
          <div className="gc-row gc-time">
            <strong aria-live="polite">Relevé de {clock(data.observed_at)}</strong>
            <div role="group" aria-label="Heure du relevé">
              {times.map((t, i) =>
                id ? (
                  <a
                    key={t.id}
                    aria-current={t.id === data.forecast_id ? "time" : undefined}
                    href={link(t.id)}
                    onClick={(event) => {
                      // The first bulletin can still be the current URL while following a newer one.
                      if (
                        t.id === id &&
                        follow &&
                        !event.ctrlKey &&
                        !event.metaKey &&
                        !event.shiftKey &&
                        !event.altKey
                      ) {
                        event.preventDefault();
                        setRemote(undefined);
                        setError("");
                        setFollow(false);
                      }
                    }}
                  >
                    {date.format(new Date(t.at)) !== date.format(new Date(data.observed_at)) &&
                      date.format(new Date(t.at)) + " · "}
                    {clock(t.at)}
                  </a>
                ) : (
                  <button key={t.id} aria-pressed={i === tick} onClick={() => setTick(i)}>
                    {clock(t.at)}
                  </button>
                ),
              )}
            </div>
            {data.followable && (
              <label>
                <input
                  type="checkbox"
                  checked={follow}
                  onChange={(e) => {
                    if (!e.target.checked && data.forecast_id !== id)
                      window.location.hash = link(data.forecast_id);
                    setFollow(e.target.checked);
                  }}
                />{" "}
                Suivre les nouveaux bulletins
              </label>
            )}
          </div>
          {data.mode === "live" && (
            <p role="status">
              {now - Date.parse(data.observed_at) >= 1800000 && <strong>Relevé ancien. </strong>}
              {follow
                ? "Vérification chaque minute. Le calcul change à réception d’un nouveau bulletin complet."
                : "Lecture du bulletin archivé."}
            </p>
          )}
          <Board key={data.forecast_id} data={data} demo={!id} />
        </>
      )}
    </section>
  );
}

export function GuardEntry() {
  const [points, setPoints] = useState<Awaited<ReturnType<typeof api.recentGuards>>>([]);
  const [failed, setFailed] = useState(false);
  useEffect(() => {
    if (__DEMO_ONLY__) return;
    let active = true;
    void api.recentGuards().then(
      (rows) => {
        if (active && Array.isArray(rows)) setPoints(rows);
      },
      () => {
        if (active) setFailed(true);
      },
    );
    return () => {
      active = false;
    };
  }, []);
  return (
    <section aria-label="Comparer les plans">
      {points.length > 0 && <h2>Comparer les plans du site</h2>}
      {points.map((p) => (
        <a key={p.forecast_id} className="gc-entry" href={link(p.forecast_id)}>
          <strong>{p.unit_ids.join(" · ")} →</strong>
          <span>
            Relevé du {date.format(new Date(p.observed_at))} à {clock(p.observed_at)} · prévision sur{" "}
            {p.horizon_hours} h
          </span>
        </a>
      ))}
      {failed && (
        <p role="status">
          Liste des bulletins indisponible. Les liens des prévisions archivées restent accessibles.
        </p>
      )}
      <a className="gc-entry" href="#/garde/comparer">
        <strong>Comparer les plans entre unités →</strong>
        <span>Explorer une garde fictive, demi-heure par demi-heure</span>
      </a>
    </section>
  );
}

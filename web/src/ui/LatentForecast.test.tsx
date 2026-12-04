import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { api, ApiError } from "../api/client";
import type { OperationalScenarios } from "../api/types";
import origin from "../fixtures/latent-origin.json";
import { LatentForecast } from "./LatentForecast";

afterEach(() => vi.restoreAllMocks());

test("replays cleaning dispatch and an eight-hour bulletin from the cockpit", async () => {
  const run = vi.spyOn(api, "replayLatentScenarios").mockImplementation(async raw => {
    const input = raw as { origin:{at:string}; horizon_hours:4|8 };
    const r = example(input.origin.at);
    r.horizon_hours = input.horizon_hours;
    r.bed_availability = "clean_after_discharge";
    r.observed_bed_availability = { U2: {unavailable:2, ready:2} };
    r.plans[0]!.cleaning_priority = {unit_id:"U2",start_min:0,end_min:120};
    r.plans[0]!.moves = [];
    for (const frame of r.plans[0]!.mean) frame[0]!.push(1,3);
    return r;
  });
  render(<LatentForecast />);
  await screen.findByRole("columnheader", {name:"Lits prêts"});
  expect(screen.getByText(/Bionettoyage prioritaire en U2/, {selector:"strong"})).toBeTruthy();
  fireEvent.change(screen.getByLabelText("Horizon des scénarios"), { target:{value:"8"}});
  fireEvent.change(screen.getByLabelText("Priorité de bionettoyage à comparer"), {target:{value:"U2"}});
  fireEvent.change(screen.getByLabelText("Sorties du réseau utilisées pour les flux"), {target:{value:"action_state"}});
  await waitFor(() => {
    expect(run.mock.calls.at(-1)?.[0]).toMatchObject({
      horizon_hours:8, flow_readout:"action_state", bed_turnover:{teams:1},
      plans:expect.arrayContaining([{id:"custom-clean",cleaning_priority:{unit_id:"U2",start_min:0,end_min:120}}]),
    });
    const body=run.mock.calls.at(-1)?.[0] as {context:Record<string,{programmed_activity:number[]}>};
    expect(Object.values(body.context).every(b=>b.programmed_activity.length===16)).toBe(true);
  });
});

function example(issuedAt: string): OperationalScenarios {
  const at = (minutes: number) => new Date(Date.parse(issuedAt) + minutes * 60_000).toISOString();
  const grid = Array.from({ length: 8 }, () => [[1, 2, 4, 3, 1, 1]]);
  const risk = Array.from({ length: 8 }, () => [[.2, .3, .1]]);
  return {
    origin: issuedAt, forecast_id: `arch-${Date.parse(issuedAt)}`, mode: "replay",
    issued_at: issuedAt, recorded_at: "2026-11-29T06:00:00Z", knowledge_at: issuedAt,
    observed_at: origin.at, observations_available_at: issuedAt, decision_at: issuedAt, action_reference_at: issuedAt, unit_ids: ["U2"],
    recommendation_status: "ready",
    risk_resources: ["waiting", "beds", "nursing_backlog"],
    observed_state: [[4, 8, 32]], decision_state_mean: [[3.5, 7.5, 28.5]],
    retrospective: [], target_times: grid.map((_, i) => at((i + 1) * 30)),
    thresholds: { U2: { queue_patients: 4, occupied_fraction: .9, outstanding_nursing_minutes: 65 } },
    observed_tensions: [{ unit_id: "U2", resource: "waiting", observed_at: origin.at, available_at: issuedAt }],
    selected_plan: "loan",
    stays: [{ id: "study-1", unit_id: "U2", elapsed_hours: 2, probability_still_present: .9,
      remaining_p10_p50_p90_hours: [2, 5, 7], remaining_interval80_hours: [1, 8],
      total_p10_p50_p90_hours: [4, 7, 9], exit_within_24h: .75 }],
    plans: [{ id: "loan", available_to_recommend: true, moves: [{ source: "U1", target: "U2", start_min: 0, end_min: 120, fte: 0.5 }],
      expected_wait_patient_minutes: 15, gain_vs_no_op: 1, probability_worse: 0,
      mean: grid, examples: [grid], risks: risk, first_incident_mass: risk, no_new_incident_probability: 0 }],
  };
}

test("replays delayed receipts at decision time while preserving physical observations and inherited allocations", async () => {
  const run = vi.spyOn(api, "replayLatentScenarios").mockImplementation(async raw => {
    return example((raw as { origin: { at: string } }).origin.at);
  });
  const live = vi.spyOn(api, "latentScenarios");
  render(<LatentForecast />);
  await screen.findByText("Plan recommandé");

  for (const delay of [7, 35]) {
    fireEvent.change(screen.getByLabelText("Réception du dernier relevé"), { target: { value: String(delay) } });
    const issued = new Date(Date.parse(origin.at) + delay * 60_000);
    await waitFor(() => {
      const data = run.mock.calls.at(-1)?.[0] as { origin: typeof origin };
      expect(data.origin.at).toBe(issued.toISOString());
      expect(data.origin.history.slice(0, -1)).toEqual(origin.history.slice(0, -1));
      expect(data.origin.history.at(-1)).toEqual({ ...origin.history.at(-1), available_at: issued.toISOString() });
      expect(data.origin.commitments).toEqual(origin.commitments);
      const firstTarget = new Date(issued.getTime() + 30 * 60_000);
      const table = screen.getByRole("columnheader", { name: "Arrivées / 30 min" }).closest("table")!;
      expect(table.querySelector("tbody time")?.getAttribute("dateTime")).toBe(firstTarget.toISOString());
    });
    expect(screen.getByText(/Dernier relevé confirmé/)).toBeTruthy();
    expect(screen.getByText(/Seuils atteints au relevé/)).toBeTruthy();
    expect(screen.getByText(/Estimation à la décision/)).toBeTruthy();
    expect(screen.getByRole("link", { name: "Ouvrir cette prévision archivée" }).getAttribute("href"))
      .toBe(`#/latent/arch-${issued.getTime()}`);
  }
  expect(screen.getByText(/30 min\/h de 10:35 à 12:35/, { selector: "strong" })).toBeTruthy();
  fireEvent.change(screen.getByRole("slider"), { target: { value: "35" } });
  await waitFor(() => expect(run.mock.calls.at(-1)?.[0]).toMatchObject({ plans: expect.arrayContaining([
    expect.objectContaining({ id: "custom", moves: [expect.objectContaining({ fte: 35 / 60 })] }),
  ]) }));
  fireEvent.change(screen.getByLabelText("Rassemblement local"), { target: { value: "1" } });
  await waitFor(() => expect(run.mock.calls.length).toBe(5));
  fireEvent.change(screen.getByLabelText("Trajectoire", { selector: "select" }), { target: { value: "0" } });
  expect(screen.getByText("Premier franchissement futur")).toBeTruthy();
  expect(live).not.toHaveBeenCalled();
});

test("a forecast archive link uses only GET and shows the server's timestamps and units", async () => {
  const demo = vi.spyOn(api, "replayLatentScenarios");
  const live = vi.spyOn(api, "latentScenarios");
  const archived = example("2026-06-04T12:45:00Z");
  archived.unit_ids = ["Aval"];
  archived.thresholds = { Aval: { queue_patients: 9, occupied_fraction: .8, outstanding_nursing_minutes: 55 } };
  archived.mode = "live";
  archived.observed_at = "2026-06-04T12:38:00Z";
  archived.observed_tensions = [];
  archived.stays = [];
  archived.plans[0]!.moves[0]!.start_min = 30;
  archived.issued_at = "2026-06-04T12:49:00Z";
  archived.target_times[0] = "2026-06-04T13:15:00Z";
  const load = vi.spyOn(api, "archivedLatentScenarios").mockResolvedValue(archived);
  render(<LatentForecast archiveId="archive-82"/>);
  await screen.findByText("Trajectoire simulée de Aval");
  expect(screen.queryByText(/Garde synthétique/)).toBeNull();
  expect(screen.getByText(/Seuils de tension pour Aval/).textContent).toContain("9 patients");
  expect(load).toHaveBeenCalledWith("archive-82");
  expect(demo).not.toHaveBeenCalled();
  expect(live).not.toHaveBeenCalled();
  expect(screen.getByText(/30 min\/h de 15:15 à 16:45/, { selector: "strong" })).toBeTruthy();
  expect(document.querySelector('time[datetime="2026-06-04T12:49:00Z"]')).toBeTruthy();
  const col = screen.getByRole("columnheader", { name: "Fin du créneau" });
  expect(within(col.closest("table")!).getByText("15:15").tagName).toBe("TIME");
});

test("missing archive is reported without substituting the synthetic shift", async () => {
  const demo = vi.spyOn(api, "replayLatentScenarios");
  vi.spyOn(api, "archivedLatentScenarios").mockRejectedValue(new ApiError(404, "unknown forecast"));
  render(<LatentForecast archiveId="missing" />);
  expect((await screen.findByRole("alert")).textContent).toContain("introuvable");
  expect(screen.queryByText("Plan recommandé")).toBeNull();
  expect(demo).not.toHaveBeenCalled();
});

test("identifies the disadvantaged unit and keeps the arbitration separate from the applicable plan", async () => {
  const result = example("2026-05-20T08:00:00Z");
  result.mode = "live";
  result.recommendation_status = "review_required";
  result.selected_plan = "no_op";
  result.review_plan_id = "selected";
  result.unit_ids = ["U2", "U1"];
  const limits = { ...result.thresholds.U2!, max_added_wait_patient_minutes: 0, max_wait_exceedance_probability: 0 };
  result.thresholds = { U2: limits, U1: limits };
  const zero = { expected_added_patient_minutes: 0, probability_worse: 0, probability_above_limit: 0, requires_review: false };
  const template = result.plans[0]!;
  const hold = { ...template, id: "no_op", moves: [], executable_at_issue: true,
    requires_unit_review: false, unit_wait_effects: { U2: zero, U1: zero } };
  result.plans = [hold, { ...hold, id: "selected", available_to_recommend: false, requires_unit_review: true,
    cleaning_priority: { unit_id: "U2", start_min: 30, end_min: 150 },
    unit_wait_effects: { U2: { ...zero, expected_added_patient_minutes: -296 },
      U1: { expected_added_patient_minutes: 276, probability_worse: 1, probability_above_limit: 1, requires_review: true } } }];
  vi.spyOn(api, "archivedLatentScenarios").mockResolvedValue(result);
  render(<LatentForecast archiveId="tradeoff" />);
  await screen.findByRole("heading", { name: "Plan à arbitrer" });
  expect(screen.queryByRole("heading", { name: "Plan recommandé" })).toBeNull();
  expect(screen.getByRole("heading", { name: "Plan applicable en attendant l’arbitrage" })).toBeTruthy();
  expect(screen.getByText(/U1 · \+276 patients·min en moyenne/)).toBeTruthy();
  expect(screen.queryByRole("cell", { name: "Arbitrage requis" })).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Comparer le plan à arbitrer" }));
  const table = screen.getByRole("table", { name: /Effet du plan affiché/ });
  expect(within(table).getByRole("row", { name: /U1.*\+276.*Arbitrage requis/ })).toBeTruthy();
  expect(screen.queryByText(/hypothèse rétrospective/)).toBeNull();
});

test("live archive separates an elapsed action from an eligible plan, and suppresses recommendations after H4", async () => {
  const result = example("2026-05-20T08:00:00Z");
  result.mode = "live";
  result.issued_at = "2026-05-20T08:35:00Z";
  result.plans[0]!.available_to_recommend = false;
  result.plans.push({ ...result.plans[0]!, id: "no_op", moves: [], available_to_recommend: true });
  result.selected_plan = "no_op";
  vi.spyOn(api, "archivedLatentScenarios").mockResolvedValueOnce(result).mockResolvedValueOnce({
    ...result, issued_at: "2026-05-20T13:00:00Z", recommendation_status: "elapsed_horizon",
  });
  const { rerender } = render(<LatentForecast archiveId="partial" />);
  await screen.findByRole("heading", { name: "Choix archivé" });
  expect(screen.getByText(/avant l’introduction du contrôle d’attente par unité/)).toBeTruthy();
  expect(screen.getByText("Maintenir les affectations", { selector: "strong" })).toBeTruthy();
  fireEvent.change(screen.getByLabelText("Plan affiché"), { target: { value: "loan" } });
  expect(screen.getByText(/hypothèse rétrospective/)).toBeTruthy();
  expect(screen.getByRole("cell", { name: "Échu" })).toBeTruthy();
  expect(screen.getByRole("cell", { name: "Entamé" })).toBeTruthy();
  rerender(<LatentForecast archiveId="expired" />);
  await screen.findByText("Recommandation indisponible");
  expect(screen.queryByText("Plan recommandé")).toBeNull();
  expect(screen.queryByRole("option", { name: "Recommandation" })).toBeNull();
});

test("imports only factual follow-up bound to this live archive", async () => {
  const r = example(origin.at);
  r.mode = "live";
  r.hospital_id = "site-A";
  r.bundle_id = "a".repeat(64);
  vi.spyOn(api, "archivedLatentScenarios").mockResolvedValue(r);
  vi.spyOn(api, "scenarioOutcome").mockResolvedValue(null);
  const post = vi.spyOn(api, "submitScenarioOutcome").mockResolvedValue({forecast_id:r.forecast_id,
    issued_model_version:0,model_version:1,graph_updated:true,intervals_updated:true,executed_arm:"no_op",horizon_hours:4});
  render(<LatentForecast archiveId={r.forecast_id}/>);
  await screen.findByText("Suivi du plan exécuté");
  fireEvent.click(screen.getByText("Suivi du plan exécuté"));
  const input = screen.getByLabelText("Suivi observé");
  const button = screen.getByRole("button",{name:"Enregistrer le suivi"});
  expect((button as HTMLButtonElement).disabled).toBe(true);
  const label = {forecast_id:r.forecast_id,bundle_id:r.bundle_id,hospital_id:r.hospital_id,executed_plan_id:"no_op",
    available_at:r.target_times.at(-1),frames:r.target_times.map(at=>({at,available_at:at,wards:{U2:{waiting:2,occupied:8,nursing_backlog_minutes:30}}}))};
  function attach(data:unknown) {
    const file = new File([],"observations.json",{type:"application/json"});
    Object.defineProperty(file,"text",{value:async()=>JSON.stringify(data)});
    fireEvent.change(input,{target:{files:[file]}});
  }
  attach({...label,hospital_id:"site-B"});
  fireEvent.click(button);
  await screen.findByRole("alert");
  expect(post).not.toHaveBeenCalled();
  attach({...label,bundle_id:"b".repeat(64)});
  fireEvent.click(button);
  await screen.findByText(/La version du modèle dans le suivi diffère/);
  expect(post).not.toHaveBeenCalled();
  attach(label);
  fireEvent.click(button);
  await screen.findByText(/Suivi enregistré pour 4 h/);
  expect(screen.getByRole("status").textContent).toMatch(/version à l’émission 0.*version après suivi 1/);
  expect(post).toHaveBeenCalledWith(label);
});

test("the displayed plan drives stay summaries, census departures and the selected future", async () => {
  const result = example(origin.at);
  result.stay_draws = 8;
  const base = { ...result.stays[0]!, remaining_p10_p50_p90_hours: [1, 7.5, 9],
    exit_within_horizon: .875, exit_draws_by_step: [0,0,0,0,0,0,0,0], example_exit_steps: [null] };
  const changed = { ...base, remaining_p10_p50_p90_hours: [1, 5.75, 7],
    exit_within_horizon: .9990234375, exit_draws_by_step: [4,0,0,0,0,0,0,0], example_exit_steps: [0] };
  result.stays = [base, { ...base, id: "other", example_exit_steps: [-1] }];
  const reference = { ...result.plans[0]!, id: "no_op", moves: [], stay_overrides: [] };
  result.plans = [reference, { ...reference, id: "early", stay_overrides: [changed],
    departure_offers: [{ id: "ride", stay_id: base.id, resource: "transport", accept_at: origin.at, slot_at: origin.at }] }];
  result.selected_plan = "early";
  vi.spyOn(api, "archivedLatentScenarios").mockResolvedValue(result);
  render(<LatentForecast archiveId="paired" />);
  fireEvent.click(await screen.findByText(/Durées de séjour .*plan affiché/));
  const table = within(screen.getByRole("table", {name: "Séjours du plan affiché"}));
  expect(table.getByRole("row", {name: /study-1.*5 h 45.*99,9/})).toBeTruthy();
  expect(table.getByRole("row", {name: /other.*7 h 30/})).toBeTruthy();
  const column = screen.getByRole("columnheader", { name: "Dont séjours du dernier relevé" });
  const firstCount = () => column.closest("table")!.tBodies[0]!.rows[0]!.cells[(column as HTMLTableCellElement).cellIndex]!.textContent;
  expect(firstCount()).toBe("0,5");
  fireEvent.change(screen.getByLabelText("Trajectoire", {selector:"select"}), {target:{value:"0"}});
  expect(firstCount()).toBe("1");
  expect(table.getByText("Déjà sorti à la décision")).toBeTruthy();
  fireEvent.change(screen.getByLabelText("Plan affiché"), {target:{value:"no_op"}});
  expect(firstCount()).toBe("0");
  expect(table.getByRole("row", {name: /study-1.*7 h 30.*87,5.*Encore présent/})).toBeTruthy();
  expect(table.queryByText("5 h 45")).toBeNull();
});

test("legacy archives label the reference even when another plan is selected", async () => {
  vi.spyOn(api, "archivedLatentScenarios").mockResolvedValue(example(origin.at));
  render(<LatentForecast archiveId="legacy-stays" />);
  fireEvent.click(await screen.findByText(/Durées de séjour .*maintien uniquement/));
  expect(screen.getByText(/uniquement les durées du maintien/)).toBeTruthy();
  expect(screen.getByRole("table", {name: "Séjours du maintien"})).toBeTruthy();
  expect(screen.queryByRole("table", {name: "Séjours du plan affiché"})).toBeNull();
  expect(screen.queryByText("Dont séjours du dernier relevé")).toBeNull();
});

test("learned delays are opt-in and the replay explains censoring and the selected replacement", async () => {
  const run = vi.spyOn(api, "replayLatentScenarios").mockImplementation(async raw => {
    const result = example(origin.at);
    if (!(raw as {delay_learning?: unknown}).delay_learning) return result;
    result.delay_learning = {
      method:"censored-weibull-v1", latest_receipt:origin.at,
      resources:{transport:{completed:10,right_censored:2,shape:2,scale_minutes:100,longest_followup_minutes:130}},
      estimates_at_census:[{resource:"transport",unit_id:"U0",subject_id:"U0-S1",elapsed_minutes:45,
        remaining_p10_p50_p90_minutes:[12,61,147],extrapolates:true,earliest_at:origin.at}],
    };
    result.plans.push({...result.plans[0]!, id:"replace", departure_offers:[{
      id:"early-transport",resource:"transport",stay_id:"U0-S1",accept_at:origin.at,slot_at:origin.at,
    }]});
    return result;
  });
  render(<LatentForecast/>);
  await screen.findByLabelText("Plan affiché");
  expect(run.mock.calls[0]![0]).not.toHaveProperty("delay_learning");
  fireEvent.click(screen.getByLabelText(/Apprendre les délais restants/));
  const panel = await screen.findByRole("region",{name:"Délais restants"});
  expect(panel.textContent).toContain("61 min");
  expect(panel.textContent).toContain("au-delà du suivi observé");
  expect(panel.textContent).toContain("10 opérations terminées et 2 encore en cours");
  expect(panel.textContent).toContain("Disponibilité estimée");
  fireEvent.change(screen.getByLabelText("Plan affiché"),{target:{value:"replace"}});
  expect(panel.textContent).toContain("Créneau de remplacement");
  fireEvent.change(screen.getByLabelText(/Ancienneté des deux demandes/),{target:{value:"120"}});
  await waitFor(() => expect(run.mock.calls.at(-1)![0]).toMatchObject({
    departure_bookings:[expect.objectContaining({transport_at:expect.objectContaining({
      requested_at:new Date(Date.parse(origin.at)-120*60_000).toISOString(),
    })})],
  }));
  fireEvent.click(screen.getByLabelText(/Apprendre les délais restants/));
  await waitFor(() => expect(run.mock.calls.at(-1)![0]).not.toHaveProperty("delay_learning"));
});

test("shared dispatch is opt-in, exposes displaced delays and never presents a recommendation", async () => {
  const run = vi.spyOn(api, "replayLatentScenarios").mockImplementation(async raw => {
    const r = example(origin.at);
    const inventory = (raw as {shared_resources?: NonNullable<OperationalScenarios["shared_resources"]>["inventory"]}).shared_resources;
    if (!inventory) return r;
    r.shared_resources = {policy:"joint-dispatch-v1",inventory};
    r.recommendation_status = "comparison_only";
    r.plans[0]!.dispatch = {priority_unit:null,effects:[],examples:[]};
    r.plans.push({...r.plans[0]!,id:"priority",moves:[],dispatch:{
      priority_unit:"U2",examples:[],effects:[
        {unit_id:"U2",requests:1,expected_exits:1,reference_exits:1,mean_wait_minutes:10,added_minutes:-30,probability_later:0},
        {unit_id:"U0",requests:1,expected_exits:1,reference_exits:1,mean_wait_minutes:70,added_minutes:30,probability_later:1},
      ],
    }});
    return r;
  });
  render(<LatentForecast/>);
  await screen.findByLabelText("Plan affiché");
  expect(run.mock.calls[0]![0]).not.toHaveProperty("shared_resources");
  fireEvent.click(screen.getByLabelText(/Partager les transports/));
  await screen.findByText(/Aucun plan opérationnel recommandé/);
  fireEvent.change(screen.getByLabelText("Plan affiché"),{target:{value:"priority"}});
  const panel = screen.getByRole("region",{name:"Concurrence entre unités"});
  expect(panel.textContent).toContain("+30 min");
  expect(panel.textContent).toContain("réservation confirmée");
  expect(screen.queryByText("Plan recommandé")).toBeNull();
  fireEvent.change(screen.getByLabelText("Équipes de transport"),{target:{value:"3"}});
  await waitFor(() => expect(run.mock.calls.at(-1)![0]).toMatchObject({
    shared_resources:{assets:expect.arrayContaining([expect.objectContaining({id:"T3"})])},
  }));
});

test("replays dated resource use, changes the displayed horizon and preserves history during a suspension", async () => {
  const run = vi.spyOn(api,"replayLatentScenarios").mockImplementation(async raw => {
    const r=example(origin.at);
    const input=raw as {
      shared_resources?:NonNullable<OperationalScenarios["shared_resources"]>["inventory"];
      resource_learning?:{streams:Array<{suspensions:Array<{start_at:string;end_at:string;available_at:string}>}>};
    };
    if (!input.shared_resources || !input.resource_learning) return r;
    r.shared_resources={policy:"joint-dispatch-v1",inventory:input.shared_resources};
    r.recommendation_status="comparison_only";
    r.stay_draws=48;
    r.resource_learning={
      observed_at:origin.at,latest_history_receipt:origin.at,waiting_at_inventory:1,
      active:[{asset_id:"T1",elapsed_minutes:30,remaining_minutes:[5,25,75],extrapolates:true}],
      suspensions:input.resource_learning.streams.flatMap(s=>s.suspensions.map(p=>({...p,stream_id:"outside"}))).slice(0,1),
      model:{method:"occupancy-demand-v1",arrival_hours:24,service:{transport:{completed:10,right_censored:2,median_minutes:55}},
        demand:{outside:{requests:20,exposure_hours:336,rates_utc:[]}}},
    };
    r.plans[0]!.dispatch={priority_unit:null,effects:[],examples:[],
      resource_steps:r.target_times.map((_,i)=>({
        resources:{transport:{mean_free:1,mean_usable:i/10,probability_none_usable:1-i/10,mean_releases:2,mean_starts:1}},
        external_arrivals:0,external_waiting:1,external_wait_minutes:30,external_added_wait_minutes:0,
      }))};
    return r;
  });
  render(<LatentForecast/>);
  await screen.findByLabelText("Plan affiché");
  fireEvent.click(screen.getByLabelText(/Partager les transports/));
  fireEvent.click(screen.getByLabelText(/Apprendre les occupations/));
  const panel=await screen.findByRole("region",{name:"Disponibilité future des ressources"});
  expect(panel.textContent).toContain("au-delà du suivi observé");
  expect(panel.textContent).toContain("au relevé du parc · 1");
  expect(panel.textContent).toMatch(/30\s*%/);
  fireEvent.change(within(panel).getByRole("combobox"),{target:{value:"0"}});
  expect(panel.textContent).toMatch(/100\s*%/);
  const normal=run.mock.calls.at(-1)![0] as {resource_learning:{streams:Array<{history:unknown}>}};
  fireEvent.change(screen.getByLabelText("Demandes extérieures"),{target:{value:"3"}});
  await screen.findByText(/Nouvelles demandes suspendues/);
  expect(run.mock.calls.at(-1)![0]).toMatchObject({
    resource_learning:{streams:normal.resource_learning.streams.map(s=>({
      history:s.history,suspensions:[{start_at:new Date(origin.at).toISOString(),available_at:new Date(origin.at).toISOString()}],
    }))},
  });
  fireEvent.click(screen.getByLabelText(/Apprendre les occupations/));
  await waitFor(()=>expect(run.mock.calls.at(-1)![0]).not.toHaveProperty("resource_learning"));
});

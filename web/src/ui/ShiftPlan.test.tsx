import { act, fireEvent, render, screen, within } from "@testing-library/react";
import { api, ApiError } from "../api/client";
import type { OperationalScenarios, ShiftPlanReview } from "../api/types";
import demo from "../fixtures/shift-plan-demo.json";
import { LatentForecast } from "./LatentForecast";
import { ShiftPlan, ShiftPlanResult } from "./ShiftPlan";

afterEach(() => vi.restoreAllMocks());

function archivedShift(review: ShiftPlanReview): OperationalScenarios {
  const at = demo.packet.origin.at;
  return {
    shift_plan:review, forecast_id:"shift-a", mode:"replay", origin:at, issued_at:at, recorded_at:at,
    knowledge_at:at, decision_at:at, action_reference_at:at, observed_at:at, observations_available_at:at,
    recommendation_status:"ready", selected_plan:"no_op", unit_ids:["U0","U1"], plans:[], stays:[],
    observed_tensions:[], observed_state:[], decision_state_mean:[], retrospective:[], target_times:[],
    thresholds:{}, risk_resources:[],
  };
}

test("records the corrected plan before revealing paired effects and the simple rule", async () => {
  const replay = vi.spyOn(api, "replayLatentScenarios").mockResolvedValue(archivedShift(demo.reviews.U0 as ShiftPlanReview));
  const live = vi.spyOn(api, "latentScenarios");
  render(<ShiftPlan />);
  expect(screen.queryByRole("table")).toBeNull();
  expect(replay).not.toHaveBeenCalled();
  fireEvent.change(screen.getByLabelText("Priorité de bionettoyage prévue"), {target:{value:"U0"}});
  expect(replay).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole("button", { name: "Tester ce plan sur quatre heures" }));
  const table = await screen.findByRole("table", {name:/Effet du changement/});
  expect(replay).toHaveBeenCalledWith(expect.objectContaining({
    shift_plan: expect.objectContaining({planned_unit_id:"U0", alternative_unit_id:"U1", recorded_at:demo.packet.origin.at}),
    departure_bookings: demo.packet.departure_bookings, generate_plans:false, plans:[],
  }));
  expect(live).not.toHaveBeenCalled();
  expect(within(table).getByRole("row", {name:/U0.*en plus/})).toBeTruthy();
  expect(screen.getByRole("heading", { name: "Conserver le plan consigné" })).toBeTruthy();
  expect(screen.getByRole("link", { name:/Relire cette comparaison/ }).getAttribute("href")).toBe("#/latent/shift-a");
  fireEvent.click(screen.getByRole("button", {name:"Modifier le plan et rejouer"}));
  expect(screen.queryByRole("table")).toBeNull();
});

test("a historical shift preserves the decision and its deadline without prompting again", async () => {
  const review = demo.reviews.U1 as ShiftPlanReview;
  const conditional = {...review, delayed:{...review.delayed!, supports_change:true}};
  const get = vi.spyOn(api, "archivedLatentScenarios")
    .mockResolvedValueOnce(archivedShift({...conditional, status:"confirm_transport"}))
    .mockResolvedValueOnce(archivedShift({...conditional, status:"keep_unresolved"}));
  const replay = vi.spyOn(api, "replayLatentScenarios");
  const {rerender} = render(<LatentForecast archiveId="on-time" />);
  await screen.findByRole("heading",{name:"Confirmation du transport demandée à l’émission"});
  expect(screen.getByText(/était attendue avant/)).toBeTruthy();
  rerender(<LatentForecast archiveId="late" />);
  await screen.findByRole("heading",{name:"Conserver le plan consigné"});
  expect(screen.queryByText(/Confirmer l’horaire du transport .* avant/)).toBeNull();
  expect(get).toHaveBeenCalledTimes(2);
  expect(replay).not.toHaveBeenCalled();
});

test("a live transport prompt expires on server time even if the workstation is two hours behind", () => {
  const review = demo.reviews.U1 as ShiftPlanReview;
  const deadline = Date.parse(review.transport_check!.answer_by);
  vi.useFakeTimers();
  try {
    vi.setSystemTime(deadline - 2 * 3_600_000);
    const receiptClock = {serverTime: deadline - 2000, requestStarted: performance.now(), wallStarted: Date.now()};
    render(<ShiftPlanResult receiptClock={receiptClock} review={{...review, status:"confirm_transport", live_record:{id:"point", received_at:review.recorded_at}}} />);
    expect(screen.getByText(/Confirmer l’horaire du transport .* avant/)).toBeTruthy();
    act(() => vi.advanceTimersByTime(2000));
    expect(screen.queryByText(/Confirmer l’horaire du transport .* avant/)).toBeNull();
    expect(screen.getByRole("heading",{name:"Conserver le plan consigné"})).toBeTruthy();
  } finally { vi.useRealTimers(); }
});

test("retries an imported live plan with its original recorded time and delivery key", async () => {
  const live = vi.spyOn(api,"latentScenarios").mockRejectedValueOnce(new ApiError(503,"offline"))
    .mockResolvedValueOnce(archivedShift(demo.reviews.U0 as ShiftPlanReview));
  render(<ShiftPlan />);
  const file = new File([], "point-lits.json", {type:"application/json"});
  Object.defineProperty(file,"text",{value:async () => JSON.stringify(demo.packet)});
  fireEvent.change(screen.getByLabelText("Fichier JSON du point lits"),{target:{files:[file]}});
  fireEvent.click(await screen.findByLabelText(/Consigner en observation/));
  fireEvent.change(screen.getByLabelText("Priorité de bionettoyage prévue"),{target:{value:"U0"}});
  const submit = screen.getByRole("button",{name:"Consigner et comparer"});
  fireEvent.click(submit);
  await screen.findByRole("alert");
  fireEvent.click(submit);
  await screen.findByRole("table",{name:/Effet du changement/});
  expect(live.mock.calls).toHaveLength(2);
  expect(live.mock.calls[1]!.slice(0,2)).toEqual(live.mock.calls[0]!.slice(0,2));
  expect(live.mock.calls[0]![1]).toBeTruthy();
});

test("selecting another file immediately withdraws the previous point lits, including on read failure", async () => {
  const live = vi.spyOn(api, "latentScenarios");
  render(<ShiftPlan />);
  const input = screen.getByLabelText("Fichier JSON du point lits");
  const file = (name: string, read: () => Promise<string>) => {
    const f = new File([], name);
    Object.defineProperty(f, "text", {value:read});
    return f;
  };
  fireEvent.change(input, {target:{files:[file("A.json", async () => JSON.stringify(demo.packet))]}});
  fireEvent.click(await screen.findByLabelText(/Consigner en observation/));
  let finish!: (value: string) => void;
  const slow = new Promise<string>(resolve => { finish = resolve; });
  fireEvent.change(input, {target:{files:[file("B.json", () => slow)]}});
  expect(screen.queryByRole("button", {name:"Consigner et comparer"})).toBeNull();
  await act(async () => { finish("{}"); });
  await screen.findByRole("alert");
  expect(screen.queryByRole("button", {name:"Consigner et comparer"})).toBeNull();
  expect(screen.queryByLabelText(/Consigner en observation/)).toBeNull();
  expect(live).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole("button", {name:"Revenir à la garde synthétique"}));
  expect(screen.getByRole("button", {name:"Tester ce plan sur quatre heures"})).toBeTruthy();
});

test("a live retry uses the new server receipt time even when the archived transport question is older", async () => {
  const review: ShiftPlanReview = {
    ...demo.reviews.U1 as ShiftPlanReview, status: "confirm_transport",
    live_record: { id:"initial", received_at:demo.packet.origin.at },
  };
  const deadline = Date.parse(review.transport_check!.answer_by);
  vi.spyOn(Date, "now").mockReturnValue(deadline - 2 * 3_600_000);
  vi.spyOn(api, "latentScenarios").mockImplementation(async (_body, _key, receivedAt) => {
    receivedAt?.(new Date(deadline + 10).toISOString());
    return {...archivedShift(review), mode: "live"};
  });
  render(<ShiftPlan />);
  const file = new File([], "garde.json");
  Object.defineProperty(file, "text", {value:async () => JSON.stringify(demo.packet)});
  fireEvent.change(screen.getByLabelText("Fichier JSON du point lits"), {target:{files:[file]}});
  fireEvent.click(await screen.findByLabelText(/Consigner en observation/));
  fireEvent.click(screen.getByRole("button", {name:"Consigner et comparer"}));
  await screen.findByRole("heading", {name:"Conserver le plan consigné"});
  expect(screen.queryByText(/Confirmer l’horaire du transport .* avant/)).toBeNull();
});

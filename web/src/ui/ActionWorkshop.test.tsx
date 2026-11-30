import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { vi } from "vitest";
import { api } from "../api/client";
import type { DeskSituation, ComputerUseTask, OperationalScenarios } from "../api/types";
import { ActionWorkshop } from "./ActionWorkshop";

const c: DeskSituation = {id: "orientation-ready", title: "Orientation", description: "Dossier fictif prêt."};
const seal="b".repeat(64);
const ex = {key: "synthetic-1", viewer_token: "e".repeat(64), operator_token: "o".repeat(64),
  site: "cu-demo-1", anchor: "2026-12-01T08:00:00Z",
  model: "Qwen/Qwen3.5-27B" as const, scope: "synthetic_desk_only" as const};
afterEach(() => { vi.restoreAllMocks(); sessionStorage.clear(); });

it("preparing an orientation never approves it or substitutes a cleaning recommendation", async () => {
  vi.spyOn(api, "computerUseSituations").mockResolvedValue([c]);
  const create = vi.spyOn(api, "createComputerUseExercise").mockResolvedValue(ex);
  const task: ComputerUseTask = {episode: "atelier-1", phase: "proposed", digest: "b".repeat(64),
    reason: null, events: [], receipt: null, can_approve: true,
    decision_sha256:seal, decision:{engine:"desk-counterfactuals/v1",episode:"atelier-1",site:ex.site,
      as_of:ex.anchor,reference:"no_op",facts:[],metrics:[],source:null,arms:[],situation:c.id,
      selected:"send_orientation_request",target:"dossier-D17",reason:"Dossier validé.",limits:"Exercice."},
    intent: {episode: "atelier-1", action: "send_orientation_request", model: ex.model, title: c.title,
      arm:"send_orientation_request",decision_sha256:seal,
      site: ex.site, before_label: "Prêt", after_label: "Transmis, pas admis.", window: "demo",
      issued_at: ex.anchor, start: ex.anchor, end: ex.anchor, input: "demo", bundle: "atelier-v1"}};
  const stage = vi.spyOn(api, "compareComputerUse").mockResolvedValue(task);
  const approve = vi.spyOn(api, "approveComputerUse").mockResolvedValue({...task, phase: "approved", can_approve: false});
  render(<ActionWorkshop />);
  const button = await screen.findByRole("button", {name: /comparer : orientation/i});
  expect(create).not.toHaveBeenCalled(); fireEvent.click(button);
  const confirm = await screen.findByRole("button", {name: /approuver cette demande/i});
  expect(stage).toHaveBeenCalledWith(ex.key, c.id, ex.operator_token);
  expect(approve).not.toHaveBeenCalled();
  expect(screen.queryByText(/Qwen 27B pourra demander la priorité de bionettoyage/)).toBeNull();
  expect(sessionStorage.getItem("hospitalos:synthetic-player:v1")).not.toContain(ex.operator_token);
  fireEvent.click(confirm);
  await waitFor(() => expect(approve).toHaveBeenCalledWith(task.episode, task.digest, ex.operator_token));
});

it("dates a handover before asking for H4 and uses its archive ID without sending a winner", async()=>{
  vi.spyOn(api,"computerUseSituations").mockResolvedValue([c]);
  vi.spyOn(api,"createComputerUseExercise").mockResolvedValue(ex);
  const capture=vi.spyOn(api,"recordHandover").mockResolvedValue({recorded_at:ex.anchor,state_sha256:seal});
  const model=vi.spyOn(api,"latentScenarios").mockResolvedValue({forecast_id:"real-issued-id"} as OperationalScenarios);
  const recommend=vi.spyOn(api,"recommendForForecast").mockResolvedValue({phase:"withheld",episode:"point-1",
    digest:seal,intent:null,reason:null,can_approve:false,receipt:null,events:[]});
  const approve=vi.spyOn(api,"approveComputerUse");
  render(<ActionWorkshop/>);
  fireEvent.click(await screen.findByLabelText("Arrivée physiquement constatée"));
  fireEvent.click(screen.getByText("Prévoir la tension et comparer les actions"));
  await screen.findByText("Aucune action à approuver");
  expect(capture).toHaveBeenCalledWith(ex.key,ex.operator_token,ex.anchor,{arrival_witnessed:true});
  expect(model).toHaveBeenCalledWith(expect.objectContaining({origin:expect.objectContaining({
    hospital_id:ex.site,at:"2026-12-01T08:00:00.000Z"}),flow_readout:null,plans:[]}),ex.key);
  expect(recommend).toHaveBeenCalledWith(ex.key,"real-issued-id",ex.operator_token);
  expect(capture.mock.invocationCallOrder[0]!).toBeLessThan(model.mock.invocationCallOrder[0]!);
  expect(model.mock.invocationCallOrder[0]!).toBeLessThan(recommend.mock.invocationCallOrder[0]!);
  expect(approve).not.toHaveBeenCalled();
});

it("does not offer a substitute forecast or prepare an order when H4 is unavailable",async()=>{
  vi.spyOn(api,"computerUseSituations").mockResolvedValue([c]);
  vi.spyOn(api,"createComputerUseExercise").mockResolvedValue(ex);
  vi.spyOn(api,"recordHandover").mockResolvedValue({recorded_at:ex.anchor,state_sha256:seal});
  vi.spyOn(api,"latentScenarios").mockRejectedValue(new Error("unavailable"));
  const recommend=vi.spyOn(api,"recommendForForecast");
  render(<ActionWorkshop/>);fireEvent.click(screen.getByText("Prévoir la tension et comparer les actions"));
  expect((await screen.findByRole("alert")).textContent).toContain("Aucun ordre approuvé");
  expect(recommend).not.toHaveBeenCalled();
});

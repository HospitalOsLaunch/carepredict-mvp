import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { vi } from "vitest";
import { api } from "../api/client";
import type { ComputerUseTask } from "../api/types";
import { ComputerUse } from "./ComputerUse";

const intent = {
  episode: "forecast-1", bundle: "bundle-1", input: "a".repeat(64), window: "point-1",
  issued_at: "2026-12-01T08:00:00Z", site: "cu-demo-test",
  action: "request_cleaning_priority" as const, from_unit: "U0", unit: "U1",
  start: "2026-12-01T09:00:00Z", end: "2026-12-01T11:00:00Z",
  model: "Qwen/Qwen3.5-27B" as const,
  arm:"shift-change", decision_sha256:"d".repeat(64),
};

function task(phase: ComputerUseTask["phase"] = "proposed"): ComputerUseTask {
  return {
    episode: "forecast-1", intent, digest: "b".repeat(64), phase, reason: null,
    can_approve: phase === "proposed", receipt: null, events: [],
    decision_sha256:intent.decision_sha256, decision:{engine:"archived-latent-h4/v1",episode:intent.episode,
      site:intent.site,as_of:intent.issued_at,situation:"shift-plan-h4",reference:"no_op",source:null,
      facts:[],metrics:[],arms:[],selected:intent.arm,target:"priority-U1",reason:"Vérifié.",limits:"Synthétique."},
  };
}

afterEach(() => vi.restoreAllMocks());

it("shows the archive-derived action and requires an explicit approval", async () => {
  vi.spyOn(api, "approveComputerUse").mockResolvedValue(task("approved"));
  render(<ComputerUse initial={task()} operator="operator" />);
  expect(screen.getByText(/priorité de bionettoyage à/i).textContent).toContain("U1");
  expect(screen.getByText(/empreinte à approuver/i).textContent).toContain("b".repeat(64));
  fireEvent.click(screen.getByRole("button", {name: /approuver cette demande exacte/i}));
  await waitFor(() => expect(api.approveComputerUse).toHaveBeenCalledWith(
    "forecast-1", "b".repeat(64), "operator",
  ));
  expect(await screen.findByText(/en attente du worker Qwen/i)).not.toBeNull();
});

it("displays an uncertain execution and never states the pressure fell",()=>{
  render(<ComputerUse initial={{...task("review"),can_approve:false,attempts:[{seq:5,
    at:intent.issued_at,status:"indeterminate",stage:"submit",detail:"TimeoutError"}]}}/>);
  expect(screen.getByText(/envoi incertain : ne pas répéter/i)).not.toBeNull();
  expect(screen.getByText(/effet sur la tension : non mesuré/i)).not.toBeNull();
  expect(screen.queryByRole("button",{name:/approuver/i})).toBeNull();
});

it("never authorizes an unbound decision",()=>{
  render(<ComputerUse initial={{...task(),decision_sha256:"wrong"}} operator="operator"/>);
  expect(screen.queryByRole("button",{name:/approuver/i})).toBeNull();
});

it("polls with the episode grant, flags a gap, and recovers on a factual status", async () => {
  vi.useFakeTimers();
  const poll = vi.spyOn(api, "computerUseTask").mockRejectedValueOnce(new Error("offline")).mockResolvedValueOnce(task("verified"));
  const view = render(<ComputerUse initial={task("running")} viewer="viewer" />);
  try {
    await act(async () => { await vi.advanceTimersByTimeAsync(1500); });
    expect(poll).toHaveBeenCalledWith(intent.episode, "viewer");
    expect(screen.getByText(/le résultat actuel n’est pas vérifié/i)).not.toBeNull();
    await act(async () => { await vi.advanceTimersByTimeAsync(1500); });
    expect(screen.getByText(/demande enregistrée et relue/i)).not.toBeNull();
    expect(screen.queryByText(/suivi interrompu/i)).toBeNull();
    await act(async () => { await vi.advanceTimersByTimeAsync(4000); });
    expect(poll).toHaveBeenCalledTimes(2);
  } finally { view.unmount(); vi.useRealTimers(); }
});

it("only requests readback for a matching receipt, never a new approval", async () => {
  const t = task("review");
  const receipt = {...intent, digest:t.digest, registered_at:intent.issued_at};
  const resume = vi.spyOn(api, "resumeComputerUseReadback").mockResolvedValue({...t, phase:"readback_queued",receipt});
  const approve = vi.spyOn(api, "approveComputerUse");
  const v = render(<ComputerUse initial={{...t, can_approve:false, can_resume_readback:true, receipt}} operator="op"/>);
  fireEvent.click(screen.getByRole("button",{name:/relecture du reçu.*sans nouvelle saisie/i}));
  await waitFor(() => expect(resume).toHaveBeenCalledWith(t.episode,t.digest,"op"));
  expect(approve).not.toHaveBeenCalled();
  v.unmount();
  render(<ComputerUse initial={{...t, can_resume_readback:true, receipt:{...receipt, digest:"wrong"}}} operator="op"/>);
  expect(screen.queryByRole("button",{name:/relecture du reçu|approuver/i})).toBeNull();
});

it("never offers approval for a withheld action", () => {
  render(<ComputerUse initial={{...task("withheld"), intent: null, can_approve: false}} />);
  expect(screen.queryByRole("button")).toBeNull();
  expect(screen.getByText(/ne permettent pas de proposer/i)).not.toBeNull();
});

it("requires confirmation and preserves uncertainty after closure", async () => {
  const close = vi.spyOn(api, "closeUncertainComputerUse").mockResolvedValue(task("closed_uncertain"));
  render(<ComputerUse initial={{...task("review"), can_close_uncertain:true}} operator="operator" />);
  fireEvent.click(screen.getByRole("button", {name:/clôturer sans/i}));
  expect(close).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole("button", {name:/confirmer la clôture/i}));
  expect(await screen.findByText("Envoi clôturé sans confirmation")).not.toBeNull();
  expect(close).toHaveBeenCalledWith(intent.episode, "b".repeat(64), "operator");
  expect(screen.queryByRole("button", {name:/approuver|clôturer/i})).toBeNull();
});

it("refreshes eligibility without sending an approval", async () => {
  vi.spyOn(api, "computerUseTask").mockResolvedValue({...task("review"), can_approve:true});
  const approve = vi.spyOn(api, "approveComputerUse");
  render(<ComputerUse initial={task("review")} viewer="viewer" operator="operator" />);
  fireEvent.click(screen.getByRole("button", {name:/actualiser la demande/i}));
  expect(await screen.findByRole("button", {name:/approuver cette demande/i})).not.toBeNull();
  expect(approve).not.toHaveBeenCalled();
});

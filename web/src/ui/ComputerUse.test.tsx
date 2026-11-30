import { fireEvent, render, screen, waitFor } from "@testing-library/react";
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

it("never offers approval for a withheld action", () => {
  render(<ComputerUse initial={{...task("withheld"), intent: null, can_approve: false}} />);
  expect(screen.queryByRole("button")).toBeNull();
  expect(screen.getByText(/ne permettent pas de proposer/i)).not.toBeNull();
});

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
};

function task(phase: ComputerUseTask["phase"] = "proposed"): ComputerUseTask {
  return {
    episode: "forecast-1", intent, digest: "b".repeat(64), phase, reason: null,
    can_approve: phase === "proposed", receipt: null, events: [],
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

it("never offers approval for a withheld action", () => {
  render(<ComputerUse initial={{...task("withheld"), intent: null, can_approve: false}} />);
  expect(screen.queryByRole("button")).toBeNull();
  expect(screen.getByText(/ne permettent pas de proposer/i)).not.toBeNull();
});

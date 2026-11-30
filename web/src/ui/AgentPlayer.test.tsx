import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { vi } from "vitest";
import { api, ApiError } from "../api/client";
import type { AgentFeed, AgentStep } from "../api/types";
import { AgentPlayer } from "./AgentPlayer";

const grant = {episode: "atelier-1", viewer: "a".repeat(64)};
const step = (seq: number, kind: AgentStep["kind"], extra: Partial<AgentStep> = {}): AgentStep => ({
  seq, kind, at: "2026-12-01T08:00:00Z", target: null, px: null, py: null, frame: null, ...extra,
});
const feed = (phase: AgentFeed["phase"], steps: AgentStep[]): AgentFeed => ({
  episode: grant.episode, steps, phase, expires_at: 1893456000, at_limit: false,
});
afterEach(() => vi.restoreAllMocks());

it("replays the recorded gesture without writing, with the pointer on its actual image", async () => {
  const approval = vi.spyOn(api, "approveComputerUse");
  vi.spyOn(api, "computerUseReplay").mockResolvedValue(feed("verified", [
    step(12, "start"), step(13, "inspect", {frame: 13, target: "mission-R04"}),
    step(14, "click", {frame: 13, px: .25, py: .75, target: "mission-R04"}),
    step(15, "verified"),
  ]));
  const frame = vi.spyOn(api, "computerUseFrame").mockResolvedValue(new Blob(["synthetic"]));
  const originalCreate = URL.createObjectURL, originalRevoke = URL.revokeObjectURL;
  URL.createObjectURL = vi.fn(() => "blob:synthetic-frame"); URL.revokeObjectURL = vi.fn();
  try {
    const view = render(<AgentPlayer {...grant} />);
    const img = await screen.findByRole("img", {name: /poste synthétique/});
    expect(img.getAttribute("src")).toBe("blob:synthetic-frame");
    fireEvent.click(screen.getByRole("button", {name: "Suivant"}));
    const cursor = view.container.querySelector<HTMLElement>(".cu-pointer");
    expect([cursor?.style.left, cursor?.style.top]).toEqual(["25%", "75%"]);
    expect(view.container.querySelector(".cu-caption")?.textContent).toContain("Clic effectué : mission IDE R04");
    fireEvent.click(screen.getByRole("button", {name: "Suivant"}));
    expect(screen.queryByRole("img")).toBeNull();
    expect(frame).toHaveBeenCalledWith(grant.episode, grant.viewer, 13, expect.any(AbortSignal));
    expect(approval).not.toHaveBeenCalled();
    view.unmount();
    expect(URL.revokeObjectURL).toHaveBeenCalledWith("blob:synthetic-frame");
  } finally { URL.createObjectURL = originalCreate; URL.revokeObjectURL = originalRevoke; }
});

it("polls forward without moving a paused viewer and can return to live", async () => {
  const read = vi.spyOn(api, "computerUseReplay")
    .mockResolvedValueOnce(feed("running", [step(1, "start")]))
    .mockResolvedValue(feed("running", [step(2, "click", {target: "bed-U104"})]));
  const view = render(<AgentPlayer {...grant} />);
  fireEvent.click(await screen.findByRole("button", {name: "Pause"}));
  await waitFor(() => expect(read).toHaveBeenCalledWith(grant.episode, grant.viewer, 1),
    {timeout: 3000});
  expect(view.container.querySelector(".cu-caption")?.textContent).toContain("1 / 2");
  fireEvent.click(screen.getByRole("button", {name: "Suivre en direct"}));
  expect(view.container.querySelector(".cu-caption")?.textContent).toContain("lit U1-04");
});

it("distinguishes no steps from denied access; neither opens a workstation", async () => {
  vi.spyOn(api, "computerUseReplay").mockResolvedValueOnce(feed("approved", []))
    .mockRejectedValue(new ApiError(404, "indisponible"));
  const view = render(<AgentPlayer {...grant} />);
  expect(await screen.findByText(/aucun geste enregistré/i)).not.toBeNull();
  expect(await screen.findByRole("alert", {}, {timeout: 3000})).not.toBeNull();
  expect(view.container.querySelector("iframe, img")).toBeNull();
});

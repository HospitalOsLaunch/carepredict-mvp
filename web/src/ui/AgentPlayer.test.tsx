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

const goal = "Retrouver le poste de transport pour la demande T07.";
const audit = (seq: number, event: string, detail: string) => ({
  seq, at: "2026-12-01T08:01:00Z", event, detail,
});
const navigation = [
  audit(70, "navigation_step", JSON.stringify({goal, link: "Répertoire", system: null, private: "interne"})),
  audit(71, "navigation_step", "ancien format illisible"),
  audit(72, "navigation_ready", JSON.stringify({goal, system: "Transport interne"})),
  audit(73, "navigation_resumed", JSON.stringify({goal, system: "Transport interne"})),
  audit(74, "other", "détail privé"),
];

it("plays directory frames without a click marker and shows only recorded, readable memory", async () => {
  const task = vi.spyOn(api, "computerUseTask");
  vi.spyOn(api, "computerUseReplay").mockResolvedValue(feed("verified", [
    step(8, "navigate", {frame: 8}),
    step(9, "inspect", {target: "move-T07"}),
    step(10, "inspect", {target: "submit"}),
  ]));
  const frame = vi.spyOn(api, "computerUseFrame").mockResolvedValue(new Blob(["synthetic"]));
  const create = URL.createObjectURL, revoke = URL.revokeObjectURL;
  URL.createObjectURL = vi.fn(() => "blob:directory");
  URL.revokeObjectURL = vi.fn();
  try {
    const view = render(<AgentPlayer {...grant} events={navigation} />);
    await screen.findByRole("img");
    expect(frame).toHaveBeenCalledWith(grant.episode, grant.viewer, 8, expect.any(AbortSignal));
    expect(view.container.querySelector(".cu-pointer")).toBeNull();
    expect(screen.getByRole("slider").getAttribute("aria-valuetext")).toMatch(/consulte le répertoire/);
    expect(screen.getByText(goal)).not.toBeNull();
    expect(screen.getByText("Transport interne")).not.toBeNull();
    fireEvent.click(screen.getByText("Parcours enregistré"));
    expect(screen.getByText("Lien suivi · Répertoire")).not.toBeNull();
    expect(screen.getByText("Reprise du parcours · Transport interne")).not.toBeNull();
    expect(view.container.textContent).not.toMatch(/ancien format|détail privé|"private"/);
    fireEvent.click(screen.getByRole("button", {name: "Suivant"}));
    expect(screen.getByRole("slider").getAttribute("aria-valuetext")).toMatch(/demande de transport T07/);
    fireEvent.click(screen.getByRole("button", {name: "Suivant"}));
    expect(screen.getByRole("slider").getAttribute("aria-valuetext")).toMatch(/avant de confirmer/);
    expect(task).not.toHaveBeenCalled();
    view.unmount();
  } finally { URL.createObjectURL = create; URL.revokeObjectURL = revoke; }
});

it("recovers memory only for the authorized episode when reopening the player", async () => {
  vi.spyOn(api, "computerUseReplay").mockResolvedValue(feed("verified", [step(8, "navigate")]));
  const task = vi.spyOn(api, "computerUseTask").mockResolvedValue({
    episode: grant.episode, intent: null, phase: "verified", digest: "test", reason: null,
    can_approve: false, receipt: null, events: navigation,
  });
  const view = render(<AgentPlayer {...grant} />);
  await screen.findByText(goal);
  expect(task).toHaveBeenCalledWith(grant.episode, grant.viewer);
  const other = {episode: "atelier-2", viewer: "b".repeat(64)};
  vi.mocked(api.computerUseReplay).mockResolvedValue({
    ...feed("verified", [step(9, "navigate")]), episode: other.episode,
  });
  view.rerender(<AgentPlayer {...other} />);
  await waitFor(() => expect(task).toHaveBeenCalledWith(other.episode, other.viewer));
  expect(screen.queryByText(goal)).toBeNull();
});

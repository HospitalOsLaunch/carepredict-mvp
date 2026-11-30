import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { vi } from "vitest";
import { api } from "../api/client";
import type { AtelierCase, ComputerUseTask } from "../api/types";
import { ActionWorkshop } from "./ActionWorkshop";

const c: AtelierCase = {action: "send_orientation_request", title: "Transmettre une demande d’orientation",
  system: "Orientation · type ViaTrajectoire", before: "Dossier fictif prêt.", after: "Transmis, pas admis."};
afterEach(() => { vi.restoreAllMocks(); sessionStorage.clear(); });

it("preparing an orientation never approves it or substitutes a cleaning recommendation", async () => {
  vi.spyOn(api, "computerUseCases").mockResolvedValue([c]);
  const ex = {key: "synthetic-1", viewer_token: "e".repeat(64), operator_token: "o".repeat(64),
    site: "cu-demo-1", anchor: "2026-12-01T08:00:00Z",
    model: "Qwen/Qwen3.5-27B" as const, scope: "synthetic_desk_only" as const};
  const create = vi.spyOn(api, "createComputerUseExercise").mockResolvedValue(ex);
  const task: ComputerUseTask = {episode: "atelier-1", phase: "proposed", digest: "b".repeat(64),
    reason: null, events: [], receipt: null, can_approve: true,
    intent: {episode: "atelier-1", action: c.action, model: ex.model, title: c.title,
      site: ex.site, before_label: c.before, after_label: c.after, window: "demo",
      issued_at: ex.anchor, start: ex.anchor, end: ex.anchor, input: "demo", bundle: "atelier-v1"}};
  const stage = vi.spyOn(api, "stageComputerUse").mockResolvedValue(task);
  const approve = vi.spyOn(api, "approveComputerUse").mockResolvedValue({...task, phase: "approved", can_approve: false});
  render(<ActionWorkshop />);
  const button = await screen.findByRole("button", {name: /préparer : transmettre/i});
  expect(create).not.toHaveBeenCalled(); fireEvent.click(button);
  const confirm = await screen.findByRole("button", {name: /approuver cette demande/i});
  expect(stage).toHaveBeenCalledWith(ex.key, c.action, ex.operator_token);
  expect(approve).not.toHaveBeenCalled();
  expect(screen.queryByText(/Qwen 27B pourra demander la priorité de bionettoyage/)).toBeNull();
  expect(sessionStorage.getItem("hospitalos:synthetic-player:v1")).not.toContain(ex.operator_token);
  fireEvent.click(confirm);
  await waitFor(() => expect(approve).toHaveBeenCalledWith(task.episode, task.digest, ex.operator_token));
});

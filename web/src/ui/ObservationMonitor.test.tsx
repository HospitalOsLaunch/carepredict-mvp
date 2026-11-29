import { fireEvent, render, screen } from "@testing-library/react";
import { api, ApiError } from "../api/client";
import { ObservationMonitor } from "./ObservationMonitor";

afterEach(() => vi.restoreAllMocks());

test("identifies the local feed and displays factual errors for distinct windows", async () => {
  const from = "2026-03-12T09:00:00Z";
  const next = "2026-03-12T10:00:00Z";
  const to = "2026-03-12T11:00:00Z";
  vi.spyOn(api, "observationOrigins").mockResolvedValue([{episode_id: "e", hospital_id: "site-reseau", mode: "delayed_capture", as_of: from, recorded_at: "2026-03-12T09:00:01Z", receipt_count: 2}]);
  const scores = vi.spyOn(api, "observationScores").mockResolvedValue([
    {query_id:"q1",target:"arrivals",unit_id:"B",skill:null,window_start:from,window_end:next,process_start:null,status:"retrospective",absolute_error:null,brier_score:null},
    {query_id:"q2",target:"arrivals",unit_id:"B",skill:null,window_start:next,window_end:to,process_start:null,status:"scored",absolute_error:2,brier_score:1},
    {query_id:"network",target:"network_deficit",unit_id:null,skill:null,window_start:next,window_end:to,process_start:null,status:"unmatched_execution",absolute_error:null,brier_score:null},
  ]);
  render(<ObservationMonitor />);
  const toggle = await screen.findByRole("button", {name:/Écarts observés pour site-reseau/});
  expect(screen.getByText(/Après l’origine/)).toBeTruthy();
  expect(scores).not.toHaveBeenCalled();
  fireEvent.click(toggle);
  expect(await screen.findByText(/Écart absolu de 2 patients/)).toBeTruthy();
  expect(screen.getByText(/Fenêtre déjà commencée à l’émission/)).toBeTruthy();
  expect(screen.getByText(/Plan exécuté hors comparaison/)).toBeTruthy();
  expect(scores).toHaveBeenCalledWith("e");
});

test.each([
  [404,"La collecte réseau est désactivée"],
  [503,"Le service de suivi est injoignable"],
])("distinguishes a disabled journal from an unavailable service (%s)", async (code,message) => {
  vi.spyOn(api,"observationOrigins").mockRejectedValue(new ApiError(Number(code),""));
  render(<ObservationMonitor />);
  expect(await screen.findByText(new RegExp(String(message)))).toBeTruthy();
});

test("an enabled journal with no origin never substitutes sample episodes", async () => {
  vi.spyOn(api,"observationOrigins").mockResolvedValue([]);
  render(<ObservationMonitor />);
  expect(await screen.findByText(/Première origine synthétique en attente/)).toBeTruthy();
  expect(screen.queryByRole("button")).toBeNull();
});

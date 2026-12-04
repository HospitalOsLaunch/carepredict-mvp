import { render, renderHook, screen, waitFor } from "@testing-library/react";
import { App } from "./App";
import { api, ApiError } from "./api/client";
import { useAssessment } from "./data/useAssessment";
import { useDecision } from "./data/useDecision";
import live from "./fixtures/live.json";
import type { LiveSnapshot } from "./api/types";

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

it("reports an offline API without showing a synthetic proposal", async () => {
  vi.stubGlobal("scrollTo", vi.fn());
  vi.spyOn(api, "health").mockRejectedValue(new TypeError("offline"));
  render(<App />);
  expect(await screen.findByRole("button", { name: "Réessayer" })).toBeTruthy();
  expect(screen.queryByText("Démonstration")).toBeNull();
  expect(screen.queryByRole("button", { name: /Valider/ })).toBeNull();
});

it.each([404, 409, 503, "timeout"])("keeps live unavailable on %s", async (status) => {
  vi.spyOn(api, "health").mockResolvedValue({ status: "ok", mode: "shadow" });
  vi.spyOn(api, "live").mockRejectedValue(typeof status === "number"
    ? new ApiError(status, "indisponible") : new DOMException("", "AbortError"));
  const plan = vi.spyOn(api, "plan");
  const { result } = renderHook(useAssessment);
  await waitFor(() => expect(result.current.connection).toBe("unavailable"));
  expect(result.current.error).toBeTruthy();
  expect(result.current.assessment).toBeNull();
  expect(result.current.units).toEqual([]);
  expect(plan).not.toHaveBeenCalled();
});

it("loads the live snapshot without demo units", async () => {
  vi.spyOn(api, "health").mockResolvedValue({ status: "ok", mode: "shadow" });
  vi.spyOn(api, "live").mockResolvedValue(live.snapshot as unknown as LiveSnapshot);
  const { result } = renderHook(useAssessment);
  await waitFor(() => expect(result.current.assessment?.origin).toBe("api-live"));
  expect(result.current.units).toHaveLength(1);
});

it("keeps the 24-hour plan empty when the engine is offline", async () => {
  vi.stubGlobal("fetch", vi.fn().mockRejectedValue(new TypeError("offline")));
  const { result } = renderHook(useDecision);
  await waitFor(() => expect(result.current.error).toBeTruthy());
  expect(result.current.auto).toBeNull();
  expect(result.current.manualExamples).toEqual([]);
  expect(result.current.units).toEqual([]);
});

it("does not import demo or unclassified history into the live journal", async () => {
  const { journal, useJournal } = await import("./data/journal");
  localStorage.setItem("hospitalos.journal.v1", '[{"id":"legacy"}]');
  localStorage.setItem("hospitalos.journal.v2.fixture", '[{"id":"demo"}]');
  localStorage.setItem("hospitalos.journal.v2.api-live", '[{"id":"live"}]');
  journal.reset();
  const { result } = renderHook(useJournal);
  expect(result.current.records).toEqual([]);
  expect(localStorage.getItem("hospitalos.journal.v1")).toContain("legacy");
  localStorage.clear();
  journal.reset();
});

it("offers explicit site sign-in when the API requires an account", async () => {
  vi.stubGlobal("scrollTo", vi.fn());
  vi.spyOn(api, "health").mockRejectedValue(new ApiError(401, "Connexion requise"));
  render(<App />);
  const login = await screen.findByRole("link", {name:"Se connecter"});
  expect(login.getAttribute("href")).toBe("/api/login");
  expect(screen.queryByRole("button", {name:"Valider"})).toBeNull();
});

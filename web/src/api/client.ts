import type { ComputerUseExercise, ComputerUseTask, FactualReceipt, OperationalScenarios, LiveSnapshot, ObservationOrigin, ObservedError, Plan, PlanRequest, PlanningOptions, ShadowEpisode } from "./types";

// Local FastAPI hybrid app, proxied by Vite under /api (see vite.config.ts).
// The API has no authentication and no execution endpoint by design.
const BASE = (import.meta.env.VITE_HOSPITALOS_API as string | undefined) ?? "/api";

export class ApiError extends Error {
  constructor(
    readonly status: number,
    readonly detail: string,
  ) {
    super(`HTTP ${status}: ${detail}`);
  }
}

async function call<T>(path: string, init?: RequestInit, timeoutMs = 20000, receivedAt?: (at: string) => void): Promise<T> {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  try {
    const headers = new Headers(init?.headers);
    headers.set("Content-Type", "application/json");
    headers.set("Accept", "application/json");
    const response = await fetch(`${BASE}${path}`, {
      ...init,
      signal: controller.signal,
      headers,
    });
    if (!response.ok) {
      let detail = response.statusText;
      try {
        const body = (await response.json()) as { detail?: unknown };
        detail = typeof body.detail === "string" ? body.detail : JSON.stringify(body.detail);
      } catch {
        /* non-JSON error body */
      }
      throw new ApiError(response.status, detail);
    }
    if (receivedAt) {
      const received = response.headers.get("X-HospitalOS-Received-At");
      if (received) receivedAt(received);
    }
    return (await response.json()) as T;
  } finally {
    clearTimeout(timer);
  }
}

export const api = {
  createComputerUseExercise: () =>
    call<ComputerUseExercise>("/hybrid/cu/exercises", {method: "POST", body: "{}"}),
  publishComputerUse: (key: string, forecastId: string) =>
    call<ComputerUseTask>(`/hybrid/cu/exercises/${encodeURIComponent(key)}/publish/${encodeURIComponent(forecastId)}`,
      {method: "POST", body: "{}"}),
  computerUseTask: (forecastId: string) =>
    call<ComputerUseTask>(`/hybrid/cu/tasks/${encodeURIComponent(forecastId)}`),
  approveComputerUse: (forecastId: string, digest: string) =>
    call<ComputerUseTask>(`/hybrid/cu/tasks/${encodeURIComponent(forecastId)}/approve`,
      {method: "POST", body: JSON.stringify({digest})}),
  latentScenarios: (body: unknown, deliveryKey?: string, receivedAt?: (at: string) => void) =>
    call<OperationalScenarios>("/hybrid/latent/scenarios", {method: "POST", body: JSON.stringify(body),
      headers: deliveryKey ? {"Idempotency-Key": deliveryKey} : undefined}, undefined, receivedAt),
  replayLatentScenarios: (body: unknown) =>
    call<OperationalScenarios>("/hybrid/latent/scenarios/replay", { method: "POST", body: JSON.stringify(body) }),
  archivedLatentScenarios: (forecastId: string) =>
    call<OperationalScenarios>(`/hybrid/latent/scenarios/${encodeURIComponent(forecastId)}`),
  submitScenarioOutcome: (body: unknown) =>
    call<FactualReceipt>("/hybrid/latent/outcome", {method: "POST", body: JSON.stringify(body)}),
  scenarioOutcome: (id: string) =>
    call<FactualReceipt | null>(`/hybrid/latent/scenarios/${encodeURIComponent(id)}/outcome`),
  latentForecast: (origin: unknown, action: unknown[]) => call<{unit_ids: string[]; model_version: number; minutes: number[]; mean: number[][][]; lower90: number[][][]; upper90: number[][][]}>("/hybrid/latent/forecast", {method: "POST", body: JSON.stringify({origin, action})}),
  observationOrigins: () => call<ObservationOrigin[]>("/hybrid/dynamics/monitor"),
  observationScores: (episodeId: string) => call<ObservedError[]>(`/hybrid/dynamics/monitor/${encodeURIComponent(episodeId)}`),
  health: () => call<{ status: string; mode: string }>("/health", undefined, 2500),
  live: () => call<LiveSnapshot>("/hybrid/live"),
  shadow: (options: PlanningOptions) =>
    call<ShadowEpisode>("/hybrid/shadow", { method: "POST", body: JSON.stringify(options) }),
  plan: (request: PlanRequest) =>
    call<Plan>("/hybrid/plan", { method: "POST", body: JSON.stringify(request) }),
};

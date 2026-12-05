import type { AgentFeed, ComputerUseExercise, ComputerUseTask, FactualReceipt, OperationalScenarios, LiveSnapshot, ObservationOrigin, ObservedError, Plan, PlanRequest, PlanningOptions, ShadowEpisode } from "./types";
import type { DeskSituation, PressureFacts } from "./types";

// Local FastAPI hybrid app, proxied by Vite under /api (see vite.config.ts).
// The observation app has no execution endpoint. Playback belongs to the opt-in local sandbox.
const BASE = (import.meta.env.VITE_HOSPITALOS_API as string | undefined) ?? "/api";

export class ApiError extends Error {
  constructor(
    readonly status: number,
    readonly detail: string,
    readonly retryAfter: string | null = null,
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
      throw new ApiError(response.status, detail, response.headers.get("Retry-After"));
    }
    const data = await response.json() as T;
    if (receivedAt) {
      const received = response.headers.get("X-HospitalOS-Received-At");
      if (received) receivedAt(received);
    }
    return data;
  } finally {
    clearTimeout(timer);
  }
}

export const api = {
  recentGuards: () => call<{forecast_id:string;observed_at:string;horizon_hours:number;unit_ids:string[]}[]>(
    "/hybrid/latent/comparisons", {cache:"no-store"}),
  guardComparison: (id: string, follow: boolean, known?: string) => {
    const query = new URLSearchParams();
    if (follow) query.set("follow", "true");
    if (known) query.set("known", known);
    return call<import("./guard").ComparisonResponse>(
      `/hybrid/latent/comparisons/${encodeURIComponent(id)}?${query}`, {cache: "no-store"}, 120000);
  },
  recordHandover: (key:string, operator:string, effective_at:string, facts:PressureFacts) =>
    call<{recorded_at:string; state_sha256:string}>(`/hybrid/cu/exercises/${encodeURIComponent(key)}/context`,
      {method:"POST", headers:{"X-CU-Operator":operator}, body:JSON.stringify({effective_at,facts})}),
  recommendForForecast: (key:string, forecast:string, operator:string) =>
    call<ComputerUseTask>(`/hybrid/cu/exercises/${encodeURIComponent(key)}/forecasts/${encodeURIComponent(forecast)}/recommend`,
      {method:"POST", headers:{"X-CU-Operator":operator}, body:"{}"}),
  computerUseSituations: () => call<DeskSituation[]>("/hybrid/cu/situations"),
  compareComputerUse: (key: string, situation: string, operator: string) => call<ComputerUseTask>(
    `/hybrid/cu/exercises/${encodeURIComponent(key)}/situations/${encodeURIComponent(situation)}/compare`,
    {method: "POST", body: "{}", headers: {"X-CU-Operator": operator}}),
  computerUseReplay: (episode: string, viewer: string, after: number) =>
    call<AgentFeed>(`/hybrid/cu/tasks/${encodeURIComponent(episode)}/replay?after=${after}`,
      {cache: "no-store", headers: {"X-CU-Viewer": viewer}}),
  computerUseFrame: async (episode: string, viewer: string, seq: number, signal: AbortSignal) => {
    const url = `${BASE}/hybrid/cu/tasks/${encodeURIComponent(episode)}/replay/frames/${seq}`;
    const res = await fetch(url, {headers: {"X-CU-Viewer": viewer}, cache: "no-store", signal});
    if (!res.ok) throw new ApiError(res.status, "Capture indisponible.");
    if (res.headers.get("Content-Type")?.split(";")[0] !== "image/png") {
      throw new Error("Format de capture inattendu.");
    }
    return res.blob();
  },
  createComputerUseExercise: () =>
    call<ComputerUseExercise>("/hybrid/cu/exercises", {method: "POST", body: "{}"}),
  publishComputerUse: (key: string, forecastId: string, operator?: string) =>
    call<ComputerUseTask>(`/hybrid/cu/exercises/${encodeURIComponent(key)}/publish/${encodeURIComponent(forecastId)}`,
      {method: "POST", headers: operator ? {"X-CU-Operator": operator} : {}, body: "{}"}),
  computerUseTask: (forecastId: string, viewer: string) =>
    call<ComputerUseTask>(`/hybrid/cu/tasks/${encodeURIComponent(forecastId)}`, {headers: {"X-CU-Viewer": viewer}, cache: "no-store"}),
  approveComputerUse: (forecastId: string, digest: string, operator?: string) =>
    call<ComputerUseTask>(`/hybrid/cu/tasks/${encodeURIComponent(forecastId)}/approve`,
      {method: "POST", headers: operator ? {"X-CU-Operator": operator} : {}, body: JSON.stringify({digest})}),
  resumeComputerUseReadback: (forecastId: string, digest: string, operator?: string) =>
    call<ComputerUseTask>(`/hybrid/cu/tasks/${encodeURIComponent(forecastId)}/resume-readback`,
      {method: "POST", headers: operator ? {"X-CU-Operator": operator} : {}, body: JSON.stringify({digest})}),
  closeUncertainComputerUse: (forecastId: string, digest: string, operator?: string) =>
    call<ComputerUseTask>(`/hybrid/cu/tasks/${encodeURIComponent(forecastId)}/close-uncertain`,
      {method: "POST", headers: operator ? {"X-CU-Operator": operator} : {}, body: JSON.stringify({digest})}),
  latentScenarios: async (body: unknown, deliveryKey?: string,
    receivedAt?: (at: string, start?: {requestStarted: number; wallStarted: number}) => void) => {
    // Freeze the packet across both attempts, even if the operator edits the form.
    const init = {method: "POST", body: JSON.stringify(body),
      headers: deliveryKey ? {"Idempotency-Key": deliveryKey} : undefined};
    const send = () => {
      const start = {requestStarted: performance.now(), wallStarted: Date.now()};
      return call<OperationalScenarios>("/hybrid/latent/scenarios", init, 20000,
        at => receivedAt?.(at, start));
    };
    try {
      return await send();
    } catch (error) {
      const temporary = error instanceof ApiError
        ? [502, 504].includes(error.status) || (error.status === 503 && error.retryAfter === "1")
        : error instanceof TypeError || ((error instanceof DOMException || error instanceof Error) && error.name === "AbortError");
      if (!deliveryKey || !temporary) throw error;
      await new Promise(resolve => setTimeout(resolve, 1000));
      return send();
    }
  },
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

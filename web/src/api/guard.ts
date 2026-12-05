interface Window {
  start_min: number;
  end_min: number;
}
interface Effect {
  minutes: number;
  worse: number;
  interval: number[];
  units: Record<
    string,
    {
      expected_added_patient_minutes: number;
      probability_worse: number;
      probability_above_limit: number;
      requires_review: boolean;
    }
  >;
}
export interface Option {
  id: number;
  moves: (Window & { source: string; target: string; fte: number })[];
  cleaning: (Window & { unit_id: string }) | null;
  dispatch: string | null;
  offers: { resource: string; id: string; accept_at: string; slot_at: string }[];
  estimate: number;
  base: Effect;
  engine: Effect;
}
export interface Comparison {
  forecast_id: string;
  mode: "live" | "replay";
  comparison_only: true;
  hospital: string;
  hours: number;
  observed_at: string;
  decision_at: string;
  issued_at: string;
  samples: number;
  engine: number;
  engine_status: string;
  original_minutes: number;
  restricted: boolean;
  followable?: boolean;
  previous?: { id: string; at: string }[];
  tested?: number;
  units: { id: string; waiting: number; limit: number; probability: number }[];
  signal: {
    level: "missing" | "watch" | "repeat" | "inside";
    readings: {
      unit: string;
      at: string;
      target: string;
      low: number;
      high: number;
      actual: number;
      direction: number;
    }[];
  };
  options: Option[];
}
export type ComparisonResponse = Comparison | { unchanged: true; forecast_id: string };

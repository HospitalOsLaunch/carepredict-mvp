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
      // Archives issued before H4-18 only carry empirical frequencies.
      risk?: {
        samples: number;
        exceedances: number;
        upper_probability_bound: number;
        qualification: "structural_zero" | "within_bound" | "insufficient_evidence" | "observed_above_limit";
        mean_above_limit: boolean;
      };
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
  // Missing on earlier archives; absence never implies whole-policy qualification.
  qualification_scope?: {
    comparison: "single_bulletin";
    policy: "not_qualified";
  };
  risk_unavailable?: "reused_verification_seed";
  risk_scope?: {
    method: "clopper_pearson_bonferroni";
    confidence_level: number;
    scope: "single_bulletin";
    comparisons: number;
  };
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

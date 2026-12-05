import type { Comparison, Option } from "../api/guard";

export const riskLabels = {
  reference: "Maintien de référence",
  exceeded: "Limite dépassée en simulation",
  uncertain: "Précision insuffisante",
  unknown: "Borne indisponible",
  within: "Borne et moyenne dans les limites",
};

export type RiskState = keyof typeof riskLabels;

// The family and the qualification come from the complete bulletin. Neither a
// display filter nor changing the chart's reference may shrink that family.
export function localRisk(data: Comparison, plan: Option) {
  const scope = data.risk_scope;
  const tested = data.tested ?? data.options.length;
  const family = (tested - 1) * data.units.length * (data.engine === 0 ? 1 : 2);
  const scoped =
    !data.risk_unavailable &&
    scope?.method === "clopper_pearson_bonferroni" &&
    scope.scope === "single_bulletin" &&
    scope.confidence_level > 0 &&
    scope.confidence_level < 1 &&
    Number.isSafeInteger(tested) && tested >= data.options.length &&
    scope.comparisons === family &&
    scope.comparisons > 0;

  const units = data.units.map((unit) => {
    const effect = plan.base.units[unit.id]!;
    const risk = effect.risk;
    const meanHigh = effect.expected_added_patient_minutes > unit.limit || !!risk?.mean_above_limit;
    const frequencyHigh = effect.probability_above_limit > unit.probability;
    // Missing or inconsistent evidence cannot clear a local limit.
    const bound =
      scoped &&
      risk &&
      Number.isSafeInteger(risk.samples) && risk.samples > 0 && risk.samples === data.samples &&
      Number.isInteger(risk.exceedances) &&
      risk.exceedances >= 0 && risk.exceedances <= risk.samples &&
      risk.exceedances / risk.samples === effect.probability_above_limit &&
      Number.isFinite(effect.expected_added_patient_minutes) &&
      Number.isFinite(risk.upper_probability_bound) &&
      risk.upper_probability_bound > 0 &&
      (risk.exceedances === risk.samples || risk.upper_probability_bound > effect.probability_above_limit) &&
      risk.upper_probability_bound <= 1 &&
      (risk.exceedances < risk.samples || risk.upper_probability_bound === 1) &&
      risk.qualification !== "structural_zero"
        ? risk
        : undefined;
    const within =
      bound?.qualification === "within_bound" &&
      unit.probability > 0 &&
      bound.upper_probability_bound <= unit.probability;
    return { unit, effect, meanHigh, frequencyHigh, bound, within };
  });

  let state: RiskState;
  if (plan.id === 0) state = "reference";
  else if (units.some((u) => u.meanHigh || u.frequencyHigh || u.effect.requires_review)) state = "exceeded";
  else if (!units.length || units.some((u) => !u.bound)) state = "unknown";
  else if (units.every((u) => u.within)) state = "within";
  else state = "uncertain";
  return { state, units };
}

import origin from "./latent-origin.json";
import operations from "./latent-operations.json";
import cleaningCensus from "./latent-bed-turnover.json";

const at = (minutes: number) => new Date(Date.parse(origin.at) + minutes * 60_000).toISOString();

// A separate fictitious census with an active cleaning whose finish is unknown.
export function delayExample(cleaning: boolean, elapsed: number, decision: string) {
  const stay_id = operations.stays[1]!.id;
  const resources = ["transport", "smr", ...(cleaning ? ["cleaning"] : [])];
  const history = resources.flatMap(resource =>
    [32, 48, 61, 76, 89, 96, 110, 125, 145, 166, 190, 230].map((minutes, i) => {
      const start = -1440 * (i + 1);
      const duration = resource === "cleaning" ? minutes / 3 : resource === "smr" ? minutes * 1.5 : minutes;
      return {
        hospital_id: origin.hospital_id, resource, operation_id: `example-${i}`,
        started_at: at(start), observed_until: at(start + duration), available_at: at(start + duration + 10),
        status: i === 6 || i === 10 ? "right_censored" : "completed",
      };
    }));
  const legs = ["transport", "smr"];
  const pending = {requested_at: at(-elapsed), earliest_at: at(90)};
  return {
    learning: { history },
    booking: {
      stay_id, ready_at: origin.at, available_at: decision, handoff_median_minutes: 15,
      transport_at: pending, smr_at: pending,
      offers: legs.map(resource => ({
        id: `early-${resource}`, resource, available_at: decision, accept_at: at(45), slot_at: at(60),
      })),
    },
    turnover: cleaning ? {...cleaningCensus, jobs: cleaningCensus.jobs.map(job =>
      job.started_at ? {...job, bed_id: "U2-demo", expected_ready_at: null} : job)} : null,
  };
}

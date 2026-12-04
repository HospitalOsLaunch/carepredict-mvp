import origin from "./latent-origin.json";
import operations from "./latent-operations.json";

// Keep these stays distinct from the dedicated and residual-delay examples.
export function sharedExample(decision: string, teams: number, beds: number) {
  const at = (m: number) => new Date(Date.parse(decision) + 60000 * m).toISOString();
  const transport = Array.from({length: teams}, (_, i) => `T${i+1}`);
  const smr = Array.from({length: beds}, (_, i) => `SMR${i+1}`);
  const stays = ["U0-S2", "U1-S0", "U2-S0"].map(id => operations.stays.find(s => s.id === id)!);
  return {
    inventory: {
      hospital_id: origin.hospital_id, available_at: decision,
      compare_priorities: stays.map(s => s.unit_id),
      assets: [
        ...transport.map(id => ({id, kind:"transport", blocks:[
          {start_at:decision, end_at:at(60), reason:"confirmed"},
        ]})),
        ...smr.map(id => ({id, kind:"smr", blocks:[]})),
      ],
    },
    bookings: stays.map(s => ({
      stay_id:s.id, ready_at:origin.at, available_at:decision, handoff_median_minutes:10,
      transport_at:{earliest_at:decision, compatible:transport, hold_minutes:60},
      smr_at:{earliest_at:decision, compatible:smr, hold_minutes:1440},
    })),
  };
}

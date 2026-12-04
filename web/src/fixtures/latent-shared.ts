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

// Synthetic periods of actual use, independent of the waiting-time history.
export function resourceExample(decision: string, teams: number, beds: number, demand: number, age: number) {
  const pool = sharedExample(decision, teams, beds);
  const at = (m: number) => new Date(Date.parse(decision) + 60000 * m).toISOString();
  const hospital_id = origin.hospital_id;
  const service_history = ["transport", "smr"].flatMap(resource =>
    [20, 26, 33, 40, 45, 52, 61, 68, 80, 88, 105, 130].map((minutes, i) => {
      const end = -1440 * (i + 2);
      return {
        hospital_id, resource, operation_id: `use-${i}`,
        started_at: at(end - minutes * (resource === "smr" ? 24 : 1)),
        observed_until: at(end), available_at: at(end + 15),
        status: [7, 10].includes(i) ? "right_censored" : "completed",
      };
    }));
  const assets = pool.inventory.assets.map(a => a.id === "T1" ? {...a, blocks:[]} : a);
  const ids = (kind:string) => assets.filter(a => a.kind === kind).map(a => a.id);
  const streams = demand === 0 ? [] : ["transport-seul","transport-et-smr"].map((id,index) => ({
    id, transport:ids("transport"), smr:index ? ids("smr") : [],
    suspensions:demand===3 ? [{start_at:decision,end_at:at(1440),available_at:decision}] : [],
    history:Array.from({length:14}, (_,i) => ({
      hospital_id, day_utc:at(-1440*(i+2)).slice(0,10), available_at:at(-1440*(i+1)),
      counts:Array.from({length:24}, (_,h) => {
        if (h < 7 || h >= 18) return 0;
        const period = index ? 10 : 4;
        return (i+h)%period < (demand===3 ? 1 : demand) ? 1 : 0;
      }),
    })),
  }));
  return {
    inventory:{...pool.inventory, assets},
    bookings:pool.bookings.map(b => ({...b,
      transport_at:{...b.transport_at, hold_minutes:"learned"},
      smr_at:{...b.smr_at, hold_minutes:"learned"},
    })),
    learning:{observed_at:decision, service_history, streams, active:[
      {asset_id:"T1",started_at:at(-age)}, {asset_id:"SMR1",started_at:at(-720)},
    ]},
  };
}

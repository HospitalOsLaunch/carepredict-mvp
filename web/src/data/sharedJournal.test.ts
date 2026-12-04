import { act, renderHook, waitFor } from "@testing-library/react";
import { afterSave, journal, useJournal, useSharedJournal, type DecisionRecord } from "./journal";

const record: DecisionRecord = {
  id: "p", planId: "plan", unitId: "u", unitName: "Unit", situation: "test",
  proposedAt: "2026-10-24T06:30:00Z", stateAt: "2026-10-24T06:30:00Z",
  expiresAt: "2026-10-24T06:35:00Z", action: null, title: "Test", short: "Test",
  rank: 0, deltaRatio: null, horizonEnd: "09:30", why: [],
  events: [{ type: "abstained", at: "2026-10-24T06:30:00Z", by: null }],
};

afterEach(() => { vi.unstubAllGlobals(); });

it.each([200, 409])("only presents an acknowledged write as saved (%i)", async status => {
  const hospital = "site-" + status;
  let finish!: (r: Response) => void;
  const pending = new Promise<Response>(resolve => { finish = resolve; });
  const request = vi.fn().mockResolvedValueOnce(Response.json({ hospital, revision: 0, records: [] }))
    .mockReturnValueOnce(pending);
  vi.stubGlobal("fetch", request);
  const { result } = renderHook(() => ({ state: useSharedJournal(hospital), ...useJournal() }));
  await waitFor(() => expect(result.current.state).toBe("ready"));
  const confirmed = vi.fn();
  act(() => { journal.register(record); afterSave(confirmed); });
  await waitFor(() => expect(request).toHaveBeenCalledTimes(2));
  expect(result.current.records).toEqual([]);
  expect(confirmed).not.toHaveBeenCalled();
  expect(journal.saving).toBe(true);
  const ignored = vi.fn();
  act(() => {
    journal.act(record.id, "note", record.proposedAt, { note: "ignored while saving" });
    afterSave(ignored);
  });
  expect(JSON.parse(request.mock.calls[1]![1].body)).toMatchObject({ hospital, revision: 0, put: [record] });
  finish(Response.json({ hospital, revision: 1, records: [record] }, { status }));
  await waitFor(() => expect(result.current.state).toBe(status === 200 ? "ready" : "failed"));
  expect(ignored).not.toHaveBeenCalled();
  expect(journal.saving).toBe(false);
  expect(confirmed).toHaveBeenCalledTimes(status === 200 ? 1 : 0);
  expect(result.current.records).toEqual(status === 200 ? [record] : []);
  expect(localStorage.getItem("hospitalos.journal.v2.api-live")).toBeNull();
});

it("uses the site identity and prevents a reader from staging or acknowledging a decision", async () => {
  const hospital = "reader-site";
  const person = {id:"site:user", name:"Alice", role:"Lecture seule"};
  const request = vi.fn().mockResolvedValue(Response.json({hospital, revision:0, records:[], person, canDecide:false}));
  vi.stubGlobal("fetch", request);
  const {result} = renderHook(() => ({state:useSharedJournal(hospital), ...useJournal()}));
  await waitFor(() => expect(result.current.state).toBe("ready"));
  const confirmed = vi.fn();
  act(() => {
    journal.setMe({name:"Local",role:"Opérateur"});
    journal.register(record);
    afterSave(confirmed);
  });
  expect(result.current.me).toEqual(person);
  expect(journal.readOnly).toBe(true);
  expect(confirmed).not.toHaveBeenCalled();
  expect(request).toHaveBeenCalledTimes(1);
});

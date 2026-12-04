import { api } from "./client";

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

it.each([new TypeError("offline"), new DOMException("timeout", "AbortError"), 502, 504, 503])(
  "retries a transient H4 failure once with the frozen packet and a fresh clock (%s)", async failure => {
    vi.useFakeTimers();
    const fetch = vi.fn();
    vi.stubGlobal("fetch", fetch);
    if (typeof failure === "number") {
      fetch.mockResolvedValueOnce(new Response(null, {status: failure, headers: {"Retry-After":"1"}}));
    } else fetch.mockRejectedValueOnce(failure);
    fetch.mockResolvedValueOnce(Response.json({forecast_id:"same"}, {
      headers: {"X-HospitalOS-Received-At":"new-time"},
    }));
    const packet = {unit:"A"};
    const clock = vi.fn();
    const started = Date.now();
    const pending = api.latentScenarios(packet, "stable", clock);
    packet.unit = "B";
    await vi.advanceTimersByTimeAsync(1000);
    expect((await pending).forecast_id).toBe("same");
    expect(fetch).toHaveBeenCalledTimes(2);
    for (const [, init] of fetch.mock.calls) {
      expect(init.body).toBe('{"unit":"A"}');
      expect(init.headers.get("Idempotency-Key")).toBe("stable");
    }
    expect(clock).toHaveBeenCalledWith("new-time", expect.objectContaining({wallStarted:started+1000}));
  },
);

it.each([[409,"key"],[422,"key"],[503,"key"],[504,undefined]] as const)(
  "does not retry permanent errors or unkeyed requests (%s)", async (status, key) => {
    const fetch = vi.fn().mockResolvedValue(Response.json({detail:"stop"}, {status}));
    vi.stubGlobal("fetch", fetch);
    await expect(api.latentScenarios({}, key)).rejects.toMatchObject({status});
    expect(fetch).toHaveBeenCalledTimes(1);
  },
);

it("stops after the second network failure", async () => {
  vi.useFakeTimers();
  const fetch = vi.fn().mockRejectedValue(new TypeError("offline"));
  vi.stubGlobal("fetch", fetch);
  const rejected = expect(api.latentScenarios({}, "stable")).rejects.toThrow("offline");
  await vi.advanceTimersByTimeAsync(2000);
  await rejected;
  expect(fetch).toHaveBeenCalledTimes(2);
});

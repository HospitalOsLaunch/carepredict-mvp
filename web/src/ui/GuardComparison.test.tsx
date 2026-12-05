import { act, fireEvent, render, screen, within } from "@testing-library/react";
import { api } from "../api/client";
import type { Comparison } from "../api/guard";
import points from "../data/guard-example.json";
import { GuardComparison } from "./GuardComparison";

afterEach(() => {
  vi.restoreAllMocks();
  vi.useRealTimers();
});

function point(n: number): Comparison {
  return { ...(points[n] as Comparison), mode: "live", forecast_id: "issue-" + n, followable: true };
}

test("offline comparison shows displaced waiting, filters for a ward and resets on a new census", async () => {
  const request = vi.spyOn(api, "guardComparison");
  render(<GuardComparison />);
  await screen.findByText("Écart à surveiller");
  expect(screen.getByText("179 min")).toBeTruthy();
  expect(screen.getByText("+33 min")).toBeTruthy();
  fireEvent.change(screen.getByLabelText(/Éviter une hausse/), { target: { value: "U1" } });
  expect(screen.queryByText("179 min")).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "09:00" }));
  expect(screen.getByText("Pas encore de prévision comparable")).toBeTruthy();
  expect((screen.getByLabelText(/Éviter une hausse/) as HTMLSelectElement).value).toBe("");
  fireEvent.click(screen.getByRole("button", { name: "Combinés" }));
  expect(screen.getByRole("heading", { name: "Actions combinées" })).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "Voir ce plan" }));
  expect(screen.getByText("de variation", { exact: false })).toBeTruthy();
  expect(request).not.toHaveBeenCalled();
});

test("follow is opt-in, skips unchanged issues and keeps the last result visibly stale on failure", async () => {
  const request = vi
    .spyOn(api, "guardComparison")
    .mockResolvedValueOnce(point(0))
    .mockResolvedValueOnce(point(1))
    .mockResolvedValueOnce({ unchanged: true, forecast_id: "issue-1" })
    .mockRejectedValueOnce(new Error("offline"));
  render(<GuardComparison id="issue-0" />);
  const follow = await screen.findByRole("checkbox");
  expect(request).toHaveBeenCalledTimes(1);
  vi.useFakeTimers();
  await act(async () => {
    fireEvent.click(follow);
  });
  expect(screen.getByText("Relevé de 09:30")).toBeTruthy();
  expect(screen.queryByText("Médecine")).toBeNull();
  await act(async () => {
    await vi.advanceTimersByTimeAsync(60000);
  });
  expect(request).toHaveBeenLastCalledWith("issue-0", true, "issue-1");
  await act(async () => {
    await vi.advanceTimersByTimeAsync(60000);
  });
  expect(screen.getByRole("alert").textContent).toContain("Dernier calcul conservé");
  expect(screen.getByText("Relevé de 09:30")).toBeTruthy();
});

test("never substitutes demo results on archive failure or shows a late response after navigation", async () => {
  let resolve!: (p: Comparison) => void;
  vi.spyOn(api, "guardComparison")
    .mockReturnValueOnce(
      new Promise((r) => {
        resolve = r;
      }),
    )
    .mockRejectedValueOnce(new Error("missing"));
  const view = render(<GuardComparison key="a" id="issue-0" />);
  view.rerender(<GuardComparison key="b" id="issue-1" />);
  await screen.findByRole("alert");
  await act(async () => resolve(point(0)));
  expect(screen.queryByText("Plans simulés")).toBeNull();
});

test("switching comparator changes paired effects and keeps the local review against maintenance", async () => {
  const data = point(4);
  const top = data.options[0]!;
  data.engine = top.id;
  data.options = data.options.map((p) =>
    p === top ? { ...p, engine: data.options.find((o) => o.id === 0)!.base } : p,
  );
  vi.spyOn(api, "guardComparison").mockResolvedValue(data);
  render(<GuardComparison id="issue-4" />);
  const panel = await screen.findByRole("region", { name: "Effets du plan" });
  fireEvent.change(within(panel).getByLabelText(/Comparer au/), { target: { value: "engine" } });
  expect(within(panel).getByText(/de variation/)).toBeTruthy();
  expect(within(panel).getByText("Seuil local à vérifier")).toBeTruthy();
});

test("the site entry links a dated bulletin separately from the fictitious shift", async () => {
  const { GuardEntry } = await import("./GuardComparison");
  vi.spyOn(api, "recentGuards").mockResolvedValue([
    { forecast_id: "archive", observed_at: point(0).observed_at, horizon_hours: 4, unit_ids: ["A", "B"] },
  ]);
  render(<GuardEntry />);
  expect((await screen.findByRole("link", { name: /A · B/ })).getAttribute("href")).toBe(
    "#/garde/comparer/archive",
  );
  expect(screen.getByRole("link", { name: /garde fictive/ }).getAttribute("href")).toBe("#/garde/comparer");
});

test("the original time link pins the earlier issue even when the URL has not changed", async () => {
  const next = { ...point(1), previous: [{ id: "issue-0", at: point(0).observed_at }] };
  vi.spyOn(api, "guardComparison")
    .mockResolvedValueOnce(point(0))
    .mockResolvedValueOnce(next)
    .mockResolvedValueOnce(point(0));
  render(<GuardComparison id="issue-0" />);
  fireEvent.click(await screen.findByRole("checkbox"));
  await screen.findByText("Relevé de 09:30");
  fireEvent.click(screen.getByRole("link", { name: "09:00" }));
  await screen.findByText("Relevé de 09:00");
  expect((screen.getByRole("checkbox") as HTMLInputElement).checked).toBe(false);
});

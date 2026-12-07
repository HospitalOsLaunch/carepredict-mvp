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

test.each(["current", "legacy"] as const)(
  "whole-policy qualification remains unavailable for a %s bulletin",
  async (version) => {
    const data = structuredClone(point(0));
    if (version === "current") {
      data.qualification_scope = { comparison: "single_bulletin", policy: "not_qualified" };
    } else {
      delete data.qualification_scope;
    }
    vi.spyOn(api, "guardComparison").mockResolvedValue(data);
    render(<GuardComparison id="issue-0" />);
    const scope = await screen.findByRole("region", { name: "Portée de la comparaison" });
    expect(within(scope).getByText("Comparaison à cet instant")).toBeTruthy();
    expect(within(scope).getByText("La politique suivie sur toute la garde reste à qualifier.")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Voir ce plan" }));
    expect(within(scope).getByText("La politique suivie sur toute la garde reste à qualifier.")).toBeTruthy();
  },
);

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
  const data = structuredClone(point(4));
  const top = data.options[0]!;
  data.engine = top.id;
  // A separate engine reference doubles the family before either tab is opened.
  data.risk_scope!.comparisons *= 2;
  const upper = 1 - (0.05 / data.risk_scope!.comparisons) ** (1 / data.samples);
  top.base.units.U0!.risk!.upper_probability_bound = upper;
  data.options = data.options.map((p) =>
    p === top ? { ...p, engine: data.options.find((o) => o.id === 0)!.base } : p,
  );
  vi.spyOn(api, "guardComparison").mockResolvedValue(data);
  render(<GuardComparison id="issue-4" />);
  const panel = await screen.findByRole("region", { name: "Effets du plan" });
  fireEvent.change(within(panel).getByLabelText(/Comparer au/), { target: { value: "engine" } });
  expect(within(panel).getByText(/de variation/)).toBeTruthy();
  expect(within(panel).getByRole("status").textContent).toContain(
    "Limite dépassée en simulation · face au maintien",
  );
  expect(within(panel).getByText(/234 comparaisons/)).toBeTruthy();
  expect(within(panel).getByText("23,21 %")).toBeTruthy();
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

test("the complete bulletin determines the bound even when the displayed plans are filtered", async () => {
  render(<GuardComparison />);
  const panel = await screen.findByRole("region", { name: "Effets du plan" });
  const filter = screen.getByLabelText("Risque par rapport au maintien") as HTMLSelectElement;
  const withinLimits = filter.querySelector<HTMLOptionElement>('option[value="within"]')!;
  expect(withinLimits.disabled).toBe(true);
  expect(within(panel).getByText("21,53 %")).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "Combinés" }));
  fireEvent.change(filter, { target: { value: "exceeded" } });
  expect(within(panel).getByText(/117 comparaisons/)).toBeTruthy();
  expect(within(panel).getByText("21,53 %")).toBeTruthy();
  expect(within(panel).getAllByText(/Moyenne au-dessus de la limite/)).toHaveLength(2);
  fireEvent.change(screen.getByLabelText(/Éviter une hausse/), { target: { value: "U0" } });
  expect(filter.value).toBe("exceeded");
  expect(screen.getByRole("button", { name: "Combinés" }).getAttribute("aria-pressed")).toBe("true");
  fireEvent.click(screen.getByRole("button", { name: "Voir ce plan" }));
  expect(within(panel).getByText(/Le maintien est comparé à lui-même/)).toBeTruthy();
  expect(within(panel).queryByText(/117 comparaisons/)).toBeNull();
  fireEvent.change(filter, { target: { value: "exceeded" } });
  fireEvent.click(screen.getByRole("button", { name: "09:00" }));
  expect(filter.isConnected).toBe(false);
  expect((screen.getByLabelText("Risque par rapport au maintien") as HTMLSelectElement).value).toBe("");
});

// Keep a single alternative beside the reference and vary only its local evidence.
function noExcess(): Comparison {
  const data = structuredClone(point(4));
  const first = data.options[0]!;
  data.options = [first, data.options.find((p) => p.id === 0)!];
  for (const unit of data.units) {
    first.base.units[unit.id] = structuredClone(first.base.units.U0!);
  }
  return data;
}

test("zero exceedances and zero tolerance are uncertain, distinct from structural identity", async () => {
  vi.spyOn(api, "guardComparison").mockResolvedValue(noExcess());
  render(<GuardComparison id="issue-4" />);
  const panel = await screen.findByRole("region", { name: "Effets du plan" });
  fireEvent.change(screen.getByLabelText("Risque par rapport au maintien"), {
    target: { value: "uncertain" },
  });
  expect(within(panel).getByRole("status").textContent).toBe("Précision insuffisante");
  expect(within(panel).getAllByText(/0 sur 32/)).toHaveLength(3);
  expect(within(panel).getByText(/ne peut pas établir un risque nul/)).toBeTruthy();
  expect(screen.getByText("1 sur 2")).toBeTruthy();
});

test.each(["within", "mean", "missing", "legacy", "reused", "nullBound", "zeroBound", "family"] as const)(
  "the local filter keeps the mean separate and requires complete evidence (%s)",
  async (kind) => {
    const data = noExcess();
    const first = data.options[0]!;
    for (const unit of data.units) {
      const effect = first.base.units[unit.id]!;
      unit.probability = effect.risk!.upper_probability_bound; // Equality is permitted.
      effect.risk!.qualification = "within_bound";
      if (kind === "legacy") delete effect.risk;
    }
    if (kind === "mean") {
      const effect = first.base.units.U1!;
      effect.expected_added_patient_minutes = 1;
      effect.requires_review = true;
      effect.risk!.mean_above_limit = true;
    }
    if (kind === "nullBound") Object.assign(first.base.units.U1!.risk!, { upper_probability_bound: null });
    if (kind === "zeroBound") first.base.units.U1!.risk!.upper_probability_bound = 0;
    if (kind === "family") data.risk_scope!.comparisons = data.units.length;
    if (kind === "missing") delete first.base.units.U1!.risk;
    if (kind === "legacy") delete data.risk_scope;
    if (kind === "reused") data.risk_unavailable = "reused_verification_seed";
    vi.spyOn(api, "guardComparison").mockResolvedValue(data);
    render(<GuardComparison id="issue-4" />);
    const panel = await screen.findByRole("region", { name: "Effets du plan" });
    const filter = screen.getByLabelText("Risque par rapport au maintien") as HTMLSelectElement;
    expect(filter.querySelector<HTMLOptionElement>('option[value="within"]')!.disabled).toBe(kind !== "within");
    const state = kind === "within" ? "within" : kind === "mean" ? "exceeded" : "unknown";
    fireEvent.change(filter, { target: { value: state } });
    expect(screen.getByText("1 sur 2")).toBeTruthy();
    if (kind === "mean") expect(within(panel).getByText(/Moyenne au-dessus/)).toBeTruthy();
    if (kind === "legacy" || kind === "reused") {
      expect(within(panel).getByText(/Borne indisponible pour ce bulletin/)).toBeTruthy();
      expect(within(panel).queryByText("21,53 %")).toBeNull();
    }
    if (kind === "reused") expect(within(panel).getByText(/mêmes tirages/)).toBeTruthy();
  },
);

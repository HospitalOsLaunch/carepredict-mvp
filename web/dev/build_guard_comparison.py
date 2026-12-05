"""Regenerate the interactive example from synthetic development observations only."""

import json
from pathlib import Path
from typing import Any

from hospitalos.latent_world.guard_comparison import compare
from hospitalos.latent_world.scenarios import explore, heads
from scripts.latent_bed_turnover_benchmark import graph
from scripts.selection_data import TRAIN, observed, origin, probe


def example(site: int) -> list[dict[str, Any]]:
    if site not in TRAIN:
        raise ValueError("Development sites only")
    path = observed(site, 0)
    model, weights = graph(), heads()
    history: list[dict[str, Any]] = []
    points = []
    for tick in range(5):
        request = probe(site, tick, path[:tick]) if tick else origin(site, 0)
        request = request.model_copy(update={"generate_plans": True})
        result = explore(request, model, 0, weights)
        result.update(
            mode="replay",
            forecast_id=f"demo-{tick}",
            hospital_id=request.origin.hospital_id,
            issued_at=request.origin.at.isoformat(),
        )
        point = compare(request, result, model, weights, history)
        history.append(result)
        # Keep a small, varied offline sample. The API returns the whole menu.
        keep = {0, point["engine"]}
        categories: dict[tuple[bool, ...], int] = {}
        for row in point["options"]:
            kind = tuple(bool(row[k]) for k in ("moves", "cleaning", "dispatch", "offers"))
            if categories.get(kind, 0) < 2:
                keep.add(row["id"])
                categories[kind] = categories.get(kind, 0) + 1
        point["tested"] = len(point["options"])
        point["options"] = [row for row in point["options"] if row["id"] in keep]
        points.append(point)
    return points


if __name__ == "__main__":
    dest = Path(__file__).resolve().parents[1] / "src/data/guard-example.json"
    dest.write_text(json.dumps(example(13100), ensure_ascii=False, separators=(",", ":")) + "\n")

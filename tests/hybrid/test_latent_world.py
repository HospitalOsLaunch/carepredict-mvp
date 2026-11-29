from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
import torch
from fastapi.testclient import TestClient
from pydantic import ValidationError

from hospitalos.latent_world import learning
from hospitalos.latent_world.contract import Commitment, ForecastRequest, Move, Origin, tensors
from hospitalos.latent_world.learning import OnlineWorld, Realization, decode_blob, load_net
from scripts.latent_ward_stream import START, simulate_site
from services.api.hybrid_app import create_app

CHECKPOINT = Path(learning.__file__).with_name("synthetic_initial.pt")


def observed() -> tuple[ForecastRequest, tuple[dict[str, tuple[float, float, float]], ...]]:
    b = simulate_site(301, 1, stream=988)
    o = b.origin(0, 301, START)
    y = b.target[0] * b.beds[0, None, :, None] * [1, 1, 30]
    rows = tuple({w.id: tuple(row[n]) for n, w in enumerate(o.wards)} for row in y)
    return ForecastRequest(origin=o, action=b.moves(0, b.action)), rows


def test_dose_time_dependent_hidden_state_and_permutation() -> None:
    req, _ = observed()
    model = load_net(decode_blob(CHECKPOINT.read_bytes())["weights"])
    edge = req.origin.edges[0]
    base = ForecastRequest(origin=req.origin)
    move = Move(source=edge.source, target=edge.target, start_min=17.5, end_min=74.8, fte=0.37)
    with_move = ForecastRequest(origin=req.origin, action=(move,))
    x, ends = tensors(with_move)
    beds = torch.tensor([w.beds for w in req.origin.wards])
    assert abs((x[4] * beds / 4).sum(-1)).max() < 1e-6
    assert torch.allclose(
        (x[4].abs() * beds / 4 * x[5][:, :, None]).sum(),
        torch.tensor(2 * 0.37 * (74.8 - 17.5) / 60),
        atol=1e-6,
    )
    with torch.no_grad():
        result = model(*x, ends)
        perm = tuple(reversed(req.origin.wards))
        permuted = with_move.model_copy(
            update={"origin": req.origin.model_copy(update={"wards": perm})}
        )
        xp, ends_p = tensors(permuted)
        assert torch.allclose(model(*xp, ends_p).flip(2), result, atol=2e-6)
        b, bb = tensors(base)
        assert float((result - model(*b, bb)).abs().max()) > 1e-4
        h = b[0].clone()
        h[:, :-1, :, 2] += 0.8
        assert not torch.allclose(model.encode(h, b[1]), model.encode(b[0], b[1]))
        # A confirmed and a new allocation with identical physical dose have identical effects.
        c = Commitment(**move.model_dump(), commitment_id="c", available_at=req.origin.at)
        inherited = ForecastRequest(
            origin=req.origin.model_copy(update={"commitments": req.origin.commitments + (c,)})
        )
        xi, ei = tensors(inherited)
        assert torch.allclose(result, model(*xi, ei), atol=1e-6)
        # Response is conditional on the exposure and continuous for nearby amplitudes.
        near = with_move.model_copy(update={"action": (move.model_copy(update={"fte": 0.37001}),)})
        xn, en = tensors(near)
        assert float((result - model(*xn, en)).abs().max()) < 1e-4


def test_availability_and_feasible_control() -> None:
    req, _ = observed()
    data = req.origin.model_dump()
    data["history"][-1]["available_at"] = START + timedelta(seconds=1)
    with pytest.raises(ValidationError):
        Origin.model_validate(data)
    m = req.action[0]
    with pytest.raises(ValidationError):
        ForecastRequest(origin=req.origin, action=(m.model_copy(update={"fte": 1.0}),) * 8)


def test_factual_delayed_learning_replay_isolation_and_restart(tmp_path: Path) -> None:
    req, targets = observed()
    at = START
    db = tmp_path / "model.db"
    app = create_app(clock=lambda: at, latent_database=db)
    with TestClient(app) as client:

        def forecast(r: ForecastRequest) -> dict[str, Any]:
            answer = client.post("/hybrid/latent/forecast", json=r.model_dump(mode="json"))
            assert answer.status_code == 200, answer.text
            parsed: dict[str, Any] = answer.json()
            return parsed

        def submit(r: Realization) -> int:
            return int(
                client.post("/hybrid/latent/outcome", json=r.model_dump(mode="json")).status_code
            )

        first = forecast(req)
        alternate = ForecastRequest(origin=req.origin)
        alternative = forecast(alternate)
        end = at + timedelta(hours=4)
        label = Realization(
            forecast_id=first["forecast_id"], executed=req, trajectory=targets, available_at=end
        )
        assert submit(label) == 422
        at = end
        different = ForecastRequest(
            origin=req.origin.model_copy(update={"hospital_id": "elsewhere"})
        )
        assert submit(label.model_copy(update={"executed": different})) == 422
        # The mobile did not perform the prescribed loan. Learn from delivered exposure.
        label = label.model_copy(update={"executed": alternate})
        with ThreadPoolExecutor(2) as pool:
            assert list(pool.map(submit, [label, label])) == [200, 200]
        assert (
            submit(
                label.model_copy(
                    update={"forecast_id": alternative["forecast_id"], "executed": alternate}
                )
            )
            == 422
        )
        assert forecast(req) == first
    store = OnlineWorld(db, CHECKPOINT)
    fresh = simulate_site(301, 1, stream=989)
    next_req = ForecastRequest(origin=fresh.origin(0, 301, at))
    assert store.forecast(next_req, at)["model_version"] == 1
    elsewhere = ForecastRequest(origin=fresh.origin(0, 999, at))
    assert store.forecast(elsewhere, at)["model_version"] == 0
    late = ForecastRequest(origin=fresh.origin(0, 990, at))
    delayed = store.forecast(late, at + timedelta(hours=1))
    with pytest.raises(ValueError, match="before its first target"):
        store.update(
            Realization(
                forecast_id=delayed["forecast_id"],
                executed=late,
                trajectory=targets,
                available_at=at + timedelta(hours=4),
            ),
            at + timedelta(hours=4),
        )

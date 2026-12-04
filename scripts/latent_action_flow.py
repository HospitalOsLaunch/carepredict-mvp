"""Fit a small physically constrained recurrent flow model to paired synthetic actions."""

from __future__ import annotations

from typing import Any

import numpy as np
import torch
from torch import Tensor
from torch.nn import functional as F

from hospitalos.latent_world.action_flow import WIDTH, ActionFlow
from hospitalos.latent_world.model import GraphWorld
from hospitalos.latent_world.scenarios import Array, available_staff, initial_state, latent_path
from scripts.latent_bed_turnover_data import realized, shifts


def training_data(graph: GraphWorld) -> tuple[Tensor, ...]:
    records: list[tuple[Array, ...]] = []
    for site in range(2400, 2416):
        for i, req in enumerate(shifts(site, training=True)):
            menu = {p.id: p for p in req.plans}
            cleaning = menu[f"clean-U{(site + i) % 2}"]
            other = (
                ("nurse" if i % 2 else "combined")
                if "nurse" in menu
                else f"clean-U{1 - (site + i) % 2}"
            )
            plans = [None, cleaning, menu[other]]
            beds = np.array([w.beds for w in req.origin.wards], dtype=float)
            stocks_scale = beds[:, None] * np.array([1.0, 1.0, 30.0])
            initial = initial_state(req) / stocks_scale
            graph_states = np.stack(
                [latent_path(graph, req, p.moves if p else ()) / stocks_scale for p in plans]
            )
            staff = np.stack([4 * available_staff(req, p.moves if p else ()) / beds for p in plans])
            for future in range(2):
                seed = 81_000_000 + site * 128 + i * 4 + future
                paths = np.stack([realized(req, p, seed) for p in plans])
                paths = paths / (beds[:, None] * np.array([1, 1, 30, 1, 1, 1, 1, 1]))
                records.append((paths, graph_states, staff, initial, beds))
    return tuple(
        torch.tensor(np.stack(column), dtype=torch.float32) for column in zip(*records, strict=True)
    )


def objective(
    net: ActionFlow, batch: tuple[Tensor, ...], baseline: tuple[Tensor, Tensor]
) -> Tensor:
    obs, graph, staff, initial, beds = batch
    a, w = baseline
    truth_q = obs[..., 0]
    truth_cost = 30 * (truth_q * beds[:, None, None, :]).sum((2, 3)) - 15 * (
        truth_q[:, :, -1] * beds[:, None, :]
    ).sum(2)
    teacher_loss = torch.zeros(())
    rollout: list[Tensor] = []
    for teacher in (True, False):
        q, occ, work = (s.expand_as(obs[:, :, 0, :, 0]) for s in initial[:, None].unbind(-1))
        state = torch.zeros((*q.shape, WIDTH))
        for h in range(obs.shape[2]):
            target = obs[:, :, h]
            arrivals, exits, blocked = target[..., 3], target[..., 5], target[..., 6]
            q = q + arrivals
            occ = (occ - exits).clamp_min(0)
            feasible = torch.minimum(q, (1 - occ - blocked).clamp_min(0))
            s = staff[:, :, h]
            public = torch.stack((q, occ, work, s, blocked, arrivals, exits), dim=-1)
            state, correction = net(torch.cat((public, graph[:, :, h]), dim=-1), state)
            logit = a[0] + a[1] * s + a[2] * work + correction[..., 0]
            admitted = target[..., 4] if teacher else feasible * logit.sigmoid()
            occ = occ + admitted
            q = q - admitted
            work = (
                w[0] / 30
                + w[1] * work
                + (w[2] * occ + w[3] * q + w[4] * admitted + w[5] * s / 4) / 30
                + correction[..., 1]
            ).clamp_min(0)
            if teacher:
                # Binomial log likelihood normalized per bed and one-step nursing loss.
                teacher_loss = (
                    teacher_loss + (feasible * F.softplus(logit) - admitted * logit).mean()
                )
                teacher_loss = teacher_loss + 4 * F.smooth_l1_loss(3 * work, 3 * target[..., 2])
                q, occ, work = target[..., 0], target[..., 1], target[..., 2]
            else:
                rollout.append(q)
    forecast = torch.stack(rollout, dim=2)
    predicted_cost = 30 * (forecast * beds[:, None, None, :]).sum((2, 3)) - 15 * (
        forecast[:, :, -1] * beds[:, None, :]
    ).sum(2)
    residual = predicted_cost - truth_cost
    paired = (residual[:, 1:] - residual[:, :1]) / 60
    return (
        teacher_loss / obs.shape[2]
        + F.smooth_l1_loss(paired, torch.zeros_like(paired))
        + 0.3 * F.smooth_l1_loss(forecast, truth_q)
    )


def fit_action_heads(
    graph: GraphWorld, fitted: dict[str, Any], *, extra: tuple[Tensor, ...] | None = None
) -> dict[str, Any]:
    data = training_data(graph)
    if extra is not None:
        data = tuple(torch.cat((a, b)) for a, b in zip(data, extra, strict=True))
    base = fitted["turnover_readouts"]["no_latent"]
    params = (
        torch.tensor(base["admit"], dtype=torch.float32),
        torch.tensor(base["work"], dtype=torch.float32),
    )
    outputs = {}
    with torch.random.fork_rng(devices=[]):
        for name in ("action_state", "action_observed"):
            torch.manual_seed(3211)
            net = ActionFlow()
            opt = torch.optim.AdamW(net.parameters(), lr=0.004, weight_decay=0.001)
            features = (
                data if name == "action_state" else (data[0], torch.zeros_like(data[1]), *data[2:])
            )
            for _ in range(180):
                ix = torch.randint(len(data[0]), (32,))
                opt.zero_grad()
                loss = objective(net, tuple(x[ix] for x in features), params)
                torch.autograd.backward(loss)
                torch.nn.utils.clip_grad_norm_(net.parameters(), 2.0)
                opt.step()
            if not all(torch.isfinite(p).all() for p in net.parameters()):
                raise ValueError("Non-finite paired action-flow fit")
            outputs[name] = {k: v.detach().tolist() for k, v in net.state_dict().items()}
    return outputs

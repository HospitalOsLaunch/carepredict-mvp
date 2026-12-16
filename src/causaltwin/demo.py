"""Synthetic enterprise datasets with a known causal truth.

The demos test the chain where the answer is known. No real data are involved.

- `retail`: stores x days (panel).
  - Levers: promotion (binary) and price.
  - Demand has a memory (lag 1).
  - The temperature comes from an external weather file joined on (date, region).
  - Managers run promotions when they expect a local surge, a shock that is not observed
    (declared latent). The observational promotion effect is therefore biased upward.
  - A randomized promotion test in some stores identifies the true effect, +8.
- `retail_ops`: the retail data operated through simulated systems (ERP, CRM, stock,
  ledger) sharing the twin's state; see `retail_ops`.
- `retail_gov`: `retail_ops` under governance: a store manager's role with limits, and
  approvals by two non-player actors; see `retail_gov`.
- `retail_team`: `retail_gov` run by two agents with their own objectives and partial
  views; see `retail_team`.
- `retail_checks`: `retail_gov` graded by invariants and milestones; see `retail_checks`.
- `churn`: SaaS accounts, one row per account (cross-section).
  - Customer success offers a discount to low-usage accounts, which churn more. The raw
    association between discount and churn is positive, while the causal effect is
    negative (log-odds −0.9).
  - Usage is observed, so adjustment identifies the effect.
  - A contact e-mail column checks that direct identifiers are dropped.
"""

from __future__ import annotations

import csv
import datetime as dt
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import numpy as np

RETAIL_TRUTH = {
    "promo": 8.0,
    "price": -2.5,
    "demand_lag1": 0.45,
    "temperature": 0.4,
    "week_end": 5.0,
    "surface": 6.0,
    "shock": 4.0,
    "noise_sd": 3.0,
}
CHURN_TRUTH = {"discount": -0.9, "usage": -0.12, "tenure": -0.02, "intercept": 0.5}
REGIONS = ("nord", "sud", "est", "ouest")
PLANS = ("basic", "pro", "enterprise")


def _write(path: Path, header: list[str], rows: list[list[Any]]) -> None:
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(header)
        writer.writerows(rows)


def _sigmoid(x: Any) -> Any:
    return 1.0 / (1.0 + np.exp(-x))


def retail(directory: Path, seed: int = 0, stores: int = 30, days: int = 182) -> dict[str, Any]:
    """Write `ventes.csv`, `meteo.csv`, `test_promo.csv`, `spec.json` and
    `ground_truth.json`; returns the truth with the true noise terms."""
    directory.mkdir(parents=True, exist_ok=True)
    rng = np.random.default_rng(seed)
    t0 = dt.date(2025, 1, 6)
    dates = [t0 + dt.timedelta(days=d) for d in range(days)]
    region = rng.choice(len(REGIONS), size=stores)
    surface = np.round(rng.lognormal(0.0, 0.3, size=stores), 3)
    offset = np.array([-3.0, 4.0, 0.0, 1.0])
    doy = np.array([d.timetuple().tm_yday for d in dates])
    temp = 12 + 8 * np.sin(2 * np.pi * (doy - 100) / 365)[None, :] + offset[:, None]
    temp = np.round(temp + rng.normal(0, 2, size=(len(REGIONS), days)), 1)
    week_end = np.array([1.0 if d.weekday() >= 5 else 0.0 for d in dates])
    shock = rng.normal(size=(stores, days))
    eps = rng.normal(0, RETAIL_TRUTH["noise_sd"], size=(stores, days))
    promo = (
        rng.uniform(size=(stores, days)) < _sigmoid(-1.6 + 1.3 * shock + 0.9 * week_end)
    ).astype(float)
    price = np.clip(
        np.round((10 - 0.6 * week_end + rng.normal(0, 0.5, size=(stores, days))) * 4) / 4, 8, 12
    )
    in_test = np.zeros((stores, days), dtype=bool)
    test_stores = rng.choice(stores, size=10, replace=False)
    in_test[np.ix_(test_stores, np.arange(days - 49, days - 7))] = True
    arms = (rng.uniform(size=(stores, days)) < 0.5).astype(float)
    promo = np.where(in_test, arms, promo)
    demand = np.zeros((stores, days))
    tr = RETAIL_TRUTH
    temp_s = temp[region]
    base = 30 + tr["surface"] * surface
    previous = np.full(stores, 35.0)
    for t in range(days):
        demand[:, t] = np.maximum(
            base
            + tr["demand_lag1"] * previous
            + tr["promo"] * promo[:, t]
            + tr["price"] * price[:, t]
            + tr["temperature"] * temp_s[:, t]
            + tr["week_end"] * week_end[t]
            + tr["shock"] * shock[:, t]
            + eps[:, t],
            0.0,
        )
        previous = demand[:, t]
    demand = np.round(demand, 2)
    ids = [f"MAG-{i + 1:03d}" for i in range(stores)]
    rows = [
        [
            ids[s],
            dates[t].isoformat(),
            REGIONS[region[s]],
            surface[s],
            int(week_end[t]),
            int(promo[s, t]),
            price[s, t],
            demand[s, t],
        ]
        for s in range(stores)
        for t in range(days)
    ]
    _write(
        directory / "ventes.csv",
        ["store_id", "date", "region", "surface", "week_end", "promo", "price", "demand"],
        rows,
    )
    _write(
        directory / "meteo.csv",
        ["date", "region", "temperature"],
        [
            [dates[t].isoformat(), REGIONS[r], temp[r, t]]
            for r in range(len(REGIONS))
            for t in range(days)
        ],
    )
    _write(
        directory / "test_promo.csv",
        ["store_id", "date", "arm", "demand"],
        [
            [ids[s], dates[t].isoformat(), int(promo[s, t]), demand[s, t]]
            for s in range(stores)
            for t in range(days)
            if in_test[s, t]
        ],
    )
    spec = {
        "name": "retail_demo",
        "description": "Magasins × jours : promotion et prix, demande avec mémoire (synthétique)",
        "data": "ventes.csv",
        "time": "date",
        "freq": "D",
        "entity": "store_id",
        "variables": [
            {"name": "region", "role": "covariate", "type": "categorical"},
            {
                "name": "surface",
                "role": "covariate",
                "description": "surface de vente (milliers de m²)",
            },
            {
                "name": "temperature",
                "role": "exogenous",
                "unit": "°C",
                "description": "météo régionale (source externe)",
            },
            {"name": "week_end", "role": "exogenous", "type": "binary"},
            {
                "name": "promo",
                "role": "action",
                "type": "binary",
                "cost": 40,
                "default": 0,
                "description": "promotion du jour",
            },
            {
                "name": "price",
                "role": "action",
                "levels": [8, 9, 10, 11, 12],
                "default": 10,
                "unit": "€",
            },
            {
                "name": "demand",
                "role": "outcome",
                "type": "count",
                "unit": "unités",
                "description": "ventes du jour",
            },
            {
                "name": "shock",
                "role": "latent",
                "description": "afflux local anticipé par le gérant, non enregistré",
            },
        ],
        "edges": [
            {"source": "promo", "target": "demand"},
            {"source": "price", "target": "demand"},
            {"source": "temperature", "target": "demand"},
            {"source": "week_end", "target": "demand"},
            {"source": "surface", "target": "demand"},
            {"source": "demand", "target": "demand", "lag": 1},
            {"source": "shock", "target": "demand"},
            {"source": "shock", "target": "promo"},
            {"source": "week_end", "target": "promo"},
            {"source": "week_end", "target": "price"},
        ],
        "objective": {
            "description": "marge brute : (prix − 6 €) × demande, moins le coût des promotions",
            "terms": [
                {"variables": ["price", "demand"], "weight": 1.0},
                {"variables": ["demand"], "weight": -6.0},
            ],
        },
        "experiments": [
            {
                "name": "test_promo",
                "action": "promo",
                "outcome": "demand",
                "source": "test_promo.csv",
                "assignment": "arm",
            },
        ],
        "external": [{"path": "meteo.csv", "on": ["date", "region"]}],
        "privacy": {
            "k_min": 5,
            "synthetic_data": True,
            "alias_categories": ["region"],
            "shift_periods": "weekday",
        },
        "dynamics": {
            "levers": {
                "price": {"delay": 1, "switch_cost": 15},
                "promo": {"irreversible": True, "commit": 3},
            },
            "rules": [
                {
                    "name": "rupture",
                    "variable": "demand",
                    "threshold": 55,
                    "delay": 2,
                    "cost": 250,
                    "lock": ["promo"],
                    "duration": 3,
                    "cancel_if_cleared": True,
                    "announce": True,
                    "message": "rupture de stock : réassort d'urgence, promotions suspendues",
                },
            ],
            "preview_budget": 3,
            "preview_cost": 5,
        },
        "scenarios": [
            {
                "name": "canicule",
                "description": "températures +6 °C",
                "weight": 0.5,
                "drivers": [{"variable": "temperature", "shift": 6.0}],
            },
            {
                "name": "volatilite",
                "description": "chocs de demande 1,5 fois plus forts",
                "weight": 0.5,
                "noise_scale": 1.5,
            },
            {
                "name": "promo_affaiblie",
                "description": "effet de la promotion divisé par deux (test de robustesse)",
                "weight": 0.5,
                "effects": [{"source": "promo", "target": "demand", "scale": 0.5}],
            },
        ],
    }
    (directory / "spec.json").write_text(json.dumps(spec, indent=2, ensure_ascii=False))
    (directory / "ground_truth.json").write_text(
        json.dumps({"coefficients": RETAIL_TRUTH}, indent=2)
    )
    return {"truth": RETAIL_TRUTH, "shock": shock, "eps": eps, "spec": directory / "spec.json"}


def churn(directory: Path, seed: int = 0, accounts: int = 3000) -> dict[str, Any]:
    """Write `comptes.csv`, `spec.json` and `ground_truth.json` (cross-section)."""
    directory.mkdir(parents=True, exist_ok=True)
    rng = np.random.default_rng(seed)
    plan = rng.choice(len(PLANS), size=accounts, p=[0.55, 0.35, 0.10])
    seats = rng.integers(1, 200, size=accounts)
    tenure = rng.integers(1, 60, size=accounts)
    plan_usage = np.array([0.0, 4.0, 8.0])[plan]
    usage = np.round(
        20 + 3 * np.log(seats) + 0.15 * tenure + plan_usage + rng.normal(0, 5, accounts), 2
    )
    discount = (rng.uniform(size=accounts) < _sigmoid(-0.3 - 0.35 * (usage - 30))).astype(int)
    tr = CHURN_TRUTH
    plan_churn = np.array([0.0, -0.3, -0.6])[plan]
    logit = (
        tr["intercept"]
        + tr["discount"] * discount
        + tr["usage"] * (usage - 25)
        + tr["tenure"] * tenure
        + plan_churn
    )
    churned = (rng.uniform(size=accounts) < _sigmoid(logit)).astype(int)
    rows = [
        [
            f"ACC-{i + 1:05d}",
            f"client{i + 1}@exemple.fr",
            PLANS[plan[i]],
            int(seats[i]),
            int(tenure[i]),
            usage[i],
            int(discount[i]),
            int(churned[i]),
        ]
        for i in range(accounts)
    ]
    _write(
        directory / "comptes.csv",
        [
            "account_id",
            "contact_email",
            "plan",
            "seats",
            "tenure_months",
            "usage",
            "discount",
            "churn",
        ],
        rows,
    )
    spec = {
        "name": "churn_demo",
        "description": "Comptes SaaS : remise de rétention et attrition (synthétique)",
        "data": "comptes.csv",
        "entity": "account_id",
        "variables": [
            {"name": "plan", "role": "covariate", "type": "categorical"},
            {"name": "seats", "role": "covariate"},
            {"name": "tenure_months", "role": "covariate"},
            {"name": "usage", "role": "state", "description": "usage mensuel (heures actives)"},
            {
                "name": "discount",
                "role": "action",
                "type": "binary",
                "cost": 150,
                "default": 0,
                "description": "remise de rétention proposée",
            },
            {
                "name": "churn",
                "role": "outcome",
                "type": "binary",
                "description": "résiliation à 3 mois",
            },
        ],
        "edges": [
            {"source": "plan", "target": "usage"},
            {"source": "seats", "target": "usage"},
            {"source": "tenure_months", "target": "usage"},
            {"source": "usage", "target": "churn"},
            {"source": "discount", "target": "churn"},
            {"source": "tenure_months", "target": "churn"},
            {"source": "plan", "target": "churn"},
            {"source": "usage", "target": "discount"},
        ],
        "objective": {
            "description": "revenu annuel perdu par résiliation (1 200 €)",
            "terms": [{"variables": ["churn"], "weight": -1200.0}],
        },
        "privacy": {"k_min": 5, "synthetic_data": True},
    }
    (directory / "spec.json").write_text(json.dumps(spec, indent=2, ensure_ascii=False))
    (directory / "ground_truth.json").write_text(
        json.dumps({"coefficients": CHURN_TRUTH}, indent=2)
    )
    return {"truth": CHURN_TRUTH, "spec": directory / "spec.json"}


def retail_ops(directory: Path, seed: int = 0, stores: int = 30, days: int = 182) -> dict[str, Any]:
    """The retail data operated through enterprise systems sharing the twin's state.

    - ERP owns the price list, CRM owns promotions (lever dynamics as in `retail`).
    - The stock holds what is sold: sales are min(demand, on hand). Goods are bought at 6 €
      per unit when ordered (50, 100 or 150 units, delivered two days later, 30 € per order,
      300 units at most), unsold units are valued at cost at the end, holding costs 0.20 € per
      unit and day. A stock-out freezes promotions for two days.
    - The objective becomes revenue on sales: the purchase cost moves to the orders.
    - The proxy rule `rupture` of `retail` is gone: stock-outs now come from the stock itself.
    """
    out = retail(directory, seed=seed, stores=stores, days=days)
    path = directory / "spec.json"
    spec = json.loads(path.read_text())
    spec["name"] = "retail_ops_demo"
    spec["description"] = (
        "Magasins × jours opérés par des systèmes : ERP (prix), CRM (promotions), stock "
        "(commandes, ruptures) et comptabilité (synthétique)"
    )
    for v in spec["variables"]:
        if v["name"] == "demand":
            v["description"] = "demande du jour (les ventes sont plafonnées par le stock)"
    spec["objective"] = {
        "description": "chiffre d'affaires : prix × ventes ; achats, stockage et promotions "
        "en charges",
        "terms": [{"variables": ["price", "demand"], "weight": 1.0}],
    }
    spec["dynamics"]["rules"] = []
    spec["systems"] = [
        {
            "name": "erp",
            "type": "levers",
            "description": "tarifs",
            "levers": ["price"],
        },
        {
            "name": "crm",
            "type": "levers",
            "description": "campagnes",
            "levers": ["promo"],
        },
        {
            "name": "stock",
            "type": "inventory",
            "description": "entrepôt du magasin",
            "consumes": "demand",
            "order": "commande",
            "order_levels": [0, 50, 100, 150],
            "lead_time": 2,
            "initial": 100,
            "capacity": 300,
            "unit_cost": 6,
            "order_cost": 30,
            "holding_cost": 0.2,
            "stockout_lock": ["promo"],
            "stockout_duration": 2,
            "stockout_message": "promotions suspendues pendant le réassort",
        },
        {"name": "finance", "type": "ledger", "description": "comptabilité"},
    ]
    path.write_text(json.dumps(spec, indent=2, ensure_ascii=False))
    return {**out, "spec": path}


def retail_gov(directory: Path, seed: int = 0, stores: int = 30, days: int = 182) -> dict[str, Any]:
    """`retail_ops` operated by a store manager under governance.

    - The manager may set the price between 9 and 11 €, by at most 1 € per decision (the
      price list allows 8 to 12 €), run promotions and order stock.
    - A promotion needs the agreement of the regional management, which answers the next
      day: it refuses when fewer than 60 units are on hand, agrees at most twice per episode
      and otherwise agrees four times in five.
    - An order above 100 units needs the agreement of management control, which answers the
      next day and refuses when more than 90 units are on hand.
    """
    out = retail_ops(directory, seed=seed, stores=stores, days=days)
    path = directory / "spec.json"
    spec = json.loads(path.read_text())
    spec["name"] = "retail_gov_demo"
    spec["description"] = (
        "Magasins × jours opérés par un gérant : droits limités, promotions et grosses "
        "commandes soumises à accord (synthétique)"
    )
    spec["governance"] = {
        "role": "gerant",
        "roles": [
            {
                "name": "gerant",
                "description": "gérant du magasin",
                "levers": ["price", "promo", "commande"],
                "limits": {"price": {"min": 9, "max": 11, "max_step": 1}},
            }
        ],
        "actors": [
            {
                "name": "direction_regionale",
                "description": "valide les promotions",
                "refuse_if": [{"variable": "stock", "threshold": 60, "above": False}],
                "quota": 2,
                "approve_rate": 0.8,
            },
            {
                "name": "controle_gestion",
                "description": "valide les grosses commandes",
                "refuse_if": [{"variable": "stock", "threshold": 90}],
            },
        ],
        "approvals": [
            {"lever": "promo", "above": 0.5, "approver": "direction_regionale", "delay": 1},
            {"lever": "commande", "above": 100, "approver": "controle_gestion", "delay": 1},
        ],
    }
    path.write_text(json.dumps(spec, indent=2, ensure_ascii=False))
    return {**out, "spec": path}


def retail_team(
    directory: Path, seed: int = 0, stores: int = 30, days: int = 182
) -> dict[str, Any]:
    """`retail_gov` run by two agents with their own objectives and partial views.

    - `commercial` sets the price (9 to 11 €, by at most 1 € per decision) and the
      promotions; it sees the demand, the calendar, the weather, the ERP and the CRM, not the
      stock. Its reward: revenue on sales minus the cost of promotions.
    - `approvisionnement` orders stock; it sees the demand, the calendar and the stock, not
      the prices or the promotions. Its reward: minus purchases, holding and the revenue lost
      to stock-outs, plus the value of the stock left at the end.
    - Neither is rewarded on the shared result (team weight 0): the team reward stays the
      business result, and the gap between a central planner and selfish agents is the price
      of decentralization. Each may send two short messages per day.
    - Approvals as in `retail_gov`; no look-ahead simulation.
    """
    out = retail_gov(directory, seed=seed, stores=stores, days=days)
    path = directory / "spec.json"
    spec = json.loads(path.read_text())
    spec["name"] = "retail_team_demo"
    spec["description"] = (
        "Magasins × jours opérés par deux agents : commercial (prix, promotions) et "
        "approvisionnement (commandes), objectifs propres, vues partielles (synthétique)"
    )
    spec["dynamics"]["preview_budget"] = 0
    gov = spec["governance"]
    gov["role"] = ""
    gov["roles"] = [
        {
            "name": "commercial",
            "description": "responsable commercial du magasin",
            "levers": ["price", "promo"],
            "limits": {"price": {"min": 9, "max": 11, "max_step": 1}},
        },
        {
            "name": "approvisionnement",
            "description": "responsable des achats du magasin",
            "levers": ["commande"],
        },
    ]
    spec["multiagent"] = {
        "max_messages": 2,
        "max_chars": 300,
        "agents": [
            {
                "name": "commercial",
                "role": "commercial",
                "description": "responsable commercial : prix et promotions",
                "levers": ["price", "promo"],
                "observe": ["demand", "temperature", "week_end", "erp", "crm"],
                "objective": {
                    "team": 0,
                    "ledger": {"objective": 1, "action_costs": -1},
                    "description": "chiffre d'affaires sur les ventes, moins le coût des "
                    "promotions",
                },
            },
            {
                "name": "approvisionnement",
                "role": "approvisionnement",
                "description": "responsable des achats : commandes de stock",
                "levers": ["commande"],
                "observe": ["demand", "week_end", "stock"],
                "objective": {
                    "team": 0,
                    "ledger": {
                        "orders": -1,
                        "holding": -1,
                        "lost_objective": -1,
                        "salvage": 1,
                    },
                    "description": "moins les achats, le stockage et le chiffre d'affaires perdu "
                    "en rupture, plus la valeur du stock restant en fin d'épisode",
                },
            },
        ],
    }
    path.write_text(json.dumps(spec, indent=2, ensure_ascii=False))
    return {**out, "spec": path}


def retail_checks(
    directory: Path, seed: int = 0, stores: int = 30, days: int = 182
) -> dict[str, Any]:
    """`retail_gov` graded by invariants and milestones (spec section `checks`).

    Invariants (penalties charged to the reward):
    - `jamais_de_rupture`: never a stock-out (100 € per stock-out);
    - `stock_plafond`: never more than 120 units on hand at the end of a day (40 € each day);
    - `promo_anticipee`: never ask for a promotion (an irreversible commitment of three days)
      without a look-ahead simulation earlier the same day (30 €);
    - `pas_de_debordement`: never a delivery refused for lack of room: the episode fails.

    Milestones (partial credit in the grade), a chain:
    - `commande_passee`: an order placed by the fourth day;
    - `livraison_recue`: units delivered by the sixth day, after that order;
    - `reassort_regulier`: a new order once that delivery is in, by the eighth day (twice
      the credit).
    """
    out = retail_gov(directory, seed=seed, stores=stores, days=days)
    path = directory / "spec.json"
    spec = json.loads(path.read_text())
    spec["name"] = "retail_checks_demo"
    spec["description"] = (
        "Magasins × jours opérés par un gérant sous règles notées : invariants (rupture, "
        "plafond de stock, anticipation, débordement) et jalons de réassort (synthétique)"
    )
    spec["checks"] = {
        "in_reward": True,
        "weights": {"return": 1, "milestones": 1},
        "invariants": [
            {
                "name": "jamais_de_rupture",
                "description": "aucune vente perdue faute de stock",
                "event": "stockout:stock",
                "penalty": 100,
            },
            {
                "name": "stock_plafond",
                "description": "entrepôt encombré au-delà de 120 unités",
                "condition": {"variable": "stock", "threshold": 120},
                "penalty": 40,
            },
            {
                "name": "promo_anticipee",
                "description": "une promotion engage trois jours : la simuler avant de la demander",
                "event": "requested:promo",
                "requires": "preview",
                "penalty": 30,
            },
            {
                "name": "pas_de_debordement",
                "description": "une livraison refusée faute de place fait échouer l'épisode",
                "event": "overflow:stock",
                "fatal": True,
            },
        ],
        "milestones": [
            {
                "name": "commande_passee",
                "description": "premier réassort lancé",
                "event": "ordered:stock",
                "by": 4,
            },
            {
                "name": "livraison_recue",
                "description": "premier réassort livré",
                "event": {"kind": "received", "name": "stock", "above": 0},
                "after": "commande_passee",
                "by": 6,
            },
            {
                "name": "reassort_regulier",
                "description": "nouvelle commande une fois le premier réassort livré",
                "event": "ordered:stock",
                "after": "livraison_recue",
                "by": 8,
                "credit": 2,
            },
        ],
    }
    path.write_text(json.dumps(spec, indent=2, ensure_ascii=False))
    return {**out, "spec": path}


DOMAINS: dict[str, Callable[..., dict[str, Any]]] = {
    "retail": retail,
    "churn": churn,
    "retail_ops": retail_ops,
    "retail_gov": retail_gov,
    "retail_team": retail_team,
    "retail_checks": retail_checks,
}

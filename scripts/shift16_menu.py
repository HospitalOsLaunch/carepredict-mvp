"""Feasible actions on the original shift clock, including a second sequential loan."""

from __future__ import annotations

from dataclasses import replace

from hospitalos.latent_world.contract import Move
from hospitalos.latent_world.scenario_contract import ScenarioRequest
from scripts.latent_resource_training_data import Plan
from scripts.shift15_menu import menu, root, start


def label(plan: Plan) -> str:
    """Minutes refer to the original census, including at later reviews."""
    parts = []
    if plan.priority:
        parts.append("Transport " + plan.priority)
    if plan.cleaning:
        parts.append("Nettoyage " + plan.cleaning.unit_id)
    for m in plan.moves:
        dose = f"{m.fte:g}".replace(".", ",")
        parts.append(
            f"Renfort {m.source} → {m.target}, {dose} ETP [{m.start_min:g}–{m.end_min:g} min]"
        )
    return " + ".join(parts) or "Maintien"


class Menu:
    """One immutable origin. Cache only branches reached in this local comparison."""

    def __init__(self, req: ScenarioRequest):
        self.req = ScenarioRequest.model_validate(req.model_dump())
        if self.req.horizon_hours != 8:
            raise ValueError("Require the original H8 clock")
        historical = menu(self.req)
        self.base = [p for p in historical if start(self.req, p) <= 0]
        self.roots = [p for p in self.base if not p.moves]
        self.templates: dict[Plan, list[tuple[int, Move]]] = {p: [] for p in self.roots}
        self.old: dict[tuple[Plan, int], list[Plan]] = {}
        self.names = {p.name: p for p in historical}
        self.cache: dict[tuple[Plan, int, bool], tuple[Plan, ...]] = {}
        for i, p in enumerate(historical):
            if not p.moves:
                continue
            base = self.base[root(self.base, p)]
            t = start(self.req, p)
            if t == 0:
                self.templates[base].append((i, p.moves[0]))
            self.old.setdefault((base, t), []).append(p)
        if any(len({p.moves for p in group}) != len(group) for group in self.old.values()):
            raise ValueError("Ambiguous duplicate historical loan")

    def _extend(self, current: Plan, tick: int) -> list[Plan]:
        base = self.roots[root(self.roots, current)]
        minute = 30 * tick
        if len(current.moves) >= 2 or any(m.end_min > minute for m in current.moves):
            return []
        # Retain the historical ID for every equivalent schedule, including
        # short end-of-shift windows where both proposed durations coincide.
        existing = self.old.get((base, tick), []) if not current.moves else []
        seen = {p.moves for p in existing}
        extra = []
        for i, template in self.templates[base]:
            for dose in (0.5, 1.0):
                for duration in (60, 180):
                    loan = Move(
                        source=template.source,
                        target=template.target,
                        fte=dose,
                        start_min=minute,
                        end_min=min(480, minute + duration),
                    )
                    moves = (*current.moves, loan)
                    if moves in seen:
                        continue
                    seen.add(moves)
                    try:
                        self.req.check_plan(moves)
                    except ValueError as exc:
                        if not any(
                            s in str(exc)
                            for s in ("below its declared minimum", "exceed the donor roster")
                        ):
                            raise
                        continue
                    name = f"{current.name}-add-{i}-{minute}-{int(loan.end_min)}-{int(2 * dose)}"
                    plan = replace(current, name=name, moves=moves)
                    if self.names.setdefault(name, plan) != plan:
                        raise ValueError("Conflicting continuation names")
                    extra.append(plan)
        return extra

    def _prior(self, current: Plan, tick: int, wide: bool) -> None:
        # Reconstruct the immediately preceding branch. A caller cannot import
        # an unissued priority, a future move, or an altered earlier commitment.
        if tick == 0:
            if current != self.base[0]:
                raise ValueError("Start with maintenance")
            return
        if not current.moves:
            if current not in self.roots:
                raise ValueError("Unknown priority")
            return
        if len(current.moves) > (2 if wide else 1):
            raise ValueError("Too many loans")
        last = current.moves[-1]
        t = int(last.start_min // 30)
        if not 0 <= t < tick:
            raise ValueError("Cannot inherit a future loan")
        base = self.roots[root(self.roots, current)]
        parent = base if t else self.base[0]
        if len(current.moves) == 2:
            first = int(current.moves[0].start_min // 30)
            if not 0 <= first < t:
                raise ValueError("Loans must be sequential")
            earlier = self.options(base if first else self.base[0], first, wide)
            match = [
                p
                for p in earlier
                if p.priority == base.priority
                and p.cleaning == base.cleaning
                and p.moves == current.moves[:1]
            ]
            if len(match) != 1:
                raise ValueError("Unknown first loan")
            parent = match[0]
        if current not in self.options(parent, t, wide):
            raise ValueError("Unknown inherited loan")

    def options(self, current: Plan, tick: int, wide: bool) -> list[Plan]:
        if type(tick) is not int or not 0 <= tick < 16 or type(wide) is not bool:
            raise ValueError("Require a valid review tick and menu choice")
        key = (current, tick, wide)
        if key not in self.cache:
            self._prior(current, tick, wide)
            if tick == 0:
                result = self.base.copy()
                if wide:
                    for base in self.roots:
                        result.extend(self._extend(base, 0))
            else:
                result = [current, *self.old.get((current, tick), [])]
                if wide:
                    result.extend(self._extend(current, tick))
            self.cache[key] = tuple(result)
        return list(self.cache[key])


def options(req: ScenarioRequest, current: Plan, tick: int, wide: bool) -> list[Plan]:
    """For repeated decisions on the same origin, reuse Menu(req)."""
    return Menu(req).options(current, tick, wide)

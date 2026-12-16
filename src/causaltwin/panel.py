"""Entity x time arrays on a regular grid.

Time cells are ISO dates or datetimes (`2024-03-01`, `2024-03-01T08:00`, `2024-03`) or
integers. They map to integer periods of the spec frequency:

| freq | period |
|---|---|
| H | hours |
| D | days |
| W | weeks starting on Monday |
| M | months |
| index | the integer itself |

Missing periods are NaN. Rows sharing an (entity, period) key are averaged, and their count
is reported. A categorical variable is stored as float codes, with its levels.
"""

from __future__ import annotations

import datetime as dt
import functools
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

import numpy as np
from numpy.typing import NDArray

from .spec import TwinSpec
from .table import Table, TableError, is_numeric, key_text

MAX_CELLS = 50_000_000
_EPOCH = dt.datetime(1970, 1, 5)  # a Monday


def _parse_datetime(text: str) -> dt.datetime:
    text = text.strip()
    if len(text) == 7 and text[4] == "-":  # YYYY-MM
        text += "-01"
    value = dt.datetime.fromisoformat(text)
    return value.replace(tzinfo=None) if value.tzinfo else value


def to_period(value: Any, freq: str) -> int:
    """Integer period of one time cell."""
    if freq == "index":
        number = float(value)
        if not number.is_integer():
            raise TableError(f"time value {value!r} is not an integer index")
        return int(number)
    if isinstance(value, float | int | np.floating):
        raise TableError(f"time value {value!r} is numeric: use freq 'index'")
    moment = _parse_datetime(str(value))
    if freq == "M":
        return moment.year * 12 + moment.month - 1
    delta = moment - _EPOCH
    if freq == "H":
        return int(delta.total_seconds() // 3600)
    if freq == "D":
        return delta.days
    if freq == "W":
        return delta.days // 7
    raise TableError(f"unknown frequency {freq!r}")


@functools.lru_cache(maxsize=1 << 16)
def period_label(period: int, freq: str) -> str:
    if freq == "index":
        return str(period)
    if freq == "M":
        return f"{period // 12:04d}-{period % 12 + 1:02d}"
    if freq == "H":
        return (_EPOCH + dt.timedelta(hours=period)).strftime("%Y-%m-%dT%H:00")
    days = period * 7 if freq == "W" else period
    return (_EPOCH + dt.timedelta(days=days)).strftime("%Y-%m-%d")


@dataclass(frozen=True)
class Panel:
    entities: tuple[str, ...]
    periods: tuple[int, ...]  # consecutive integer periods of the grid
    freq: str
    values: dict[str, NDArray[np.float64]]  # name -> (entities, periods)
    categories: dict[str, tuple[str, ...]] = field(default_factory=dict)
    duplicates: int = 0  # rows merged into an existing (entity, period) cell
    offset: int = 0  # keyed shift of the displayed period labels (privacy.shift_periods)

    @property
    def E(self) -> int:
        return len(self.entities)

    @property
    def T(self) -> int:
        return len(self.periods)

    def label(self, t: int) -> str:
        return period_label(self.periods[t] + self.offset, self.freq)

    def take(self, entities: Sequence[int] | NDArray[np.int64]) -> Panel:
        idx = np.asarray(entities, dtype=np.int64)
        return Panel(
            tuple(self.entities[i] for i in idx),
            self.periods,
            self.freq,
            {k: v[idx] for k, v in self.values.items()},
            self.categories,
            self.duplicates,
            self.offset,
        )

    def window(self, start: int, stop: int) -> Panel:
        return Panel(
            self.entities,
            self.periods[start:stop],
            self.freq,
            {k: v[:, start:stop] for k, v in self.values.items()},
            self.categories,
            self.duplicates,
            self.offset,
        )

    def copy_values(self) -> dict[str, NDArray[np.float64]]:
        return {k: v.copy() for k, v in self.values.items()}

    def summary(self) -> dict[str, Any]:
        missing = {k: round(float(np.isnan(v).mean()), 4) for k, v in self.values.items()}
        return {
            "entities": self.E,
            "periods": self.T,
            "freq": self.freq,
            "first_period": self.label(0) if self.T else None,
            "last_period": self.label(self.T - 1) if self.T else None,
            "duplicate_rows_averaged": self.duplicates,
            "missing_share": missing,
        }


def modelled_variables(spec: TwinSpec) -> tuple[str, ...]:
    return tuple(v.name for v in spec.variables if v.role not in ("latent", "id", "ignore"))


def build_panel(table: Table, spec: TwinSpec) -> Panel:
    """Arrays of every modelled variable of `spec` on the entity x period grid."""
    n = table.n_rows
    if n == 0:
        raise TableError("the main source has no rows")
    if spec.entity:
        ent_col = table.column(spec.entity)
        keys = [key_text(v) for v in ent_col]
    else:
        keys = ["all"] * n if spec.time else [str(i) for i in range(n)]
    entities = tuple(sorted(set(keys)))
    ent_index = {e: i for i, e in enumerate(entities)}
    rows_e = np.array([ent_index[k] for k in keys], dtype=np.int64)
    if spec.time:
        tcol = table.column(spec.time)
        raw = np.array([to_period(v, spec.freq) for v in tcol], dtype=np.int64)
        first, last = int(raw.min()), int(raw.max())
        periods = tuple(range(first, last + 1))
        rows_t = raw - first
    else:
        periods = (0,)
        rows_t = np.zeros(n, dtype=np.int64)
    E, T = len(entities), len(periods)
    if E * T > MAX_CELLS:
        raise TableError(f"{E} entities x {T} periods exceeds {MAX_CELLS} cells: aggregate first")
    flat = rows_e * T + rows_t
    counts = np.bincount(flat, minlength=E * T)
    duplicates = int((counts[counts > 1] - 1).sum())
    values: dict[str, NDArray[np.float64]] = {}
    categories: dict[str, tuple[str, ...]] = {}
    for name in modelled_variables(spec):
        col = table.column(name)
        var = spec.variable(name)
        if var.type == "categorical" and not is_numeric(col):
            levels = tuple(sorted({str(x) for x in col if str(x)}))
            categories[name] = levels
            lookup = {lv: float(i) for i, lv in enumerate(levels)}
            x = np.array([lookup.get(str(v), np.nan) for v in col], dtype=np.float64)
        elif is_numeric(col):
            x = col.astype(np.float64)
        else:
            raise TableError(f"variable {name!r} is not numeric: declare it categorical")
        ok = ~np.isnan(x)
        sums = np.bincount(flat[ok], weights=x[ok], minlength=E * T)
        hits = np.bincount(flat[ok], minlength=E * T)
        grid = np.full(E * T, np.nan)
        np.divide(sums, hits, out=grid, where=hits > 0)
        if var.type == "categorical":  # an average of codes is not a code: keep the last
            grid[flat[ok]] = x[ok]
        values[name] = grid.reshape(E, T)
        if var.role == "covariate":  # static: first observed value of each entity
            filled = values[name].copy()
            for e in range(E):
                seen = filled[e][~np.isnan(filled[e])]
                filled[e] = seen[0] if len(seen) else np.nan
            values[name] = filled
    return Panel(entities, periods, spec.freq, values, categories, duplicates)

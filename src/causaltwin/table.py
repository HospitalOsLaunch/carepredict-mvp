"""Plug-and-play tabular sources.

A `Table` holds equal-length columns: float64 for numeric columns (NaN = missing), object
(str) otherwise. Sources:

- CSV / TSV / TXT (delimiter sniffed);
- JSON (list of records) and JSONL / NDJSON;
- SQLite (`table` or `query`);
- Parquet, Feather and Excel through pandas, when it is installed;
- in-memory records, columns, or any DataFrame-like object (`from_dataframe`).

Only the standard library and numpy are required. External data (weather, prices, calendars,
macro series...) are joined on key columns with `join`.
"""

from __future__ import annotations

import csv
import hashlib
import importlib
import json
import math
import re
import sqlite3
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np
from numpy.typing import NDArray

MISSING_TOKENS = frozenset({"", "na", "n/a", "nan", "null", "none", "-", "?", "#n/a"})
TRUE_TOKENS = frozenset({"true", "yes", "oui", "vrai", "y"})
FALSE_TOKENS = frozenset({"false", "no", "non", "faux", "n"})
_COMMA_DECIMAL = re.compile(r"^-?\d+,\d+$")
PANDAS_SUFFIXES = (".parquet", ".pq", ".feather", ".xlsx", ".xls")


class TableError(ValueError):
    """A source cannot be read or a column is missing or malformed."""


def _is_missing(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, float):
        return math.isnan(value)
    return isinstance(value, str) and value.strip().lower() in MISSING_TOKENS


def _to_float(value: Any) -> float | None:
    """Float value of a cell, None if it is not a number (booleans count as 0/1)."""
    if isinstance(value, bool):
        return float(value)
    if isinstance(value, int | float):
        return float(value)
    text = str(value).strip()
    low = text.lower()
    if low in TRUE_TOKENS:
        return 1.0
    if low in FALSE_TOKENS:
        return 0.0
    if _COMMA_DECIMAL.match(text):
        text = text.replace(",", ".")
    try:
        return float(text)
    except ValueError:
        return None


def coerce(values: Sequence[Any]) -> NDArray[Any]:
    """Numeric column (float64, NaN for missing) if every non-missing cell is a number or a
    boolean token; text column (object, "" for missing) otherwise."""
    present = [v for v in values if not _is_missing(v)]
    parsed = [_to_float(v) for v in present]
    if all(p is not None for p in parsed):
        out = np.full(len(values), np.nan)
        for i, v in enumerate(values):
            if not _is_missing(v):
                f = _to_float(v)
                out[i] = np.nan if f is None else f
        return out
    text = np.empty(len(values), dtype=object)
    for i, v in enumerate(values):
        text[i] = "" if _is_missing(v) else str(v).strip()
    return text


def is_numeric(column: NDArray[Any]) -> bool:
    return bool(np.issubdtype(column.dtype, np.floating))


def key_text(value: Any) -> str:
    """Canonical text of a key cell, so that 3, 3.0 and "3" join together."""
    if isinstance(value, float | np.floating):
        if math.isnan(float(value)):
            return ""
        if float(value).is_integer():
            return str(int(value))
        return repr(float(value))
    return str(value).strip()


@dataclass(frozen=True)
class Table:
    columns: dict[str, NDArray[Any]]
    source: str = "memory"
    notes: tuple[str, ...] = field(default=())

    def __post_init__(self) -> None:
        lengths = {len(c) for c in self.columns.values()}
        if len(lengths) > 1:
            raise TableError(f"columns of unequal length in {self.source}: {sorted(lengths)}")

    @property
    def n_rows(self) -> int:
        return len(next(iter(self.columns.values()))) if self.columns else 0

    @property
    def names(self) -> tuple[str, ...]:
        return tuple(self.columns)

    def column(self, name: str) -> NDArray[Any]:
        if name not in self.columns:
            known = ", ".join(self.columns) or "none"
            raise TableError(f"column {name!r} not found in {self.source} (columns: {known})")
        return self.columns[name]

    def numeric(self, name: str) -> NDArray[np.float64]:
        col = self.column(name)
        if not is_numeric(col):
            raise TableError(f"column {name!r} of {self.source} is not numeric")
        out: NDArray[np.float64] = col.astype(np.float64)
        return out

    def select(self, rows: NDArray[np.bool_] | NDArray[np.int64]) -> Table:
        return Table({k: v[rows] for k, v in self.columns.items()}, self.source, self.notes)

    def with_column(self, name: str, values: NDArray[Any]) -> Table:
        cols = dict(self.columns)
        cols[name] = values
        return Table(cols, self.source, self.notes)

    def drop(self, names: Sequence[str]) -> Table:
        gone = set(names)
        cols = {k: v for k, v in self.columns.items() if k not in gone}
        return Table(cols, self.source, self.notes)

    def rename(self, mapping: Mapping[str, str]) -> Table:
        cols = {mapping.get(k, k): v for k, v in self.columns.items()}
        return Table(cols, self.source, self.notes)

    def records(self) -> Iterator[dict[str, Any]]:
        names = self.names
        for i in range(self.n_rows):
            yield {k: _plain(self.columns[k][i]) for k in names}

    def fingerprint(self) -> str:
        """SHA-256 of the content: provenance without copying any value."""
        h = hashlib.sha256()
        for name in sorted(self.columns):
            h.update(name.encode())
            col = self.columns[name]
            if is_numeric(col):
                h.update(np.ascontiguousarray(col, dtype=np.float64).tobytes())
            else:
                h.update("\x1f".join(map(str, col.tolist())).encode())
        return h.hexdigest()


def _plain(value: Any) -> Any:
    if isinstance(value, np.floating):
        f = float(value)
        return None if math.isnan(f) else f
    return value


def from_columns(columns: Mapping[str, Sequence[Any]], source: str = "memory") -> Table:
    return Table({k: coerce(list(v)) for k, v in columns.items()}, source)


def from_records(rows: Sequence[Mapping[str, Any]], source: str = "memory") -> Table:
    names: list[str] = []
    for row in rows:
        for k in row:
            if k not in names:
                names.append(k)
    return from_columns({k: [row.get(k) for row in rows] for k in names}, source)


def from_dataframe(frame: Any, source: str = "dataframe") -> Table:
    """Any object with `.columns` and `frame[name].tolist()` (pandas, polars, ...)."""
    return from_columns({str(c): list(frame[c].tolist()) for c in frame.columns}, source)


def _read_csv(path: Path, delimiter: str | None) -> Table:
    with path.open(newline="", encoding="utf-8-sig") as handle:
        sample = handle.read(65536)
        handle.seek(0)
        if delimiter is None:
            try:
                delimiter = csv.Sniffer().sniff(sample, delimiters=",;\t|").delimiter
            except csv.Error:
                delimiter = "\t" if path.suffix.lower() == ".tsv" else ","
        reader = csv.reader(handle, delimiter=delimiter)
        try:
            header = next(reader)
        except StopIteration as exc:
            raise TableError(f"{path} is empty") from exc
        rows = [r for r in reader if any(cell.strip() for cell in r)]
    width = len(header)
    bad = [i + 2 for i, r in enumerate(rows) if len(r) != width]
    if bad:
        raise TableError(f"{path}: rows {bad[:5]} do not have {width} fields")
    cols = {name.strip(): [r[j] for r in rows] for j, name in enumerate(header)}
    return from_columns(cols, str(path))


def _read_json(path: Path) -> Table:
    text = path.read_text(encoding="utf-8")
    if path.suffix.lower() in (".jsonl", ".ndjson"):
        rows = [json.loads(line) for line in text.splitlines() if line.strip()]
    else:
        data = json.loads(text)
        if isinstance(data, dict) and "records" in data:
            data = data["records"]
        if isinstance(data, dict):  # column-oriented
            return from_columns({str(k): list(v) for k, v in data.items()}, str(path))
        rows = list(data)
    if not all(isinstance(r, dict) for r in rows):
        raise TableError(f"{path}: expected a list of objects")
    return from_records(rows, str(path))


def _read_sqlite(path: Path, table: str | None, query: str | None) -> Table:
    if (table is None) == (query is None):
        raise TableError(f"{path}: give exactly one of table or query")
    if table is not None:
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", table):
            raise TableError(f"invalid table name {table!r}")
        query = f"SELECT * FROM {table}"
    assert query is not None
    uri = path.resolve().as_uri() + "?mode=ro"  # percent-encoded: no URI injection by name
    with sqlite3.connect(uri, uri=True) as connection:
        cursor = connection.execute(query)
        names = [d[0] for d in cursor.description]
        rows = cursor.fetchall()
    return from_columns({n: [r[j] for r in rows] for j, n in enumerate(names)}, str(path))


def _read_pandas(path: Path, sheet: str | None) -> Table:
    try:
        pandas: Any = importlib.import_module("pandas")
    except ImportError as exc:
        raise TableError(f"{path}: reading {path.suffix} files needs pandas") from exc
    suffix = path.suffix.lower()
    if suffix in (".parquet", ".pq"):
        frame = pandas.read_parquet(path)
    elif suffix == ".feather":
        frame = pandas.read_feather(path)
    else:
        frame = pandas.read_excel(path, sheet_name=sheet or 0)
    return from_dataframe(frame, str(path))


def read_table(
    location: str | Path,
    *,
    table: str | None = None,
    query: str | None = None,
    sheet: str | None = None,
    delimiter: str | None = None,
) -> Table:
    """Read any supported source; the format follows the file suffix."""
    path = Path(location)
    if not path.exists():
        raise TableError(f"source not found: {path}")
    suffix = path.suffix.lower()
    if suffix in (".csv", ".tsv", ".txt"):
        return _read_csv(path, delimiter)
    if suffix in (".json", ".jsonl", ".ndjson"):
        return _read_json(path)
    if suffix in (".sqlite", ".sqlite3", ".db"):
        return _read_sqlite(path, table, query)
    if suffix in PANDAS_SUFFIXES:
        return _read_pandas(path, sheet)
    raise TableError(f"unsupported source format {suffix!r} for {path}")


def write_csv(table: Table, path: str | Path) -> None:
    with Path(path).open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(table.names)
        for row in table.records():
            writer.writerow(["" if v is None else v for v in row.values()])


def join(
    left: Table,
    right: Table,
    on: Sequence[str],
    columns: Sequence[str] = (),
    prefix: str = "",
) -> Table:
    """Left join of `right` (external data) on the key columns `on`.

    Keys must be unique in `right`. Unmatched rows get missing values; the number of
    unmatched rows is recorded in the table notes."""
    if not on:
        raise TableError("a join needs at least one key column")
    keep = [c for c in (columns or right.names) if c not in on]
    index: dict[tuple[str, ...], int] = {}
    rkeys = [right.column(k) for k in on]
    for i in range(right.n_rows):
        key = tuple(key_text(col[i]) for col in rkeys)
        if key in index:
            raise TableError(f"duplicate key {key} in external source {right.source}")
        index[key] = i
    lkeys = [left.column(k) for k in on]
    rows = np.array(
        [index.get(tuple(key_text(col[i]) for col in lkeys), -1) for i in range(left.n_rows)],
        dtype=np.int64,
    )
    out = dict(left.columns)
    for name in keep:
        src = right.column(name)
        target = f"{prefix}{name}"
        if target in out:
            raise TableError(f"external column {target!r} already exists: set a prefix")
        if is_numeric(src):
            values: NDArray[Any] = np.where(rows >= 0, src[np.maximum(rows, 0)], np.nan)
        else:
            values = np.where(rows >= 0, src[np.maximum(rows, 0)], "").astype(object)
        out[target] = values
    unmatched = int((rows < 0).sum())
    note = f"join {right.source} on {list(on)}: {unmatched} of {left.n_rows} rows unmatched"
    return Table(out, left.source, (*left.notes, note))

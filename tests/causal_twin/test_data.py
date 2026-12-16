"""Connectors, specs, privacy and panels: plug-and-play on any tabular source."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import numpy as np
import pytest

from causaltwin.panel import build_panel, period_label, to_period
from causaltwin.privacy import (
    PrivacyError,
    Pseudonymizer,
    apply_privacy,
    detect_pii,
    load_key,
    merge_small_cells,
)
from causaltwin.spec import (
    Edge,
    SpecError,
    TwinSpec,
    Variable,
    infer_spec,
    load_spec,
    spec_from_dict,
    with_edges,
)
from causaltwin.table import TableError, from_records, join, read_table

KEY = b"t" * 40


def test_csv_sniffs_delimiter_and_parses_french_decimals(tmp_path: Path) -> None:
    path = tmp_path / "x.csv"
    path.write_text("id;valeur;actif;note\nA;3,5;oui;x\nB;;non;y\nC;4;vrai;\n", encoding="utf-8")
    table = read_table(path)
    assert table.n_rows == 3
    np.testing.assert_allclose(table.numeric("valeur"), [3.5, np.nan, 4.0])
    np.testing.assert_allclose(table.numeric("actif"), [1.0, 0.0, 1.0])
    assert table.column("note").tolist() == ["x", "y", ""]


def test_jsonl_sqlite_and_json_columns(tmp_path: Path) -> None:
    rows = [{"k": "a", "v": 1}, {"k": "b", "v": 2.5}]
    (tmp_path / "r.jsonl").write_text("\n".join(json.dumps(r) for r in rows))
    assert read_table(tmp_path / "r.jsonl").numeric("v").tolist() == [1.0, 2.5]
    (tmp_path / "c.json").write_text(json.dumps({"k": ["a", "b"], "v": [3, 4]}))
    assert read_table(tmp_path / "c.json").numeric("v").tolist() == [3.0, 4.0]
    db = tmp_path / "d.sqlite"
    with sqlite3.connect(db) as con:
        con.execute("create table t (k text, v real)")
        con.executemany("insert into t values (?, ?)", [("a", 1.0), ("b", None)])
    table = read_table(db, table="t")
    assert table.column("k").tolist() == ["a", "b"]
    assert np.isnan(table.numeric("v")[1])
    q = read_table(db, query="select v from t where k = 'a'")
    assert q.numeric("v").tolist() == [1.0]
    with pytest.raises(TableError):
        read_table(db, table="t; drop table t")


def test_join_external_source_and_unique_keys() -> None:
    left = from_records(
        [{"d": "2025-01-01", "r": "n", "y": 1}, {"d": "2025-01-02", "r": "n", "y": 2}]
    )
    right = from_records([{"d": "2025-01-01", "r": "n", "temp": 3.0}])
    out = join(left, right, ["d", "r"])
    assert out.numeric("temp")[0] == 3.0 and np.isnan(out.numeric("temp")[1])
    assert "1 of 2 rows unmatched" in out.notes[-1]
    dup = from_records([{"d": "x", "r": "n", "t": 1}, {"d": "x", "r": "n", "t": 2}])
    with pytest.raises(TableError, match="duplicate key"):
        join(left, dup, ["d", "r"])


def _spec(**kw: object) -> dict[str, object]:
    base: dict[str, object] = {
        "name": "s",
        "data": "x.csv",
        "time": "date",
        "freq": "D",
        "entity": "id",
        "variables": [
            {"name": "a", "role": "action", "type": "binary"},
            {"name": "y", "role": "outcome"},
            {"name": "z", "role": "exogenous"},
            {"name": "u", "role": "latent"},
        ],
        "edges": [{"source": "a", "target": "y"}, {"source": "z", "target": "y"}],
        "objective": {"terms": ["y"]},
    }
    base.update(kw)
    return base


def test_spec_validation_lists_every_problem() -> None:
    spec_from_dict(_spec())
    bad = _spec(
        edges=[
            {"source": "y", "target": "z"},  # into an exogenous variable
            {"source": "a", "target": "nope"},
            {"source": "y", "target": "y"},  # contemporaneous self-loop
        ],
        objective={"terms": ["u"]},
    )
    with pytest.raises(SpecError) as exc:
        spec_from_dict(bad)
    text = str(exc.value)
    for needle in (
        "exogenous variables have no parents",
        "unknown variable 'nope'",
        "self-loop",
        "latent variable 'u'",
    ):
        assert needle in text
    cyc = _spec(
        variables=[
            {"name": "y", "role": "outcome"},
            {"name": "w", "role": "state"},
        ],
        edges=[{"source": "y", "target": "w"}, {"source": "w", "target": "y"}],
        objective={},
    )
    with pytest.raises(SpecError, match="cycle"):
        spec_from_dict(cyc)


def test_spec_round_trip(tmp_path: Path) -> None:
    spec = spec_from_dict(_spec(edges=[{"source": "a", "target": "y", "prior": [1, 2]}]))
    spec.save(tmp_path / "s.json")
    again = load_spec(tmp_path / "s.json")
    assert again.edges == spec.edges and again.variables == spec.variables
    pytest.importorskip("yaml")
    spec.save(tmp_path / "s.yaml")
    assert load_spec(tmp_path / "s.yaml").edges == spec.edges


def test_infer_spec_drafts_a_flagged_default_graph() -> None:
    table = from_records(
        [
            {
                "store_id": "s1",
                "date": "2025-01-01",
                "promo": 1,
                "sales": 3.5,
                "temp": 2.0,
                "zone": "n",
            },
            {
                "store_id": "s1",
                "date": "2025-01-02",
                "promo": 0,
                "sales": 2.5,
                "temp": 1.0,
                "zone": "n",
            },
            {
                "store_id": "s2",
                "date": "2025-01-01",
                "promo": 0,
                "sales": 1.5,
                "temp": 3.0,
                "zone": "s",
            },
        ]
    )
    spec, notes = infer_spec(table, data="x.csv", actions=["promo"], outcomes=["sales"])
    assert spec.time == "date" and spec.entity == "store_id" and spec.default_graph
    assert spec.variable("promo").type == "binary"
    assert spec.variable("zone").role == "covariate"
    assert Edge("sales", "sales", lag=1) in spec.edges and Edge("promo", "sales") in spec.edges
    assert any("DEFAULT GRAPH" in n for n in notes)
    reviewed = with_edges(spec, [Edge("promo", "sales")])
    assert not reviewed.default_graph


def test_pii_detection_by_name_and_value_not_dates() -> None:
    table = from_records(
        [
            {"contact": "a@b.fr", "tel_fixe": "x", "date": "2025-01-01", "n": "0612345678", "v": 1},
            {
                "contact": "c@d.com",
                "tel_fixe": "y",
                "date": "2025-01-02",
                "n": "+33 6 12 34 56 78",
                "v": 2,
            },
        ]
    )
    found = {f.column: f.reason for f in detect_pii(table)}
    assert found == {"contact": "email", "tel_fixe": "name", "n": "phone"}


def test_privacy_pseudonymizes_drops_and_fails_closed() -> None:
    spec = TwinSpec(
        "p",
        "x.csv",
        (Variable("v", "outcome"), Variable("seg", "covariate", "categorical")),
        entity="client",
    )
    rows = [
        {"client": f"c{i}", "email": f"u{i}@x.fr", "v": i, "seg": "a" if i < 8 else "rare"}
        for i in range(10)
    ]
    out, report = apply_privacy(from_records(rows), spec, KEY)
    assert "email" not in out.names and report.dropped == ["email"]
    tokens = out.column("client").tolist()
    assert len(set(tokens)) == 10 and not any(t.startswith("c") and t[1:].isdigit() for t in tokens)
    assert tokens[0] == Pseudonymizer(KEY, "p").token("client", "c0")
    assert tokens[0] != Pseudonymizer(b"o" * 40, "p").token("client", "c0")
    assert report.merged_small_cells == {"seg": 1} and "_other" in out.column("seg").tolist()
    used = TwinSpec("p", "x.csv", (Variable("email", "outcome"),))
    with pytest.raises(PrivacyError, match="direct identifier"):
        apply_privacy(from_records(rows), used, KEY)
    with pytest.raises(PrivacyError):
        Pseudonymizer(b"short", "p")


def test_load_key_requires_a_long_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CAUSALTWIN_KEY", "short")
    with pytest.raises(PrivacyError):
        load_key()
    monkeypatch.setenv("CAUSALTWIN_KEY", "x" * 32)
    assert load_key() == b"x" * 32


def test_small_cells() -> None:
    merged, n = merge_small_cells(np.array(["a"] * 5 + ["b"], dtype=object), 5)
    assert n == 1 and merged.tolist()[-1] == "_other"


@pytest.mark.parametrize(
    ("value", "freq", "label"),
    [
        ("2025-03-05", "D", "2025-03-05"),
        ("2025-03-05T07:30", "H", "2025-03-05T07:00"),
        ("2025-03-05", "W", "2025-03-03"),
        ("2025-03", "M", "2025-03"),
        (12, "index", "12"),
    ],
)
def test_periods(value: object, freq: str, label: str) -> None:
    assert period_label(to_period(value, freq), freq) == label


def test_panel_grid_missing_periods_and_duplicates() -> None:
    spec = TwinSpec(
        "p",
        "x.csv",
        (Variable("y", "outcome"), Variable("s", "covariate")),
        time="d",
        freq="D",
        entity="e",
    )
    rows = [
        {"e": "a", "d": "2025-01-01", "y": 1.0, "s": 5},
        {"e": "a", "d": "2025-01-03", "y": 3.0, "s": 5},
        {"e": "a", "d": "2025-01-03", "y": 5.0, "s": 5},
        {"e": "b", "d": "2025-01-02", "y": 7.0, "s": 9},
    ]
    panel = build_panel(from_records(rows), spec)
    assert panel.entities == ("a", "b") and panel.T == 3 and panel.duplicates == 1
    np.testing.assert_allclose(panel.values["y"][0], [1.0, np.nan, 4.0])
    np.testing.assert_allclose(panel.values["s"][1], [9.0, 9.0, 9.0])  # static covariate filled
    assert panel.label(2) == "2025-01-03"

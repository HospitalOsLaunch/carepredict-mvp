"""Run only on a disposable PostgreSQL database initialized with 04_actions.sql."""

import os
from uuid import uuid4

import psycopg
import pytest

from services.api.routers import actions
from services.api.schemas.actions import Recommendation


@pytest.mark.integration
def test_collision_preserves_first_hospital(monkeypatch: pytest.MonkeyPatch) -> None:
    dsn = os.getenv("HOSPITALOS_TEST_POSTGRES")
    if not dsn:
        pytest.skip("Set HOSPITALOS_TEST_POSTGRES to a disposable test database")
    monkeypatch.setattr(actions, "DB_DSN", dsn)
    store = actions.ActionStore()
    item = Recommendation(
        id=str(uuid4()),
        service_id="same",
        lever="move_staff",
        title="test",
        severity="critical",
        score=0.5,
        projected_impact_siips=-2,
        feasibility=1,
        rationale="test",
        horizon_h=6,
    )
    for _ in range(2):
        assert store.persist_recommendations(hospital_id="A", recommendations=[item]) == {
            item.id: "proposed"
        }
    other = item.model_copy(update={"id": str(uuid4())})
    with pytest.raises(ValueError, match="identity conflict"):
        store.persist_recommendations(hospital_id="B", recommendations=[other, item])
    with psycopg.connect(dsn) as conn:
        rows = conn.execute(
            "SELECT hospital_id FROM actions.recommendations WHERE recommendation_id IN (%s,%s)",
            (item.id, other.id),
        ).fetchall()
        assert rows == [("A",)]
    assert len(store.events(recommendation_id=item.id)) == 1

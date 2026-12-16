"""Shared fixtures: the two synthetic demos, prepared once per session."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from causaltwin.demo import churn, retail
from causaltwin.pipeline import Prepared, prepare
from causaltwin.privacy import DEMO_KEY
from causaltwin.scm import CausalTwin
from causaltwin.spec import load_spec


@pytest.fixture(scope="session")
def retail_info(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    return retail(tmp_path_factory.mktemp("retail"), seed=0)


@pytest.fixture(scope="session")
def retail_prepared(retail_info: dict[str, Any]) -> Prepared:
    return prepare(load_spec(Path(retail_info["spec"])), DEMO_KEY, demo_key=True)


@pytest.fixture(scope="session")
def retail_twin(retail_prepared: Prepared) -> CausalTwin:
    return CausalTwin.fit(retail_prepared.spec, retail_prepared.panel, retail_prepared.experiments)


@pytest.fixture(scope="session")
def churn_info(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    return churn(tmp_path_factory.mktemp("churn"), seed=0)


@pytest.fixture(scope="session")
def churn_prepared(churn_info: dict[str, Any]) -> Prepared:
    return prepare(load_spec(Path(churn_info["spec"])), DEMO_KEY, demo_key=True)


@pytest.fixture(scope="session")
def churn_twin(churn_prepared: Prepared) -> CausalTwin:
    return CausalTwin.fit(churn_prepared.spec, churn_prepared.panel, churn_prepared.experiments)

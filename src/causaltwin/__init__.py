"""causaltwin: a plug-and-play causal digital twin for any enterprise or dataset.

Chain: data (CSV, JSON/JSONL, SQLite, Parquet/Excel, DataFrame, external sources) -> spec
(roles, causal graph with lags, objective, experiments) -> pseudonymization -> structural
causal model (identified by experiments, adjustment or declared priors) -> counterfactual
environment -> post-training data for causal agents (verifiable causal QA by Pearl rung,
SDPO privileged hints, robust preferences, trajectories).

Status: PROTOTYPE_UNVALIDATED. Answers are true in the twin; they are as credible as the
graph, the experiments and the priors that identify each effect.
"""

from .env import EnvState, TwinEnv
from .export import ExportConfig, export_all
from .panel import Panel, build_panel
from .protocol import Simulator, counterfactual_returns
from .scm import CausalTwin, ExperimentResult
from .spec import TwinSpec, infer_spec, load_spec, spec_from_dict
from .table import Table, read_table

__all__ = [
    "CausalTwin",
    "EnvState",
    "ExperimentResult",
    "ExportConfig",
    "Panel",
    "Simulator",
    "Table",
    "TwinEnv",
    "TwinSpec",
    "build_panel",
    "counterfactual_returns",
    "export_all",
    "infer_spec",
    "load_spec",
    "read_table",
    "spec_from_dict",
]
STATUS = "PROTOTYPE_UNVALIDATED"

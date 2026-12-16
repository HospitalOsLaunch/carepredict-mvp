"""causaltwin: a plug-and-play causal digital twin for any enterprise or dataset.

Chain: data (CSV, JSON/JSONL, SQLite, Parquet/Excel, DataFrame, external sources) -> spec
(roles, causal graph with lags, objective, experiments) -> pseudonymization -> structural
causal model (identified by experiments, adjustment or declared priors) -> counterfactual
environment -> post-training data for causal agents (verifiable causal QA by Pearl rung,
SDPO privileged hints, robust preferences, trajectories, virtual experiments, offline-RL
transitions, tool-calling episodes) in lab formats (SFT, RFT with a grader, DPO, splits,
canary), after privacy prerequisites (pseudonymization, minimization, aliases, masking,
period shift, fail-closed export audit). The twin is versioned (drift between refreshes)
and served over HTTP for online RL, for one agent or several (own levers, roles, objectives
and partial views, arbitration of shared levers, messages), graded by invariants and
milestones evaluated on the event log (penalties, failure, partial credit) with an exported
episode grader.

Status: PROTOTYPE_UNVALIDATED. Answers are true in the twin; they are as credible as the
graph, the experiments and the priors that identify each effect.
"""

from .agentic import chat_episodes, parse_tool_call, tool_schema
from .audit import audit_exports, prerequisites
from .checks import grade as grade_episode
from .env import EnvState, TwinEnv
from .export import ExportConfig, export_all
from .formats import build_lab, score, write_lab
from .multiagent import MultiAgentEnv
from .panel import Panel, build_panel
from .protocol import Simulator, counterfactual_returns
from .scm import CausalTwin, ExperimentResult
from .server import EnvService
from .spec import TwinSpec, infer_spec, load_spec, spec_from_dict
from .table import Table, read_table
from .versioning import drift

__all__ = [
    "CausalTwin",
    "EnvService",
    "EnvState",
    "ExperimentResult",
    "ExportConfig",
    "MultiAgentEnv",
    "Panel",
    "Simulator",
    "Table",
    "TwinEnv",
    "TwinSpec",
    "audit_exports",
    "build_lab",
    "build_panel",
    "chat_episodes",
    "counterfactual_returns",
    "drift",
    "export_all",
    "grade_episode",
    "infer_spec",
    "load_spec",
    "parse_tool_call",
    "prerequisites",
    "read_table",
    "score",
    "spec_from_dict",
    "tool_schema",
    "write_lab",
]
STATUS = "PROTOTYPE_UNVALIDATED"

"""The optional AgentEnv adapter: the core (tools, data plane, grading record, rows, verifier,
task folder) always; the served app over real sockets only with the protocol package."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import importlib
import json
import os
import re
import socket
import subprocess
import sys
import time
import types
import urllib.error
import urllib.request
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from causaltwin.__main__ import main
from causaltwin.adapters import agentenv
from causaltwin.adapters.agentenv import (
    NO_CHECKS,
    AgentEnvCore,
    DemoImage,
    LocalGuard,
    aggregate,
    check_binding,
    criterion_rows,
    verifier_source,
    write_task,
)
from causaltwin.checks import grade, reference_summaries
from causaltwin.demo import retail_checks, retail_team
from causaltwin.dynamics import EventTwinEnv
from causaltwin.episodes import Episode, episode_set, reference_agent
from causaltwin.pipeline import Prepared, prepare
from causaltwin.privacy import DEMO_KEY
from causaltwin.scm import CausalTwin
from causaltwin.spec import load_spec
from causaltwin.systems import SystemsEnv

ROOT = Path(__file__).resolve().parents[2]
SEED = 7


@pytest.fixture(scope="module")
def checks_info(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    return retail_checks(tmp_path_factory.mktemp("agentenv_checks"), seed=0)


@pytest.fixture(scope="module")
def prepared(checks_info: dict[str, Any]) -> Prepared:
    return prepare(load_spec(Path(checks_info["spec"])), DEMO_KEY, demo_key=True)


@pytest.fixture(scope="module")
def twin(prepared: Prepared) -> CausalTwin:
    return CausalTwin.fit(prepared.spec, prepared.panel, prepared.experiments)


def _env(twin: CausalTwin, prepared: Prepared) -> SystemsEnv:
    return SystemsEnv(
        twin, prepared.panel, horizon=10, mode="augmented", noise="gaussian", lang="fr"
    )


@pytest.fixture
def core(twin: CausalTwin, prepared: Prepared, tmp_path: Path) -> AgentEnvCore:
    return AgentEnvCore([_env(twin, prepared)], data_dir=tmp_path)


def _play(core: AgentEnvCore, policy: str) -> None:
    """Play the loaded episode to its end through set_levers with a reference policy."""
    assert core.episode is not None
    env, seed = core.env, core.episode.seed
    agent = reference_agent(policy, core.plan_horizon, 1)(env, seed)
    while not env.done(core.episode.state):
        action = agent(env, core.episode.state, []).action
        levels = {a: float(v) for a, v in env.action_table[action].items()}
        out = core.call("set_levers", levels)
        assert not {"grade", "references", "regret", "violations"} & set(out)


# -- tools and descriptions ---------------------------------------------------------------------
def test_tools_are_unique_and_described(core: AgentEnvCore) -> None:
    tools = core.tools()
    names = [t["name"] for t in tools]
    assert len(set(names)) == len(names)
    assert names[:4] == ["briefing", "observe", "set_levers", "preview"]
    assert {"end_period", "stock_order", "erp_view"} <= set(names)
    for t in tools:
        assert t["description"] and t["inputSchema"]["type"] == "object"
    decision = next(t for t in tools if t["name"] == "set_levers")["inputSchema"]
    assert set(decision["required"]) == set(core.env.actions)
    assert "PROTOTYPE_UNVALIDATED" in core.instructions()


def test_french_texts_avoid_the_region_words() -> None:
    """Same rule as the core templates (test_systems): the demo regions include « est »."""
    regions = re.compile(r"\b(nord|sud|est|ouest)\b", re.IGNORECASE)
    assert not [t for t in agentenv.WORDS["fr"].values() if regions.search(t)]
    assert set(agentenv.WORDS["fr"]) == set(agentenv.WORDS["en"])


def test_multiagent_spec_is_refused(tmp_path: Path) -> None:
    info = retail_team(tmp_path / "team", seed=0, stores=12, days=60)
    team = prepare(load_spec(Path(info["spec"])), DEMO_KEY, demo_key=True)
    fitted = CausalTwin.fit(team.spec, team.panel, team.experiments)
    env = SystemsEnv(fitted, team.panel, horizon=5, mode="augmented", lang="fr")
    assert isinstance(env, EventTwinEnv) and env.spec.multiagent.active
    with pytest.raises(ValueError, match="solo"):
        AgentEnvCore([env])


def test_the_core_never_imports_the_adapter_or_its_packages() -> None:
    """The extra stays optional: the package and its CLI load without it, and the adapter
    module itself imports the protocol, mcp, anyio and uvicorn only to build or serve."""
    probe = (
        "import sys, causaltwin, causaltwin.__main__, causaltwin.bench;"
        "assert 'causaltwin.adapters.agentenv' not in sys.modules;"
        "import causaltwin.adapters.agentenv;"
        "loaded = {m.split('.')[0] for m in sys.modules};"
        "print(sorted(loaded & {'agentenv_protocol', 'mcp', 'anyio', 'uvicorn', 'starlette'}))"
    )
    env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(ROOT / "src"), str(ROOT)])}
    done = subprocess.run(
        [sys.executable, "-c", probe], env=env, capture_output=True, text=True, timeout=120
    )
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "[]"


# -- data plane -----------------------------------------------------------------------------
def test_load_accepts_each_part_kind(core: AgentEnvCore, tmp_path: Path) -> None:
    line = json.dumps({"id": "x", "scenario": "historical", "seed": SEED, "extra": 1})
    staged = tmp_path / "episode.json"
    staged.write_text(line)
    for part in (
        {"kind": "data", "data": {"seed": SEED}},
        {"kind": "text", "text": line},
        {"kind": "file", "file": {"bytes": base64.b64encode(line.encode()).decode()}},
        {"kind": "file", "file": {"uri": staged.as_uri(), "mimeType": "application/json"}},
    ):
        assert core.load([part]) == {"scenario": "historical", "seed": SEED}
        assert core.record()["decisions"] == 0
    core.reset()
    assert core.record() == {
        "status": "PROTOTYPE_UNVALIDATED",
        "environment": core.name,
        "loaded": False,
    }


@pytest.mark.parametrize(
    ("parts", "match"),
    [
        ([], "exactly one"),
        ([{"kind": "data", "data": {"seed": 1}}] * 2, "exactly one"),
        ([{"kind": "data", "data": {"seed": -1}}], "seed"),
        ([{"kind": "data", "data": {"seed": 2**32}}], "seed"),
        ([{"kind": "data", "data": {"seed": True}}], "seed"),
        ([{"kind": "data", "data": {"seed": "1"}}], "seed"),
        ([{"kind": "data", "data": {"seed": 1, "scenario": "nowhere"}}], "unknown scenario"),
        ([{"kind": "image"}], "unknown part kind"),
        ([{"kind": "text", "text": "[1, 2]"}], "JSON object"),
        ([{"kind": "file", "file": {"uri": "https://example.org/e.json"}}], "file://"),
        ([{"kind": "file", "file": {"uri": "file:///etc/passwd"}}], "no such file"),
    ],
)
def test_load_refuses(core: AgentEnvCore, parts: list[dict[str, Any]], match: str) -> None:
    with pytest.raises(ValueError, match=match):
        core.load(parts)
    assert core.episode is None


def test_load_refuses_a_path_out_of_the_data_folder(core: AgentEnvCore, tmp_path: Path) -> None:
    outside = tmp_path.parent / f"{tmp_path.name}-outside.json"
    outside.write_text(json.dumps({"seed": 1}))
    escape = f"file://{tmp_path}/../{outside.name}"
    with pytest.raises(ValueError, match="no such file"):
        core.load([{"kind": "file", "file": {"uri": escape}}])
    big = tmp_path / "big.json"
    big.write_text(json.dumps({"seed": 1, "pad": "x" * agentenv.MAX_LOAD}))
    with pytest.raises(ValueError, match="at most"):
        core.load([{"kind": "file", "file": {"uri": big.as_uri()}}])


# -- tools and the grading record -----------------------------------------------------------------
def test_calls_need_an_episode_and_stop_at_its_end(core: AgentEnvCore) -> None:
    with pytest.raises(RuntimeError, match="no episode"):
        core.call("observe")
    with pytest.raises(KeyError):
        core.call("not_a_tool")
    core.load([{"kind": "data", "data": {"seed": SEED}}])
    assert "set_levers" in core.call("briefing")["text"]
    assert core.call("observe")["done"] is False
    _play(core, "keep")
    assert core.call("observe")["done"] is True
    with pytest.raises(RuntimeError, match="finished"):
        core.call("set_levers", {})


def test_off_grid_levels_are_refused_not_rounded(core: AgentEnvCore) -> None:
    core.load([{"kind": "data", "data": {"seed": SEED}}])
    assert core.episode is not None
    before = core.episode.state.t
    for bad in ({"price": 99}, {"price": "10"}, {"price": True}, {"nope": 1}):
        with pytest.raises(ValueError):
            core.call("set_levers", bad)
        with pytest.raises(ValueError):
            core.call("preview", {"levers": bad})
    with pytest.raises(ValueError, match="steps"):
        core.call("preview", {"levers": {}, "steps": 1.5})
    assert core.episode.state.t == before and core.episode.decisions == 0


def test_record_grades_as_the_exported_grader(core: AgentEnvCore) -> None:
    env = core.env
    assert isinstance(env, EventTwinEnv)
    for policy, expected in (("keep", 0.0), ("oracle", None)):
        core.load([{"kind": "data", "data": {"seed": SEED}}])
        middle = core.record()
        assert middle["done"] is False and middle["references"] is None
        assert criterion_rows(middle)[0]["score"] == 0.0
        _play(core, policy)
        record = core.record()
        assert record["done"] and record["decisions"] == env.horizon
        refs = reference_summaries(env, SEED, core.plan_horizon)
        keep, oracle = (float(refs[k]["graded_return"]) for k in ("keep", "oracle"))
        assert record["references"] == {"keep": keep, "oracle": oracle}
        assert core.episode is not None
        summary = env.check_summary(core.episode.state)
        assert summary is not None
        expected_grade = grade(summary, keep, oracle, env.checks)
        assert record["grade"]["grade"] == pytest.approx(expected_grade)
        if expected is not None:
            assert expected_grade == pytest.approx(expected)
        rows = criterion_rows(record)
        assert rows[0]["id"] == "grade"
        assert aggregate(rows) == pytest.approx(max(0.0, min(1.0, expected_grade)))
        assert core.record() == record  # references are computed once
    assert record["grade"]["grade"] > 0.5  # the oracle's own play


def test_rows_weights_and_aggregators() -> None:
    checks = {
        **NO_CHECKS,
        "invariants": [{"name": "inv", "penalty": 10.0, "fatal": True}],
        "milestones": [{"name": "m", "credit": 1.0}],
    }
    record: dict[str, Any] = {
        "loaded": True,
        "done": True,
        "periods": 3,
        "decisions": 3,
        "checks": checks,
        "result": {
            "return": 5.0,
            "graded_return": 5.0,
            "violations": {"inv": 0},
            "milestones": {"m": 2},
            "failed": False,
        },
        "references": {"keep": 0.0, "oracle": 10.0},
    }
    rows = criterion_rows(record)
    assert [r["id"] for r in rows] == ["grade", "episode_complete", "invariant:inv", "milestone:m"]
    assert sum(r["weight"] for r in rows) == 1.0
    assert aggregate(rows) == pytest.approx(rows[0]["score"]) and 0 < rows[0]["score"] < 1
    assert aggregate(rows, "all_pass") == 1.0
    failed = {**record, "result": {**record["result"], "violations": {"inv": 1}, "failed": True}}
    rows = criterion_rows(failed)
    assert rows[0]["result"] is False and rows[0]["score"] == 0.0
    assert aggregate(rows) == 0.0 and aggregate(rows, "all_pass") == 0.0
    assert criterion_rows({"loaded": False})[0]["result"] is False
    assert aggregate([]) == 0.0


def test_verifier_is_standalone_and_agrees(monkeypatch: pytest.MonkeyPatch) -> None:
    source = verifier_source()
    assert "import causaltwin" not in source and "from causaltwin" not in source
    namespace: dict[str, Any] = {}
    exec(compile(source, "verify.py", "exec"), namespace)  # noqa: S102
    record = {
        "loaded": True,
        "done": True,
        "periods": 2,
        "decisions": 2,
        "checks": dict(NO_CHECKS),
        "result": {"return": 3.0, "graded_return": 3.0, "violations": {}, "milestones": {}},
        "references": {"keep": 1.0, "oracle": 5.0},
    }
    assert namespace["criterion_rows"](record) == criterion_rows(record)
    # verify() reads data/get through the protocol client, which agent-env provides
    seen: list[str] = []

    async def get_data(url: str) -> Any:
        seen.append(url)
        return types.SimpleNamespace(parts=[types.SimpleNamespace(kind="data", data=record)])

    fake = types.ModuleType("agentenv_protocol")
    fake.client = types.SimpleNamespace(get_data=get_data)  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "agentenv_protocol", fake)
    rows = asyncio.run(namespace["verify"]("http://env/mcp", "http://env"))
    assert seen == ["http://env"] and rows == criterion_rows(record)
    assert rows[0]["score"] == pytest.approx(0.5)


# -- the served app's guard, without the protocol package ---------------------------------------
def _ask(guard: LocalGuard, headers: dict[str, str]) -> int:
    sent: list[dict[str, Any]] = []

    async def app(scope: Any, receive: Any, send: Any) -> None:
        await send({"type": "http.response.start", "status": 200, "headers": []})

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": b""}

    guard.app = app
    scope = {"type": "http", "headers": [(k.encode(), v.encode()) for k, v in headers.items()]}
    asyncio.run(guard(scope, receive, send))
    return int(sent[0]["status"])


def test_guard_refuses_browsers_rebinding_and_large_bodies() -> None:
    local = LocalGuard(None, loopback=True)
    assert _ask(local, {"host": "127.0.0.1:18765"}) == 200
    assert _ask(local, {"host": "localhost"}) == 200
    assert _ask(local, {"host": "127.0.0.1", "origin": "http://127.0.0.1"}) == 403
    assert _ask(local, {"host": "attacker.example"}) == 403
    assert _ask(local, {"host": "127.0.0.1", "content-length": str(agentenv.MAX_BODY + 1)}) == 403
    assert _ask(local, {"host": "127.0.0.1", "content-length": "-1"}) == 403
    remote = LocalGuard(None, loopback=False)
    assert _ask(remote, {"host": "env.internal"}) == 200


def test_binding_needs_the_control_token_off_the_loopback() -> None:
    assert check_binding("127.0.0.1", {}) is True
    with pytest.raises(PermissionError, match="AGENTENV_CONTROL_TOKEN"):
        check_binding("0.0.0.0", {})
    assert check_binding("0.0.0.0", {"AGENTENV_CONTROL_TOKEN_SHA256": "ab"}) is False


# -- the task folder ------------------------------------------------------------------------------
def test_write_task(core: AgentEnvCore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    episodes = episode_set(sorted(core.envs), 3, 0)
    image = DemoImage("retail_checks", "numpy==2.4.6 \\\n    --hash=sha256:00\n", ("--lang", "fr"))
    out = tmp_path / "bundle"
    written = write_task(out, core, episodes, 0.5, image)
    assert all(p.is_relative_to(out) for p in written)
    tasks = sorted((out / "tasks").glob("*.json"))
    assert len(tasks) == 3
    steps = json.loads(tasks[0].read_text())
    assert [s["type"] for s in steps] == [
        "deploy_env",
        "load_artifact",
        "deploy_agent",
        "prompt_agent",
        "env_outcome_verifier",
    ]
    assert steps[-1]["score_aggregator"] == "weighted_average"
    assert steps[-1]["min_passing_score"] == 0.5
    artifact = out / "artifacts" / steps[1]["artifact_id"]
    assert 'type = "environment"' in (artifact / "artifact.toml").read_text()
    load = json.loads((artifact / "episode.json").read_text())
    assert core.load([{"kind": "data", "data": load}])["seed"] == load["seed"]
    compile((out / "artifacts" / "causaltwin-grade" / "verify.py").read_text(), "v", "exec")
    folder = out / "envs" / core.name
    dockerfile = (folder / "Dockerfile").read_text()
    assert "--demo-key" in dockerfile and "CAUSALTWIN_KEY" not in dockerfile
    assert (folder / "causaltwin" / "adapters" / "agentenv.py").exists()
    assert f'environment_name = "{core.name}"' in (folder / "env.toml").read_text()
    assert "PROTOTYPE_UNVALIDATED" in (out / "README.md").read_text()
    # no image for a twin on real data
    real = replace(core.env.spec, privacy=replace(core.env.spec.privacy, synthetic_data=False))
    monkeypatch.setattr(core.env, "spec", real)
    with pytest.raises(PermissionError, match="synthetic"):
        write_task(tmp_path / "real", core, episodes, image=image)
    with pytest.raises(ValueError, match="pass_score"):
        write_task(tmp_path / "bad", core, episodes, 1.5)
    with pytest.raises(ValueError, match="unknown scenario"):
        write_task(tmp_path / "bad", core, [Episode("x-000", "nowhere", 1)])


@pytest.fixture(scope="module")
def demo_workdir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    workdir = tmp_path_factory.mktemp("agentenv_demo")
    main(
        ["demo", "--workdir", str(workdir), "--domain", "retail_checks", "--lang", "fr", "--no-lab"]
    )
    return workdir


def _cli(workdir: Path) -> list[str]:
    spec = str(workdir / "data" / "spec.json")
    return ["agentenv", "--spec", spec, "--workdir", str(workdir), "--demo-key", "--lang", "fr"]


def test_cli_writes_the_bundle(demo_workdir: Path, tmp_path: Path) -> None:
    out = tmp_path / "bundle"
    main(
        [
            *_cli(demo_workdir),
            "--write-task",
            str(out),
            "--n-episodes",
            "2",
            "--env-demo",
            "retail_checks",
        ]
    )
    assert len(list((out / "tasks").glob("*.json"))) == 2
    (folder,) = (out / "envs").iterdir()
    requirements = (folder / "requirements.txt").read_text()
    assert requirements.startswith("numpy==") and "agentenv-framework-protocol==" in requirements
    pins = [line for line in requirements.splitlines() if "==" in line and not line.startswith("#")]
    assert pins and all(line.endswith("\\") for line in pins)  # every pin carries its hashes
    assert '"--length", "14"' in (folder / "Dockerfile").read_text()


# -- the served app (needs the protocol package) --------------------------------------------------
def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@contextlib.contextmanager
def _serving(workdir: Path, data: Path, token: str | None = None) -> Iterator[str]:
    """`causaltwin agentenv` on a free loopback port, in its own process."""
    port = _free_port()
    args = [*_cli(workdir), "--port", str(port), "--data-dir", str(data), "--length", "4"]
    env = {k: v for k, v in os.environ.items() if not k.startswith("AGENTENV_CONTROL_TOKEN")}
    env["PYTHONPATH"] = os.pathsep.join([str(ROOT / "src"), str(ROOT)])
    if token is not None:
        env["AGENTENV_CONTROL_TOKEN"] = token
    proc = subprocess.Popen(
        [sys.executable, "-m", "causaltwin", *args],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    try:
        for _ in range(300):
            try:
                socket.create_connection(("127.0.0.1", port), timeout=1).close()
                break
            except OSError as exc:
                if proc.poll() is not None:
                    why = proc.stderr.read().decode() if proc.stderr else "exited"
                    raise RuntimeError(why) from exc
                time.sleep(0.1)
        yield f"http://127.0.0.1:{port}"
    finally:
        proc.terminate()
        proc.wait(timeout=10)


@pytest.fixture(scope="module")
def served(demo_workdir: Path) -> Iterator[tuple[str, Path]]:
    pytest.importorskip("agentenv_protocol")
    data = demo_workdir / "staged"
    data.mkdir(exist_ok=True)
    with _serving(demo_workdir, data) as url:
        yield url, data


def _get(url: str, headers: dict[str, str] | None = None) -> tuple[int, Any]:
    request = urllib.request.Request(url, headers=headers or {})
    try:
        with urllib.request.urlopen(request, timeout=10) as answer:  # noqa: S310 - loopback
            return int(answer.status), json.loads(answer.read())
    except urllib.error.HTTPError as refused:
        return int(refused.code), None


def test_served_card_data_plane_tools_and_verifier(served: tuple[str, Path]) -> None:
    from agentenv_protocol import FilePart, client

    # mcp's own types differ across its majors: the pinned one (requirements-agentenv.lock) runs
    mcp: Any = importlib.import_module("mcp")
    transport: Any = importlib.import_module("mcp.client.streamable_http")

    url, data = served
    status, card = _get(url + "/.well-known/agent-env.json")
    assert status == 200
    assert card["name"] == "causaltwin-retail-checks-demo"
    assert {t["name"] for t in card["capabilities"]["tools"]} >= {"briefing", "set_levers"}
    assert _get(url + "/.well-known/agent-env.json", {"Origin": "http://x"})[0] == 403

    async def run() -> list[dict[str, Any]]:
        (data / "episode.json").write_text(json.dumps({"seed": SEED}))
        await client.reset_data(url)
        # as agent-env's load_artifact sends a staged file
        staged = {"uri": (data / "episode.json").as_uri(), "mimeType": "application/json"}
        await client.add_data(url, [FilePart(file=staged)])
        async with (
            transport.streamable_http_client(url + "/mcp") as (read, write, _),
            mcp.ClientSession(read, write) as session,
        ):
            init = await session.initialize()
            assert "PROTOTYPE_UNVALIDATED" in (init.instructions or "")
            listed = {t.name for t in (await session.list_tools()).tools}
            assert {"briefing", "observe", "set_levers", "end_period"} <= listed
            bad = await session.call_tool("set_levers", {"price": 99})
            assert bad.isError
            while True:
                answer = await session.call_tool("set_levers", {})
                assert not answer.isError
                out = json.loads(answer.content[0].text)
                assert "grade" not in out and "references" not in out
                if out["done"]:
                    break
        namespace: dict[str, Any] = {}
        exec(compile(verifier_source(), "verify.py", "exec"), namespace)  # noqa: S102
        rows: list[dict[str, Any]] = await namespace["verify"](url + "/mcp", url)
        return rows

    rows = asyncio.run(run())
    assert rows[0]["id"] == "grade" and rows[0]["score"] == pytest.approx(0.0)  # change nothing
    assert rows[1] == {**rows[1], "id": "episode_complete", "result": True}


def test_served_off_loopback_needs_the_token(demo_workdir: Path) -> None:
    pytest.importorskip("agentenv_protocol")
    env = {k: v for k, v in os.environ.items() if not k.startswith("AGENTENV_CONTROL_TOKEN")}
    env["PYTHONPATH"] = os.pathsep.join([str(ROOT / "src"), str(ROOT)])
    done = subprocess.run(
        [sys.executable, "-m", "causaltwin", *_cli(demo_workdir), "--host", "0.0.0.0"],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert done.returncode != 0 and "AGENTENV_CONTROL_TOKEN" in done.stderr


def test_served_data_plane_needs_the_control_token(demo_workdir: Path) -> None:
    """With agent-env's control token in its environment, the data plane (the grading record
    included) answers only a call that carries it; the card stays public."""
    pytest.importorskip("agentenv_protocol")
    from agentenv_protocol import client

    httpx: Any = importlib.import_module("httpx")
    with _serving(demo_workdir, demo_workdir, token="t" * 32) as url:
        assert _get(url + "/.well-known/agent-env.json")[0] == 200

        async def ask(headers: dict[str, str] | None) -> Any:
            return await client.get_data(url, headers=headers)

        for headers in (None, client.control_headers("u" * 32)):
            with pytest.raises(httpx.HTTPStatusError) as refused:
                asyncio.run(ask(headers))
            assert refused.value.response.status_code in (401, 403)
        answer = asyncio.run(ask(client.control_headers("t" * 32)))
        assert answer.parts[0].data["loaded"] is False

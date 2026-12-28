# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Release membership, public assembly and failure semantics without a simulator or model."""

import asyncio
import json
import sys
from collections import Counter
from pathlib import Path
from zipfile import ZipFile

import pytest
import yaml

from corsi.adapters.benchmark.alfworld import data, process
from corsi.adapters.benchmark.alfworld.benchmark import ALFWorldBenchmark, identity, receipt
from corsi.adapters.benchmark.alfworld.environment import ALFWORLD_TOOLS, ALFWorldEnvironment
from corsi.adapters.benchmark.alfworld.simulator import validate_actions
from corsi.adapters.benchmark.binding import resolve_type
from corsi.adapters.benchmark.pinned_data import digest, encode
from corsi.adapters.target.local import LocalTarget
from corsi.application.experiment import load_experiment, prepare_validated_experiment, validate_experiment
from corsi.contracts.benchmark import Task, observed_tokens
from corsi.harness.liteagent.runner import validate_directory
from corsi.orchestration.operator.gate.agent_gate import AgentGate
from corsi.substrate.preparation import PreparationContext, ScoringContext
from corsi.substrate.process.supervision import ExecutionUncertain
from tests.support.paths import PROJECT

SKILL = "skills/alfworld/SKILL.md"


def test_release_is_ordered_and_independent():
    names, paths, games = zip(*data.pins(), strict=True)
    assert names == tuple(f"{s}:{i:04d}" for s, n in {"train": 39, "val": 18, "test": 134}.items() for i in range(n))
    assert len(set(games)) == len(set(paths)) == 191


@pytest.mark.parametrize(
    "invalid",
    [dict(train=39, val=18, test=140), dict(train=57, val=0, test=134), dict(train=2, val=True, test=1)],
)
def test_release_rejects_invalid_sampling_counts(invalid):
    with pytest.raises(ValueError, match="39/18/134"):
        data.DATASET.validate_sampling(dict(archive="games.zip", counts=invalid, seed=42))


@pytest.mark.parametrize("actions", [None, "look", [None], [" "], ["look\nlook"], ["a" * 513], ["look"] * 51])
def test_malformed_or_over_budget_actions_rejected(actions):
    with pytest.raises(ValueError):
        validate_actions(actions)


def test_alfworld_tool_schema_and_execution_contract():
    assert [tool["name"] for tool in ALFWORLD_TOOLS] == ["alfworld_step"]
    assert ALFWORLD_TOOLS[0]["parameters"]["required"] == ["action"]
    assert ALFWORLD_TOOLS[0]["parameters"]["additionalProperties"] is False


def test_only_bound_action_receipts_are_accepted():
    expected = identity(Task("train:0000", "abc", "train", {}), "snapshot")
    report = dict(identity=expected, actions=["look"] * 50)
    assert len(receipt(encode(report), expected)) == 50


@pytest.mark.parametrize("mutation", ["extra_field", "wrong_snapshot", "empty"])
def test_unbound_action_receipts_are_rejected(mutation):
    expected = identity(Task("train:0000", "abc", "train", {}), "snapshot")
    report = dict(identity=expected, actions=["look"] * 50)
    if mutation == "extra_field":
        invalid = dict(report, won=True)
    elif mutation == "wrong_snapshot":
        invalid = dict(report, identity=dict(expected, snapshot_id="other"))
    else:
        invalid = {}
    with pytest.raises(ValueError):
        receipt(encode(invalid), expected)


@pytest.fixture
def fixture_archive(tmp_path, monkeypatch):
    # Exercise preparation only. Synthetic games are never used for a score.
    path = tmp_path / "games.zip"
    pins = []
    with ZipFile(path, "w") as archive:
        for name, _, _ in data.pins():
            split, index = name.split(":")
            filename = f"{data.VERSION}/{data.SPLITS[split][0]}/{index}/game.tw-pddl"
            game = dict(grammar="intro", pddl_domain="domain", pddl_problem=name)
            archive.writestr(filename, encode(dict(game, walkthrough=["DO_NOT_EXPORT_SOLUTION"], solvable=True)))
            pins.append((name, digest(filename.encode()), digest(encode(game))))
    monkeypatch.setattr(data, "ARCHIVE_SHA", digest(path.read_bytes()))
    monkeypatch.setattr(data, "pins", lambda: pins)
    return path


@pytest.mark.parametrize("version", [True, 1.0, "1", 2])
def test_manifest_rejects_invalid_schema_before_reading_payloads(tmp_path, version):
    path = tmp_path / "manifest.json"
    path.write_bytes(encode(dict(data.manifest(data.SMOKE_COUNTS), schema_version=version)))
    with pytest.raises(ValueError, match="ordered release manifest"):
        next(data.verified_games(path, data.SMOKE_COUNTS))


def test_preparation_checks_mutation_and_cancellation(fixture_archive, tmp_path):
    config = dict(archive=str(fixture_archive), counts=data.COUNTS, seed=42)
    context = dict(root=tmp_path / "stage", cancelled=lambda: True)
    plan = data.DATASET.plan_dataset(config, context)
    with pytest.raises(InterruptedError):
        data.DATASET.materialize_dataset(plan, context)
    fixture_archive.write_bytes(b"changed")
    with pytest.raises(ValueError, match="archive changed"):
        data.DATASET.materialize_dataset(plan, context)


@pytest.mark.parametrize("counts,batch", [(data.COUNTS, 20), (data.SMOKE_COUNTS, 1)])
def test_experiment_prepares_two_rounds_and_one_skill(
    tmp_path, monkeypatch, fixture_archive, local_component_checks, counts, batch
):
    for key in ("MODEL_NAME", "WORKER_MODEL_NAME", "OPENAI_API_KEY"):
        monkeypatch.setenv(key, "offline")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://example.invalid/v1")
    config = yaml.safe_load((PROJECT / "examples/alfworld/tsi.yaml").read_text())
    config["target"]["seed"] = str(PROJECT / "examples/alfworld/seed")
    config["evaluation"]["benchmark"]["config"].update(archive=fixture_archive.name, alfworld_python=sys.executable, counts=counts)
    config["orchestrator"]["operators"]["rollout"]["config"]["batch_size"] = batch
    experiment = tmp_path / "sample.yaml"
    experiment.write_text(yaml.safe_dump(config))
    plan = validate_experiment(experiment, tmp_path / "input", offline=True)
    recipe_path = prepare_validated_experiment(plan, tmp_path / "staging", offline=True)
    recipe = yaml.safe_load(recipe_path.read_bytes())
    assert recipe["scope"]["editable"] == [SKILL]
    assert recipe["loop"]["max_attempts"] == 2
    assert recipe["target"]["adapter"]["name"] == "LocalTarget"
    assert resolve_type(recipe["evaluation"]["benchmark"]) is ALFWorldBenchmark
    assert recipe["orchestrator"]["operators"]["rollout"]["config"] == dict(num_epochs=1, batch_size=batch, seed=42)
    source = recipe_path.parent / "source"
    validate_directory(source)
    assert list((source / "skills").glob("*/SKILL.md")) == [source / SKILL]
    assert yaml.safe_load((source / "agent.yaml").read_text())["tools"] == []
    assert yaml.safe_load((source / "agent.yaml").read_text())["skills"] == ["alfworld"]
    options = ALFWorldBenchmark.resolve_config(recipe["evaluation"]["benchmark"]["config"], base_dir=recipe_path.parent)
    run = tmp_path / "run"
    prepared = ALFWorldBenchmark.prepare(options, PreparationContext(run, "run", "prep", None))

    gate = AgentGate(**recipe["orchestrator"]["operators"]["gate"]["config"])
    assert gate.config["quality_metric"] == prepared["conditions"]["primary_metric"] == "success"
    assert prepared["conditions"]["metrics"]["tokens"] == observed_tokens()

    def report(success, tokens):
        return dict(
            split="val",
            complete=True,
            usage_complete=True,
            metrics=dict(success=success, tokens=tokens),
            items=[dict(task_id="val:0000", repetition=0, status="graded", scores=dict(success=success))],
        )

    assert gate.decide(report(1, 160), report(0, 100), None).accepted
    assert not gate.decide(report(1, 201), report(0, 100), None).accepted
    assert Counter(t["split"] for t in prepared["tasks"]) == counts
    ctx = ScoringContext(prepared, options, directory=run, run_id="run", root_id="root")
    ALFWorldBenchmark.create(prepared, ctx)
    if counts == data.SMOKE_COUNTS:
        assert [t["task_id"] for t in prepared["tasks"]] == ["train:0000", "train:0001", "val:0000", "test:0000"]
        assert len(list(Path(options["manifest"]).parent.glob("games/*.json"))) == 4
        with pytest.raises(ValueError, match="ordered"):
            list(data.verified_games(options["manifest"]))
        other = ScoringContext(prepared, dict(options, counts=data.COUNTS), directory=run, run_id="run", root_id="root")
        with pytest.raises(ValueError, match="conditions"):
            ALFWorldBenchmark.create(prepared, other)
    assert "DO_NOT_EXPORT_SOLUTION" not in json.dumps(prepared)
    assert all(b"walkthrough" not in (run / ref["path"]).read_bytes() for ref in prepared["public_artifacts"])
    target = LocalTarget.from_runtime(
        recipe["target"]["adapter"]["config"],
        dict(run_id="run", directory=run, conditions=prepared["conditions"]["execution"]),
    )
    assert target.execution["workspace"]["kind"] == "interactive_env"
    env = ALFWorldEnvironment.from_execution(
        prepared["conditions"]["execution"]["workspace"]["config"], directory=run, run_id="run"
    )
    task = Task(**prepared["tasks"][0])
    assert task.execution_input["environment"]["game"] == prepared["public_artifacts"][0]
    (run / prepared["public_artifacts"][0]["path"]).write_bytes(b"changed")
    with pytest.raises(ValueError, match="mismatch"):
        asyncio.run(env.start(task, task.execution_input["environment"], snapshot_id="snap", working_dir=tmp_path, deadline=9999999999.0))
    manifest = Path(options["manifest"])
    content = json.loads(manifest.read_bytes())
    content["games"].reverse()
    manifest.write_bytes(encode(content))
    with pytest.raises(ValueError, match="ordered"):
        list(data.verified_games(manifest, counts))


def test_alfworld_example_uses_liteagent_resources_and_seed():
    config = yaml.safe_load((PROJECT / "examples/alfworld/tsi.yaml").read_text())
    assert config["target"]["backend"] == "liteagent"
    assert config["target"]["resources"] == "resources"
    assert config["target"]["seed"] == "./seed"
    assert config["target"]["components"] == {"skill": [SKILL]}


@pytest.mark.parametrize("counts,batch", [(data.COUNTS, 20), (data.SMOKE_COUNTS, 1)])
def test_direct_manifest_survives_experiment_freeze(tmp_path, fixture_archive, counts, batch):
    dataset = dict(archive=str(fixture_archive), counts=counts, seed=42)
    context = dict(root=tmp_path, cancelled=lambda: False)
    data.DATASET.materialize_dataset(data.DATASET.plan_dataset(dataset, context), context)
    path = tmp_path / "experiment.yaml"
    cfg = yaml.safe_load((PROJECT / "examples/alfworld/tsi.yaml").read_text())
    cfg["target"]["seed"] = str(PROJECT / "examples/alfworld/seed")
    binding = dict(manifest=data.MANIFEST, alfworld_python=sys.executable)
    if counts == data.SMOKE_COUNTS:
        binding["counts"] = counts
    cfg["evaluation"]["benchmark"]["config"] = binding
    cfg["orchestrator"]["operators"]["rollout"]["config"].update(seed=0, batch_size=batch)
    path.write_text(yaml.safe_dump(cfg))
    frozen = load_experiment(path)["config"]
    again = load_experiment(path, content=yaml.safe_dump(frozen).encode())["config"]
    assert again == frozen
    options = again["evaluation"]["benchmark"]["config"]
    assert options["counts"] == counts
    assert len(list(data.verified_games(options["manifest"], counts))) == sum(counts.values())
    with pytest.raises(ValueError, match="39/18/134"):
        data.DATASET.validate_sampling(dict(binding, counts=dict(train=2, val=True, test=1)))


@pytest.mark.parametrize("line", [b"warning", b'{"endpoint":"http://127.0.0.1:1234","initial":{"value":NaN}}'])
def test_malformed_startup_stops_simulator(tmp_path, monkeypatch, line):
    async def check():
        stopped = asyncio.Event()

        async def simulate(*args, on_stdout):
            try:
                on_stdout(line[:3])
                on_stdout(line[3:] + b"\n")
                await asyncio.Future()
            finally:
                stopped.set()

        monkeypatch.setattr(process, "run_simulator", simulate)
        async with asyncio.timeout(3):
            with pytest.raises(RuntimeError, match="startup"):
                async with process.session(sys.executable, {}, tmp_path, 60):
                    pytest.fail("Invalid startup reached solver")
        assert stopped.is_set()

    asyncio.run(check())


@pytest.mark.parametrize("failure", [RuntimeError, ExecutionUncertain])
def test_session_preserves_failure_priority(tmp_path, monkeypatch, failure):
    async def check():
        release = asyncio.Event()
        exited = asyncio.Event()

        async def simulate(*args, on_stdout):
            on_stdout(b'{"endpoint":"http://127.0.0.1:1234","initial":{}}\n')
            await release.wait()
            exited.set()
            raise failure("simulator stopped")

        async def run_session():
            async with process.session(sys.executable, {}, tmp_path, 60):
                release.set()
                await exited.wait()
                raise ValueError("target failed")

        monkeypatch.setattr(process, "run_simulator", simulate)
        expected = ExecutionUncertain if failure is ExecutionUncertain else ValueError
        with pytest.raises(expected) as error:
            await run_session()
        if expected is ValueError:
            assert "RuntimeError" in error.value.__notes__[0]
        else:
            assert isinstance(error.value.__cause__, ValueError)

    asyncio.run(check())


def test_cancellation_joins_simulator_during_startup(tmp_path, monkeypatch):
    async def check():
        started = asyncio.Event()
        stopped = asyncio.Event()

        async def simulate(*args, on_stdout):
            started.set()
            try:
                await asyncio.Future()
            finally:
                await asyncio.sleep(0)
                stopped.set()

        async def run():
            async with process.session(sys.executable, {}, tmp_path, 60):
                pytest.fail("Simulator has not reported readiness")

        monkeypatch.setattr(process, "run_simulator", simulate)
        async with asyncio.timeout(3):
            task = asyncio.create_task(run())
            await started.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert stopped.is_set()

    asyncio.run(check())


def test_external_cancellation_during_error_cleanup(tmp_path, monkeypatch):
    async def check():
        cleaning = asyncio.Event()
        release = asyncio.Event()
        stopped = asyncio.Event()

        async def simulate(*args, on_stdout):
            on_stdout(b'{"endpoint":"http://127.0.0.1:1234","initial":{}}\n')
            try:
                await asyncio.Future()
            finally:
                cleaning.set()
                await release.wait()
                stopped.set()

        async def run():
            async with process.session(sys.executable, {}, tmp_path, 60):
                raise ValueError("target failed")

        monkeypatch.setattr(process, "run_simulator", simulate)
        async with asyncio.timeout(3):
            task = asyncio.create_task(run())
            await cleaning.wait()
            task.cancel()
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert stopped.is_set()

    asyncio.run(check())


def test_invalid_final_report_is_simulator_error(tmp_path, monkeypatch):
    script = tmp_path / "simulator.py"
    script.write_text("""import sys
sys.stdin.read()
print('{"won":true,"won":false}')
""")
    monkeypatch.setattr(process.simulator, "__file__", str(script))
    with pytest.raises(RuntimeError, match="simulator report"):
        asyncio.run(process.run_simulator(sys.executable, {}, tmp_path, 5))


@pytest.mark.parametrize("mode", ["llm_error", "cancel", "uncertain"])
def test_alfworld_environment_closes_cleanly_on_error_and_propagates_uncertain(tmp_path, monkeypatch, mode):
    from corsi.adapters.benchmark.alfworld.environment import ALFWorldEnvironment

    game_bytes = encode({"fake": 1})
    (tmp_path / "game.json").write_bytes(game_bytes)
    sha = digest(game_bytes)
    task = Task("train:0000", sha, "train", {"prompt": "p"}, execution_input={"environment": {"game": {"path": "game.json", "sha256": sha}}})
    stopped = []

    async def fake_run_sim(python, req, root, timeout, *, on_stdout=None):
        on_stdout(b'{"endpoint":"http://127.0.0.1:9999","initial":{"observation":"hi"}}\n')
        try:
            await asyncio.Future()
        finally:
            stopped.append(True)
            if mode == "uncertain":
                raise ExecutionUncertain("unconfirmed stop")

    async def scenario():
        env = ALFWorldEnvironment.from_execution({"python": sys.executable}, directory=tmp_path, run_id="r")
        await env.start(task, task.execution_input["environment"], snapshot_id="s", working_dir=tmp_path, deadline=9999999999.0)
        if mode == "uncertain":
            with pytest.raises(ExecutionUncertain):
                await env.close()
        else:
            await env.close()
        assert stopped == [True]

    monkeypatch.setattr(process, "run_simulator", fake_run_sim)
    asyncio.run(scenario())

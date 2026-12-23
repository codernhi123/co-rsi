"""CANNBot recipe roles and final-source correctness handoff."""

import json
from types import SimpleNamespace

import pytest

from corsi.adapters.benchmark.cannbench.operator_probe import CANNPublicValidationSession, delivery_source_digest
from corsi.contracts.validation import InvalidOperatorOutput
from examples.cannbench.src import optimize_operator as product
from tests.unit_tests.adapters.benchmark.cannbench.product_inputs import inputs


def test_recipe_preloads_roles_and_joint_probes(tmp_path, monkeypatch):
    dataset, source, _ = inputs(tmp_path)
    knowledge = tmp_path / "knowledge"
    (knowledge / "skills/ascendc-perf-optimize").mkdir(parents=True)
    (knowledge / "ROUTING.md").write_text("routing")
    (knowledge / "skills/ascendc-perf-optimize/SKILL.md").write_text("old knowledge")
    (knowledge / "manifest.json").write_text(json.dumps(dict(target="Ascend950DT", backend="Ascend C")))
    stages = tmp_path / "stages"
    for role in ("ops-perf-analysis", "ops-perf-implementation"):
        (stages / role).mkdir(parents=True)
        (stages / role / "SKILL.md").write_text("OFFICIAL " + role)
    original = product.cannbot_stage_objective
    monkeypatch.setattr(product, "cannbot_stage_objective", lambda role, text: original(role, text, stages_root=stages))
    seed = product.prepare_seed(
        source,
        tmp_path / "seed",
        dataset_root=dataset,
        operator="level1/exp",
        knowledge_dir=knowledge,
        optimization_flow="tree_exploration",
    )
    assert (seed / "context/CANNBOT.md").is_file()
    # Keep the public structural normalizer; component choices are checked separately below.
    import corsi.kernel.recipe as recipes

    normalize = recipes.normalize_recipe
    monkeypatch.setattr(
        recipes, "normalize_recipe", lambda mapping, **kwargs: normalize(mapping, **dict(kwargs, components=False))
    )
    recipe = product.build_recipe(
        dataset,
        seed,
        operator="level1/exp",
        evaluation=dict(command="bash scripts/run_evaluation.sh", timeout=7200),
        optimization_flow="tree_exploration",
        max_attempts=10,
        agent_timeout=5400,
        diagnosis_timeout=5400,
        agent_backend="workswarm",
        agent_command="worker",
    )
    config = recipe.config
    stages_config = config["orchestrator"]["operators"]
    assert stages_config["select"]["name"] == "BatchFunctionSelector"
    for role, name in (("diagnose", "ops-perf-analysis"), ("optimize", "ops-perf-implementation")):
        options = stages_config[role]["config"]
        assert "OFFICIAL " + name in options["objective"]
        assert options["benchmark_tools"] == []
        assert options["session_service"]["config"]["probe_total_timeout"] == 5400
    assert stages_config["diagnose"]["name"] == "JointArtifactAgentDiagnoser"
    assert stages_config["optimize"]["config"]["delivery_policy"] == "platform"
    assert not stages_config["optimize"]["config"]["session_service"]["config"]["require_delivery_validation"]
    assert not config["evaluation"]["benchmark"]["config"]["profiling"]["automatic"]
    assert "score_policy" not in config["evaluation"]["benchmark"]["config"]
    from corsi.orchestration.operator.diagnose.joint_artifact import JointArtifactAgentDiagnoser
    from corsi.orchestration.operator.optimize.artifact import ArtifactAgent

    JointArtifactAgentDiagnoser.normalize_config(stages_config["diagnose"]["config"], base_dir=tmp_path)
    ArtifactAgent.normalize_config(stages_config["optimize"]["config"], base_dir=tmp_path)


def test_final_validation_requires_receipt_and_ignores_bytecode(tmp_path, monkeypatch):
    from corsi.adapters.benchmark.cannbench.benchmark import CannBench
    from corsi.adapters.benchmark.cannbench.measurements import public_validation

    dataset, source, _ = inputs(tmp_path)
    (dataset / "tasks/level1/exp/cases.yaml").write_text("cases: [{case_id: 1}]")
    config = CannBench.resolve_config(
        dict(
            variant="fixed-operator",
            dataset_root=str(dataset),
            operator="level1/exp",
            mode="official",
            eval=dict(command="bash scripts/run_evaluation.sh", timeout=60),
        ),
        base_dir=None,
    )
    files = {"project/" + p.relative_to(source).as_posix(): p.read_bytes() for p in source.rglob("*") if p.is_file()}
    workspace, state = tmp_path / "workspace", tmp_path / "state"
    state.mkdir()
    for name, raw in files.items():
        p = workspace / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(raw)
    candidate = SimpleNamespace(
        list_paths=lambda: tuple(files), read_bytes=files.__getitem__, access=lambda p: "editable"
    )
    events = {}
    ctx = SimpleNamespace(
        call_id="implementation",
        config={
            "benchmark": json.dumps(
                dict(module="corsi.adapters.benchmark.cannbench.benchmark", name="CannBench", config=config)
            )
        },
        record=events.__setitem__,
    )
    service = CANNPublicValidationSession(
        workspace, state, candidate, ctx, dict(require_delivery_validation=True), timeout=60, uid=None, max_bytes=100000
    )
    with pytest.raises(InvalidOperatorOutput):
        service.validate_delivery(files)
    monkeypatch.setattr(
        public_validation,
        "validate_suite",
        lambda *a, **k: dict(
            available=True, build_status="passed", correctness_status="passed", complete=True, operator_matches=True
        ),
    )
    result = service.query(dict(kind="public_correctness"))
    assert result["correctness_status"] == "passed"
    service.validate_delivery(files)
    cached = dict(files, **{"project/__pycache__/module.cpython-313.pyc": b"cache"})
    assert delivery_source_digest(cached) == delivery_source_digest(files)
    service.validate_delivery(cached)
    changed = dict(files, **{"project/cann_bench/__init__.py": b"modified"})
    with pytest.raises(InvalidOperatorOutput):
        service.validate_delivery(changed)
